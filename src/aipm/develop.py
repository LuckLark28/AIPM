"""develop 阶段的编排：为三个角色建互相隔离的 worktree，合并它们的产出，并核对提交。"""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

from . import permissions
from . import repo
from .repo import ENGINE_COMMIT, AipmError, Change, git, git_run, git_show
from .state import LEGACY_CHANGE_GLOBS

ROLES = permissions.TASK_ROLES
TASK_ID = re.compile(r"\bT-\d{2,}\b")


def wt_branch(change_id: str, role: str) -> str:
    # 不能用 chg/<id>/<role>：chg/<id> 已经是一个分支，git 不允许它同时是目录
    return f"wt/{change_id}/{role}"


def wt_path(change: Change, role: str) -> Path:
    return change.project.worktrees_root / change.id / role


def roles_with_tasks(change: Change) -> list[str]:
    tasks = (change.trace or {}).get("tasks") or []
    return [r for r in ROLES if any(t.get("role") == r for t in tasks)]


def _git_ok(root: Path, *args: str) -> subprocess.CompletedProcess:
    """退出码由调用方看；超时、git 起不来时抛 GitFailure（审查报告 H3、G6）。"""
    return git_run(root, *args, timeout=max(120.0, repo.GIT_TIMEOUT))


def dirty_files(change: Change) -> list[str] | None:
    """变更的工作区里未提交的文件。不在 git 仓库里返回 None。"""
    root = change.workspace
    if not change.project.uses_git or git(root, "rev-parse", "--git-dir") is None:
        return None
    r = _git_ok(root, "status", "--porcelain", "-z", "--untracked-files=all")
    return [e[3:] for e in r.stdout.split("\0") if len(e) > 3]


def require_develop(change: Change) -> dict:
    status = change.status
    if status["stage"] != "develop" or status["state"] != "in_progress":
        raise AipmError(f"{change.id} 当前是 {status['stage']} / {status['state']}，不在 develop 阶段的进行中状态。")
    if not status.get("baseline_commit"):
        raise AipmError(f"{change.id} 没有 baseline_commit。develop 阶段的编排需要 git 仓库。")
    return status


def start(change: Change) -> list[dict]:
    """为有任务的每个角色建一个 worktree，起点都是 baseline。已存在的不重复创建。"""
    status = change.status
    if status["stage"] == "develop" and not roles_with_tasks(change):
        raise AipmError(f"{change.id} 还没有任务。紧急 hotfix 要先划定范围：aipm hotfix scope --scope <实现文件> --test-path <回归测试>")
    if status["stage"] == "develop" and not status.get("baseline_commit") and change.lane["stages"][0] == "develop":
        # 直接从 develop 开始的通道没有经过“进入 develop”这一步，在这里确定 baseline
        dirty = dirty_files(change)
        if dirty is None:
            raise AipmError("develop 阶段的编排需要 git 仓库。")
        if dirty:
            raise AipmError("开始之前请先提交：" + "、".join(dirty[:8]))
        with change.locked_status() as locked:
            locked["baseline_commit"] = git(change.workspace, "rev-parse", "HEAD")
    status = require_develop(change)
    root = change.workspace
    out = []
    for role in roles_with_tasks(change):
        path, branch = wt_path(change, role), wt_branch(change.id, role)
        created = False
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            r = _git_ok(root, "worktree", "add", "-b", branch, str(path), status["baseline_commit"])
            if r.returncode != 0:
                raise AipmError(f"创建 {role} 的工作区失败：{r.stderr.strip()}")
            created = True
        out.append({
            "role": role, "path": str(path), "branch": branch, "created": created,
            "tasks": [t["id"] for t in change.trace["tasks"] if t["role"] == role],
            "env": {"AIPM_ROLE": role, "AIPM_CHANGE": change.id, "AIPM_STATE_ROOT": str(change.project.root)},
        })
    return out


# ---------- 提交核对（V4、V5 和合并前检查共用） ----------

def _commits(root: Path, base: str, tip: str, exclude: str | None = None) -> list[tuple[str, str, list[str]]]:
    """base..tip 之间的非合并提交：[(哈希, 提交信息, 改动的文件)]。"""
    extra = ["--not", exclude] if exclude else []
    r = _git_ok(root, "log", "--no-merges", "--format=%H%x1f%B%x1e", f"{base}..{tip}", *extra)
    if r.returncode != 0:
        raise AipmError(f"读取提交历史失败：{r.stderr.strip()}")
    out = []
    for entry in r.stdout.split("\x1e"):
        if "\x1f" not in entry:
            continue
        sha, message = entry.strip().split("\x1f", 1)
        files = _git_ok(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", sha).stdout
        out.append((sha, message.strip(), [f for f in files.split("\0") if f]))
    return out


def commit_scope_errors(change: Change, tip: str, only_role: str | None = None, exclude: str | None = None) -> list[str]:
    """每个提交都要带任务 ID，且只改这些任务声明范围内的文件。

    上游文档和契约不在这里核对，由 V5 管。引擎状态不在代码分支上；旧版本放状态的位置也不核对，
    迁移时删除它们的那个提交没有任务 ID。
    exclude 指定一个分支，它已包含的提交不再核对（用于只看某个角色分支自己的提交）。
    """
    config = change.project.config
    base = change.status["baseline_commit"]
    tasks = {t["id"]: t for t in (change.trace or {}).get("tasks") or []}
    housekeeping = LEGACY_CHANGE_GLOBS + permissions.named(config, "upstream_docs") + permissions.named(config, "contracts")
    errs = []
    for sha, message, files in _commits(change.workspace, base, tip, exclude):
        files = [f for f in files if not permissions.matches(f, housekeeping)]
        if not files:
            continue
        short, subject = sha[:8], message.splitlines()[0] if message else ""
        ids = sorted(set(TASK_ID.findall(message)))
        if not ids:
            errs.append(f"提交 {short}（{subject}）的提交信息里没有任务 ID")
            continue
        unknown = [i for i in ids if i not in tasks]
        if unknown:
            errs.append(f"提交 {short} 引用了不存在的任务：{', '.join(unknown)}")
            continue
        if only_role and any(tasks[i]["role"] != only_role for i in ids):
            errs.append(f"提交 {short} 引用了不属于 {only_role} 的任务")
            continue
        scopes = [g for i in ids for g in tasks[i].get("scope") or []]
        outside = [f for f in files if not permissions.matches(f, scopes)]
        if outside:
            errs.append(f"提交 {short}（{', '.join(ids)}）改了任务范围之外的文件：{', '.join(outside)}")
    return errs


def upstream_change_errors(change: Change, tip: str) -> list[str]:
    """develop 期间不能改上游文档和契约，除非改动来自已落实的变更请求，且内容与落实时一致。"""
    from . import cr  # 避免循环导入

    config = change.project.config
    root = change.workspace
    base = change.status["baseline_commit"]
    # 三点比较：只看 tip 这一侧自分叉以来的改动，落后于 baseline 不算改动
    r = _git_ok(root, "diff", "--name-only", "-z", f"{base}...{tip}")
    if r.returncode != 0:
        raise AipmError(f"对比 baseline 失败：{r.stderr.strip()}")
    protected = permissions.named(config, "upstream_docs") + permissions.named(config, "contracts")
    applied = cr.applied_upstream(change)
    errs = []
    for f in r.stdout.split("\0"):
        if not f or not permissions.matches(f, protected):
            continue
        if f not in applied:
            errs.append(f"develop 期间被改动的上游文件：{f}")
            continue
        blob = git_show(root, tip, f)
        if blob is None or hashlib.sha256(blob).hexdigest() != applied[f]:
            errs.append(f"上游文件 {f} 与变更请求落实时的内容不一致（工作区没有同步，或落实后又被改动）")
    return errs


def sync(change: Change, roles: tuple[str, ...] | None = None) -> list[str]:
    """把变更分支上的最新内容带进各角色的工作区，让它们看到经变更请求修改后的上游文档。

    dev 合并整个变更分支：它本来就能看测试，测试不过退回 dev 时它要看到测试才能修。
    test、e2e 只拿上游文档和契约：变更分支上可能已经合并了实现，合并进来的话实现就进了它们的工作区和历史（审查报告 B5）。
    roles 指定只同步哪些角色。"""
    root = change.workspace
    branch = change.status["branch"]
    notes = []
    for role in roles_with_tasks(change):
        if roles is not None and role not in roles:
            continue
        wt = wt_path(change, role)
        if not wt.exists():
            continue
        if role != "dev":
            note = sync_upstream(change, role)
            if note:
                notes.append(note)
            continue
        if _git_ok(root, "merge-base", "--is-ancestor", branch, wt_branch(change.id, role)).returncode == 0:
            continue  # 已经是最新
        if _git_ok(wt, "status", "--porcelain").stdout.strip():
            notes.append(f"{role} 的工作区有未提交的改动，没有同步。提交后运行 aipm develop sync")
            continue
        r = _git_ok(wt, *ENGINE_COMMIT, "merge", "--no-verify", "--no-edit", "-m", f"aipm: 同步 {change.id} 的上游改动", branch)
        if r.returncode != 0:
            _git_ok(wt, "merge", "--abort")
            notes.append(f"{role} 的工作区同步时冲突，已撤销。需要人处理：{wt}")
        else:
            notes.append(f"{role} 的工作区已同步上游改动")
    return notes


def sync_upstream(change: Change, role: str) -> str | None:
    """只把变更分支上的上游文档和契约拿进这个角色的工作区，做成一个提交；不合并变更分支，别的角色的产出进不来。

    之后这个角色的分支合并进变更分支时，这些文件两边内容一样，不会冲突。合并之前（precheck）引擎会再同步一次，
    中间漏掉的同步（例如当时工作区有未提交的改动）也补上。没有要同步的返回 None。"""
    wt, branch = wt_path(change, role), change.status["branch"]
    protected = permissions.named(change.project.config, "upstream_docs") + permissions.named(change.project.config, "contracts")
    r = _git_ok(wt, "diff", "--name-only", "-z", "--no-renames", "HEAD", f"refs/heads/{branch}")
    changed = [f for f in r.stdout.split("\0") if f and permissions.matches(f, protected)]
    if not changed:
        return None
    if _git_ok(wt, "status", "--porcelain").stdout.strip():
        return f"{role} 的工作区有未提交的改动，没有同步上游文档。提交后运行 aipm develop sync"
    present = set(_git_ok(wt, "ls-tree", "-r", "--name-only", "-z", f"refs/heads/{branch}", "--", *changed).stdout.split("\0"))
    kept, gone = [f for f in changed if f in present], [f for f in changed if f not in present]
    steps = ([["checkout", f"refs/heads/{branch}", "--", *kept]] if kept else []) + ([["rm", "-q", "--", *gone]] if gone else [])
    for step in steps:
        r = _git_ok(wt, *step)
        if r.returncode != 0:
            _git_ok(wt, "reset", "-q", "--hard", "HEAD")
            return f"{role} 的工作区同步上游文档失败，已撤销：{r.stderr.strip()}"
    r = _git_ok(wt, *ENGINE_COMMIT, "commit", "-q",
                "--no-verify", "-m", f"aipm: 同步 {change.id} 的上游文档和契约（只同步这些文件）")
    if r.returncode != 0:
        _git_ok(wt, "reset", "-q", "--hard", "HEAD")
        return f"{role} 的工作区同步上游文档失败，已撤销：{r.stderr.strip()}"
    return f"{role} 的工作区已同步上游文档和契约：{'、'.join(changed)}"


# ---------- 合并 ----------

def merge_subject(change_id: str, role: str) -> str:
    return f"aipm: 合并 {change_id} 的 {role} 产出"


def merged_tip(change: Change, role: str) -> str | None:
    """这个角色的分支上一次合并进变更分支时的提交，记在引擎状态里。进入 develop 以来没有合并过时返回 None。"""
    return (change.status.get("merged") or {}).get(role)


def rewritten_history_error(change: Change, role: str, branch: str) -> str | None:
    """已经合并进变更分支的提交不能从角色分支里拿掉，只能用新的提交修改。

    拿掉之后两边的历史对不上：再合并要么冲突，要么悄悄保留变更分支上的旧内容，角色在自己工作区里看到的和引擎核对的不再是同一份文件。"""
    tip = merged_tip(change, role)
    if tip is None or _git_ok(change.workspace, "merge-base", "--is-ancestor", tip, branch).returncode == 0:
        return None
    return (f"{role} 的分支 {branch} 不再包含已经合并进变更分支的提交 {tip[:10]}：它被从历史里拿掉了（reset、rebase 或 amend）。"
            f"已经合并的提交不能改写，只能用新的提交修改。恢复办法：先用 git rev-parse HEAD 记下现在的提交号，"
            f"再 git reset --hard {tip[:10]}，然后 git checkout <记下的提交号> -- <你任务范围内的文件> 取回你的修改，作为一个新的提交提交")


def workspace_problems(change: Change) -> list[str]:
    """变更的工作区能不能接受合并：在、停在变更分支上、没有未提交的改动。"""
    ws, branch = change.workspace, change.status["branch"]
    if not (ws / ".git").exists():
        return [f"{change.id} 的工作区 {ws} 不在了。运行任意一条带 --change {change.id} 的 aipm 命令会从分支 {branch} 重新检出"]
    current = git(ws, "branch", "--show-current")
    if current != branch:
        return [f"变更的工作区 {ws} 没有停在 {branch} 上（现在是 {current or '游离状态'}）。切回去：git -C {ws} switch {branch}"]
    dirty = dirty_files(change) or []
    if dirty:
        shown = "、".join(dirty[:5]) + (f" 等 {len(dirty)} 项" if len(dirty) > 5 else "")
        return [f"变更的工作区 {ws} 里有未提交的改动（{shown}），合并进来的产出会和它们混在一起。提交或清理掉之后再合并"]
    return []


def precheck(change: Change) -> tuple[list[tuple[str, str]], dict[str, list[str]]]:
    """合并前逐个分支核对。返回（要合并的角色和分支，每个角色的问题）。问题按角色分开，便于退回给对应的角色。"""
    status = require_develop(change)
    root = change.workspace
    blocked = workspace_problems(change)
    if blocked:
        raise AipmError(blocked[0])
    pending = sorted(t for t, s in status["tasks"].items() if s["status"] != "done")
    if pending:
        raise AipmError(f"还有未完成的任务：{', '.join(pending)}。")

    branches = []
    problems: dict[str, list[str]] = {}
    for role in roles_with_tasks(change):
        if role != "dev" and wt_path(change, role).exists():
            sync_upstream(change, role)  # 补上漏掉的同步：合并时上游文件两边一样，不冲突，V5 也对得上
        branch = wt_branch(change.id, role)
        found = problems.setdefault(role, [])
        if git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is None:
            found.append(f"{role} 的分支 {branch} 不存在。先运行 aipm develop start")
            continue
        wt = wt_path(change, role)
        dirty = _git_ok(wt, "status", "--porcelain").stdout.splitlines() if wt.exists() else []
        if dirty:  # 列出是哪些文件：常见的是没被 .gitignore 忽略的缓存目录
            listed = "、".join(line[3:] for line in dirty[:5]) + (f" 等 {len(dirty)} 项" if len(dirty) > 5 else "")
            found.append(f"{role} 的工作区有未提交的改动（{listed}）：{wt}。该提交的提交，是缓存或临时文件就加进 .gitignore")
        rewritten = rewritten_history_error(change, role, branch)
        if rewritten:
            found.append(rewritten)
        found += [f"[{role}] {e}" for e in commit_scope_errors(change, branch, only_role=role, exclude=status["branch"])]
        found += [f"[{role}] {e}" for e in upstream_change_errors(change, branch)]
        branches.append((role, branch))
    return branches, {role: found for role, found in problems.items() if found}


def merge(change: Change) -> list[str]:
    """把各角色的分支合并进变更的工作区。合并前逐个分支核对提交。每个角色合并进来的提交记进引擎状态。"""
    branches, problems = precheck(change)
    root = change.workspace
    if problems:
        raise AipmError("合并前检查未通过，未做任何合并：\n  " + "\n  ".join(p for found in problems.values() for p in found))

    notes = []
    for role, branch in branches:
        if _git_ok(root, "merge-base", "--is-ancestor", branch, "HEAD").returncode == 0:
            notes.append(f"{role}：已合并过，跳过")
            continue
        tip = git(root, "rev-parse", branch)
        # 引擎自己的合并：用引擎的身份、不跑项目的提交钩子（commit-msg、pre-merge-commit 管的是人和角色写的提交，
        # 合并进来的提交在角色提交时已经过了钩子），不签名（要口令的签名会让无人值守的合并挂住）
        r = _git_ok(root, *ENGINE_COMMIT, "merge", "--no-verify", "--no-ff", "-m", merge_subject(change.id, role), branch)
        if r.returncode != 0:
            conflicts = _git_ok(root, "diff", "--name-only", "--diff-filter=U").stdout.split()
            _git_ok(root, "merge", "--abort")
            raise AipmError(f"合并 {role} 时冲突，已撤销这次合并：{', '.join(conflicts) or r.stderr.strip()}\n"
                            "  三个角色的文件范围本不该重叠。这说明任务划分有问题，需要回 architect 调整。")
        with change.locked_status() as status:
            status.setdefault("merged", {})[role] = tip
        notes.append(f"{role}：已合并 {branch}")
    return notes


def run_tests(change: Change, reuse: bool = True) -> tuple[bool, str, str | None]:
    """在变更的工作区里运行 aipm.yaml 里配置的测试命令，一次。返回 (是否通过, 说明, 逐个用例的结果)。

    命令可以把逐个用例的结果写成 JUnit XML（命令里的 {report}，环境变量 AIPM_TEST_REPORT）：写了，偶发失败时引擎能分出
    是哪个测试（flaky.py）；不写也照样按退出码判定。经过检查命令的唯一入口（checks.run）：在项目指定的环境里运行，
    环境变量是白名单。reuse=False 时一定真的运行（重跑区分偶发）。"""
    from . import checks  # 避免循环导入

    commands = change.project.config.get("commands") or {}
    command = commands.get("test")
    if not command:
        return False, "aipm.yaml 没有配置 commands.test，无法判定测试是否通过", None
    timeout = commands.get("test_timeout_seconds", 1800)
    ran = checks.run(change.project, "test", command, cwd=change.workspace, change=change, report=True, timeout=timeout,
                     reuse=reuse, where="变更的工作区")
    reused = "（同一个提交上这个进程里已经运行过，结果复用）" if ran.reused else ""
    if ran.timed_out:
        return False, f"测试命令超过 {timeout} 秒未结束：{command}", ran.report
    if ran.ok:
        return True, f"测试命令通过：{command}{reused}", ran.report
    return False, f"测试命令失败（退出码 {ran.returncode}）：{command}{reused}\n{ran.tail()}", ran.report
