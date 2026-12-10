"""引擎状态的存放：同一个仓库里的一个孤立分支（默认 aipm-state），检出在 <项目根>/.aipm/state/。

放在这里的是引擎拥有的事实：每个变更的 status.yaml 和 change-requests/、signals/（含 reports/）、candidates/、
调度状态（agents/state.json）、埋点（agents/events.jsonl）、健康探测和事故（health/）。
需求和方案文档仍在变更分支的 changes/<id>/ 下；锁、会话日志、提示词、各角色的工作区是本机的临时文件，留在 .aipm/ 下。

- 每条引擎命令结束时，改了状态就提交一次，一条命令里的多次写入合成一次提交。命令失败也提交：状态文件本身就是事实。
- 配置了 state.remote 时，命令开始前拉取，提交后推送；推送被拒绝时拉取、变基、重试。
- 旧版本把这些文件放在主检出里和 .aipm/ 下。第一次建立状态目录时搬过来，之后旧位置的文件不再导入。
规则见 docs/design/02-engine.md 第 12 节。
"""
from __future__ import annotations

import fcntl
import os
import shlex
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .repo import AipmError, Project, find_project_root, now, spawn_fast, write_text, writes

DEFAULT_BRANCH = "aipm-state"
MARKER = "aipm-state.yaml"  # 有它说明状态目录已经建好，旧位置的文件不再导入
PUSH_ATTEMPTS = 3
# 状态提交的作者是引擎。不签名、不跑项目的 git hook：那些是给代码提交准备的
IDENTITY = ("-c", "user.name=aipm", "-c", "user.email=aipm@localhost", "-c", "commit.gpgsign=false")
# 旧版本放状态的位置（相对主检出），和旧模板的默认配置一致。所有角色都不能写；
# 提交核对（前两项）和发布确认（全部）不把它们算作代码改动，迁移时删除它们的提交才过得去
LEGACY_CHANGE_GLOBS = ["changes/*/status.yaml", "changes/*/change-requests/**"]
LEGACY_GLOBS = LEGACY_CHANGE_GLOBS + ["signals/**", "candidates/**"]
# 迁移只认引擎自己起的文件名：项目里碰巧有个 signals/ 目录，里面别的文件不会被搬走或删掉
_LEGACY_FILES = {"changes/CHG-*/status.yaml": "", "changes/CHG-*/change-requests/CR-*.yaml": "", "signals/SIG-*.yaml": "",
                 "signals/reports/CHG-*.yaml": "", "candidates/CAND-*.yaml": "",
                 ".aipm/agents/state.json": "agents/", ".aipm/agents/events.jsonl": "agents/",
                 ".aipm/health/probes.jsonl": "health/", ".aipm/health/incidents.jsonl": "health/",
                 ".aipm/health/open-incident.json": "health/"}

SCAFFOLD = {
    "README.md": "# 引擎状态\n\n这个分支只由 aipm 提交，和代码历史无关。不要手工修改，也不要合并进代码分支。\n"
                 "说明见引擎文档 docs/design/02-engine.md 第 12 节。\n",
    # 两台机器各自追加了埋点或探测记录，变基时两边的行都留下，不算冲突
    ".gitattributes": "*.jsonl merge=union\n",
    ".gitignore": ".*.tmp\n",
    MARKER: "layout: 1\n",
}


class NotPushed(AipmError):
    """命令做完了，状态也在本地提交了，只是没推到远端（网络、权限、和远端的提交合不上）。退出码 4，不是 2（第 25.6 节）。"""


def settings(project: Project) -> tuple[str, str]:
    conf = project.setting("state") or {}
    branch = str(conf.get("branch") or DEFAULT_BRANCH)
    if branch == project.setting("base_branch", "main") or branch.startswith(("chg/", "wt/")):
        raise AipmError(f"aipm.yaml 的 state.branch 是 {branch}，它是代码分支的名字。状态分支要单独起名，例如 {DEFAULT_BRANCH}。")
    return branch, str(conf.get("remote") or "")


def _git(cwd: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    # 定时任务和 CI 里没有人能回答提示：要凭据时直接失败，不要挂住
    try:
        argv, fast = spawn_fast(["git", "-C", str(cwd), *args])
        return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout, stdin=subprocess.DEVNULL, **fast,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "LANGUAGE": "C"})  # 信息取英文：认得出“远端没有这个分支”
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"git {' '.join(args[:2])} 超过 {timeout} 秒没有结束")


def git_backed(project: Project) -> bool:
    return (project.state_root / ".git").exists()


def _is_agent() -> bool:
    return bool(os.environ.get("AIPM_ROLE"))


@contextmanager
def _locked(project: Project):
    """同一台机器上的提交、拉取、推送一个一个来。agent 会话和调度器会同时运行引擎命令。"""
    lock_dir = project.root / ".aipm" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / "state.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def locked(project: Project):
    """状态分支的提交锁（归档要在它里面做完并提交：“加了分段、去掉了开头”落在同一个提交里）。"""
    return _locked(project)


def commit_now(project: Project, message: str) -> bool:
    """在提交锁里马上提交一次（调用方拿着 locked）。不在 git 里时什么都不做。"""
    return _commit(project, message) if git_backed(project) else False


# ---------- 建立和迁移 ----------

def _checkout_kind(root: Path) -> str | None:
    """main：仓库的主检出；linked：git worktree 建出来的另一个工作区；None：不在 git 仓库里。"""
    # 每条命令都可能问一次：先看 .git 是目录还是文件，省掉一次 git 调用
    for p in [root, *root.parents]:
        if (p / ".git").is_dir():
            return "main"
        if (p / ".git").exists():
            break
    else:
        return None
    r = _git(root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    if r.returncode != 0:
        return None
    git_dir, common = r.stdout.splitlines()[:2]
    return "main" if Path(git_dir).resolve() == Path(common).resolve() else "linked"


def _remote_ref(project: Project, branch: str, remote: str) -> str | None:
    if remote:
        _fetch(project.root, remote, branch, project)
        candidates = [f"refs/remotes/{remote}/{branch}"]
    else:  # 没配远端时也认克隆带来的那一份，换一个干净的检出状态还在
        r = _git(project.root, "for-each-ref", "--format=%(refname)", f"refs/remotes/*/{branch}")
        candidates = r.stdout.split()
    return next((c for c in candidates if _git(project.root, "rev-parse", "--verify", "--quiet", c).returncode == 0), None)


def _attach(project: Project) -> list[str]:
    """在主检出的 .aipm/state/ 检出状态分支。分支不存在时，从远端那一份建，没有远端的就建一个空的孤立分支。"""
    root, (branch, remote) = project.state_root, settings(project)
    _git(project.root, "worktree", "prune")  # .aipm/ 被整个删掉过时，旧的登记会挡住重新检出
    notes = []
    if _git(project.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        found = _remote_ref(project, branch, remote)
        if found:
            start = found
            notes.append(f"已从 {found.removeprefix('refs/remotes/')} 取得状态分支 {branch}")
        else:
            tree = subprocess.run(["git", "-C", str(project.root), "mktree"], input="", capture_output=True, text=True).stdout.strip()
            r = _git(project.root, *IDENTITY, "commit-tree", tree, "-m", "aipm：建立状态分支")
            if r.returncode != 0:
                raise AipmError(f"建立状态分支 {branch} 失败：{r.stderr.strip()}")
            start = r.stdout.strip()
            notes.append(f"已建立状态分支 {branch}（和代码历史无关的孤立分支），检出在 {root.relative_to(project.root)}/")
        r = _git(project.root, "branch", branch, start)
        if r.returncode != 0:
            raise AipmError(f"建立状态分支 {branch} 失败：{r.stderr.strip()}")
    # 状态目录之前是普通目录（例如在 git init 之前就运行过引擎）：先挪开，检出后把里面的文件放回去
    pending = root.with_name(f"state.import-{os.getpid()}") if root.exists() else None
    if pending:
        root.rename(pending)
    r = _git(project.root, "worktree", "add", "-q", str(root), branch)
    if r.returncode != 0:
        if pending:
            pending.rename(root)
        raise AipmError(f"检出状态分支 {branch} 到 {root} 失败：{r.stderr.strip()}\n"
                        f"  如果 {branch} 已经检出在别处，用 git worktree list 找到它，git worktree remove 之后重试")
    if pending:
        for src in sorted(p for p in pending.rglob("*") if p.is_file()):
            dest = root / src.relative_to(pending)
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
        shutil.rmtree(pending)
    return notes


def _legacy(project: Project) -> list[tuple[Path, str]]:
    """旧位置上的状态文件：(文件, 在状态目录里的相对路径)。"""
    root = project.root
    found = []
    for pattern, moved_to in _LEGACY_FILES.items():
        for p in root.glob(pattern):
            if p.is_file():
                found.append((p, moved_to + p.name if moved_to else p.relative_to(root).as_posix()))
    return sorted(found)


def _remove_legacy(project: Project, legacy: list[tuple[Path, str]], imported: list[str]) -> list[str]:
    """和状态目录里内容一样的旧文件删掉；不一样的留着并说明。状态以状态目录为准，旧文件只在第一次建立时导入。"""
    removed, kept = [], []
    for src, rel in legacy:
        dest = project.state_root / rel
        if dest.is_file() and dest.read_bytes() == src.read_bytes():
            removed.append(src)
        else:
            kept.append(src.relative_to(project.root).as_posix())
    rels = [p.relative_to(project.root).as_posix() for p in removed]
    tracked = set(_git(project.root, "ls-files", "--", *rels).stdout.split()) if rels else set()
    for src in removed:
        src.unlink()
        parent = src.parent
        while parent not in (project.root, project.root / "changes", project.root / ".aipm"):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    notes = []
    where = f"{project.state_root.relative_to(project.root)}/"
    if removed:
        notes.append(f"引擎状态现在放在 {where}（状态分支）。" + (f"已从旧位置搬过来 {len(imported)} 个文件；" if imported else "")
                     + f"旧位置的 {len(removed)} 个文件已从工作区删除")
    if tracked:
        notes.append(f"其中 {len(tracked)} 个在当前分支上提交过，请提交这次删除："
                     "git add -u -- 'changes/*/status.yaml' 'changes/*/change-requests' signals candidates && git commit -m '引擎状态移到状态分支'")
    if kept:
        shown = "、".join(kept[:5]) + (f" 等 {len(kept)} 个" if len(kept) > 5 else "")
        notes.append(f"旧位置还有和 {where} 里不一样的状态文件，没有导入也没有删除：{shown}。状态以 {where} 为准，确认没用后删掉它们")
    return notes


def _hide(project: Project, kind: str | None) -> None:
    """让 git 忽略 .aipm/，不改项目的 .gitignore：那样会在主检出留下一处没提交的修改，要求工作区干净的发布脚本就会失败。
    用仓库在本机的 info/exclude：不进提交，对这个仓库的每个工作区都有效（回归的临时工作区里也有 .aipm/）。
    还不是 git 仓库时写在 .aipm/ 自己里面，之后 git init、git add -A 也加不进去。"""
    if kind == "main":
        common = _git(project.root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
        path, rule = Path(common) / "info" / "exclude", ".aipm/"
    else:
        path, rule = project.root / ".aipm" / ".gitignore", "*"
    text = path.read_text(encoding="utf-8", errors="surrogateescape") if path.is_file() else ""
    if rule not in text.splitlines():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(("" if not text or text.endswith("\n") else "\n") + rule + "\n")


def ensure(project: Project) -> list[str]:
    """状态目录在不在、是不是状态分支的工作区；旧位置的状态搬过来。可以重复执行。返回给人看的说明。

    git 仓库的其他工作区（develop 的角色工作区、AI 配置回归的临时工作区）不建状态分支：
    角色通过 AIPM_STATE_ROOT 用主检出的状态，回归的临时工作区用一份普通目录。"""
    root = project.state_root
    notes, attached = [], False
    if not git_backed(project):
        kind = _checkout_kind(project.root)
        if kind == "linked":
            return []
        _hide(project, kind)
        if kind == "main":
            notes, attached = _attach(project), True
    legacy = _legacy(project)
    if (root / MARKER).is_file() and not legacy and not attached:
        return notes
    imported = []
    if not (root / MARKER).is_file():
        for src, rel in legacy:
            if not (root / rel).exists():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, root / rel)
                imported.append(rel)
        for name, text in SCAFFOLD.items():
            if not (root / name).exists():
                write_text(root / name, text)
    if git_backed(project):
        with _locked(project):
            _commit(project, "aipm：建立状态目录" + (f"，从旧位置迁移 {len(imported)} 个文件" if imported else ""))
    return notes + _remove_legacy(project, legacy, imported)


def export(project: Project, dest: Path) -> None:
    """把当前的状态复制成一份普通目录（不带 git），给 AI 配置回归的临时工作区用。"""
    if project.state_root.is_dir():
        shutil.copytree(project.state_root, dest, ignore=shutil.ignore_patterns(".git"), dirs_exist_ok=True)


# ---------- 提交、拉取、推送 ----------

def _dirty(project: Project) -> list[str]:
    r = _git(project.state_root, "status", "--porcelain", "-z", "--untracked-files=all")
    if r.returncode != 0:
        raise AipmError(f"查看状态目录 {project.state_root} 的改动失败：{r.stderr.strip()}")
    return [e[3:] for e in r.stdout.split("\0") if len(e) > 3]


def _commit(project: Project, message: str, dirty: list[str] | None = None) -> bool:
    root = project.state_root
    if not (_dirty(project) if dirty is None else dirty):
        return False
    _git(root, "add", "-A")
    r = _git(root, *IDENTITY, "commit", "-q", "--no-verify", "-m", message)
    if r.returncode != 0:
        raise AipmError(f"提交引擎状态失败：{(r.stderr or r.stdout).strip()}\n"
                        f"  状态文件已经写在 {root}，下一条引擎命令会一并提交")
    return True


def _timeout(project: Project | None) -> float:
    """远端操作的超时：aipm.yaml 的 remote.timeout_seconds；没写时和以前一样是 300 秒。"""
    conf = ((project.config.get("remote") or {}) if project else {}).get("timeout_seconds")
    try:
        return max(1.0, float(conf)) if conf else 300.0
    except (TypeError, ValueError):
        return 300.0


def _fetch(cwd: Path, remote: str, branch: str, project: Project | None = None) -> bool:
    """取回远端的状态分支。远端还没有这个分支，或取不到（网络），返回 False。"""
    from . import remote as code_remote  # 避免循环导入

    if code_remote.is_down(remote):  # 这条命令里已经连不上：不再等一次超时
        print(f"提示：这条命令里 {remote} 已经连不上，没有拉取状态分支 {branch}，先用本地的状态继续", file=sys.stderr)
        return False
    r = _git(cwd, "fetch", "-q", "--no-tags", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}", timeout=_timeout(project))
    if r.returncode != 0 and "couldn't find remote ref" not in r.stderr:
        code_remote.mark_down(remote)
        print(f"提示：从 {remote} 拉取状态分支 {branch} 失败，先用本地的状态继续：{r.stderr.strip()[-300:]}", file=sys.stderr)
    return r.returncode == 0


def _rebase(project: Project, upstream: str, branch: str, remote: str, error=AipmError) -> None:
    root = project.state_root
    if _git(root, "merge-base", "--is-ancestor", upstream, "HEAD").returncode == 0:
        return
    r = _git(root, *IDENTITY, "rebase", "-q", "--no-verify", upstream)
    if r.returncode != 0:
        conflicts = _git(root, "diff", "--name-only", "--diff-filter=U").stdout.split()
        _git(root, "rebase", "--abort")
        raise error(f"本地的状态分支和 {remote} 上的都改了同一份状态，合不到一起：{'、'.join(conflicts) or r.stderr.strip()}\n"
                        f"  本地的提交还在，没有推送。需要人决定保留哪一边：cd {root} && git pull --rebase {remote} {branch}，"
                        "解决冲突后 git rebase --continue，再运行任意一条 aipm 命令推送")


def pull(project: Project) -> None:
    """命令开始前取回别处推送的状态，本地的提交变基到它上面。"""
    branch, remote = settings(project)
    if not remote or not git_backed(project):
        return
    with _locked(project):
        if not _fetch(project.root, remote, branch, project):
            return
        _commit(project, "aipm：补交之前没有提交的状态")  # 变基要求工作区是干净的
        _rebase(project, f"refs/remotes/{remote}/{branch}", branch, remote)


def publish(project: Project) -> None:
    """把本地的状态提交推送到远端。被拒绝（别人先推了）时取回、变基、重试，次数有限。"""
    branch, remote = settings(project)
    root, tracking = project.state_root, f"refs/remotes/{remote}/{branch}"
    known = _git(root, "rev-parse", "--verify", "--quiet", tracking).returncode == 0
    if known and _git(root, "rev-list", "--count", f"{tracking}..HEAD").stdout.strip() == "0":
        return
    from . import remote as code_remote  # 避免循环导入

    last = f"这条命令里 {remote} 已经连不上" if code_remote.is_down(remote) else ""
    for _ in range(0 if last else PUSH_ATTEMPTS):
        # 不强推：引用规格不带 +，被拒绝时取回、变基之后再推（tests/test_remote.py 扫描每一处 push）
        r = _git(root, "push", "-q", "--no-verify", remote, f"HEAD:refs/heads/{branch}", timeout=_timeout(project))
        if r.returncode == 0:
            _git(root, "update-ref", tracking, "HEAD")
            return
        last = r.stderr.strip()
        if not _fetch(project.root, remote, branch, project):
            break
        _rebase(project, tracking, branch, remote, NotPushed)  # 推送时合不上：这条命令的事做完了，只是没推上去
    raise NotPushed(f"没推上去：引擎状态已在本地提交，但推送到 {remote} 失败（试了 {PUSH_ATTEMPTS} 次）：{last[-400:]}\n"
                    f"  网络或权限的问题解决后，下一条引擎命令会重新推送；也可以手动推送：git -C {root} push {remote} HEAD:{branch}")


# ---------- 一条命令一次提交 ----------

@dataclass
class Session:
    project: Project
    argv: list[str]
    before: dict[str, tuple]  # 命令开始时各变更的（通道、阶段、状态），用来写提交信息
    writes: int
    unpushed: bool = False    # 中途（调度器每轮）有没推上去的


_current: Session | None = None


def _snapshot(project: Project) -> dict[str, tuple]:
    out = {}
    for cid in project.change_ids():
        try:
            s = project.change(cid).status
            out[cid] = (s["lane"], s["stage"], s["state"])
        except Exception:  # 读不了的状态文件不影响提交
            continue
    return out


def begin(argv: list[str]) -> Session | None:
    """命令开始：确认状态目录就绪（必要时迁移），配置了远端就先拉取。

    调度器代 agent 执行待办箱里的命令时会嵌套调用，那时由最外层的命令负责提交，这里返回 None。"""
    global _current
    if _current is not None:
        return None
    try:
        project = Project(find_project_root())
    except AipmError:
        return None  # 不在项目里：命令自己会报错
    for note in ensure(project):
        print(note, file=sys.stderr)
    from . import remote as code_remote  # 避免循环导入
    code_remote.reset()  # agent 的命令也清：它不推送，但命令结束时的退出码会读“没推上去的”，不能读到同一个进程里上一条命令留下的
    if not _is_agent():  # agent 会话不碰网络，它的提交由调度器推送
        clash = _settle_ids(project)  # 断网时本机分配的编号先补占：撞了的话不拉取（拉下来就是合不上的冲突），说清楚交给人
        if clash:
            print(f"错误：{clash}", file=sys.stderr)
        else:
            pull(project)
        for note in code_remote.start(project):  # 变更分支和主干（配置了 remote.name 时）
            print(note, file=sys.stderr)
    _current = Session(project, list(argv), _snapshot(project), writes())
    return _current


def finish(session: Session, code: int) -> bool:
    """命令结束（不论成败）：把这条命令写下的状态提交成一次。返回有没有没推上去的（代码分支、主干、调度器中途的状态）；
    状态分支这一次没推上去时抛 NotPushed。"""
    global _current
    _current = None
    from . import remote as code_remote  # 避免循环导入
    clash = _settle_ids(session.project)
    if clash:  # 本机分配的编号和别处撞了：什么都不推（引用它的分支、状态都留在本机），本地照常提交，交给人
        _save(session, code, None, push=False)
        raise NotPushed(clash)
    _push_code(session.project)
    _save(session, code, None)
    return session.unpushed or bool(code_remote.unpushed())


def _settle_ids(project: Project) -> str | None:
    """推送任何东西之前，把连不上远端时用的本机号段里的编号补占一次（ids.py）。agent 会话不碰网络。"""
    if _is_agent():
        return None
    from . import ids  # 避免循环导入
    try:
        return ids.settle(project)
    except (AipmError, OSError) as e:  # 补占时 git 判定不了：这次先不推，下一次再试
        return f"补占本机分配的编号时出错（{e}），这次不推送"


def _push_code(project: Project) -> None:
    """变更分支和发布过的主干先推（配置了 remote.name 时），再提交、推送状态：别处看到的状态里提到的提交，远端已经有了。
    agent 会话不碰网络。推不上去只说明，不影响已经做完的事。"""
    if _is_agent():
        return
    from . import remote as code_remote  # 避免循环导入
    try:
        notes = code_remote.finish(project)
    except AipmError as e:
        notes = [f"推送变更分支和主干时出错，没有推：{e}"]
    for note in notes:
        print(note, file=sys.stderr)


def checkpoint(label: str) -> None:
    """长时间运行的命令（调度器）在中途提交一次，别的机器和人不用等它整个结束才看到进展。"""
    s = _current
    if s is None:
        return
    clash = _settle_ids(s.project)
    if clash:
        print(f"提示：{clash}", file=sys.stderr)
        s.unpushed = True
    else:
        _push_code(s.project)
    try:
        _save(s, 0, label, push=not clash)
    except NotPushed as e:  # 中途推不上去不让调度器停下：本地已经提交，命令结束时再推，退出码里如实反映
        print(f"提示：{e}", file=sys.stderr)
        s.unpushed = True
    from . import remote as code_remote  # 避免循环导入
    s.unpushed = s.unpushed or bool(code_remote.unpushed())
    s.before, s.writes = _snapshot(s.project), writes()


def _save(s: Session, code: int, label: str | None, push: bool = True) -> None:
    project = s.project
    if not git_backed(project):
        return
    agent, remote = _is_agent(), settings(project)[1] if push else ""
    if writes() == s.writes and (agent or not remote):
        # 这条命令没写状态，也没有要推送的：不碰 git。只读的命令保持快，沙箱里的会话连锁文件都建不了。
        # 别的进程留下的未提交改动，由下一条写了状态的命令一起提交
        return
    try:
        with _locked(project):
            dirty = _dirty(project)
            if dirty:
                _commit(project, _message(s, code, label, dirty), dirty)
            if not agent and remote:
                publish(project)
    except (AipmError, OSError) as e:
        if not agent:
            if isinstance(e, NotPushed):
                raise
            raise AipmError(str(e)) from e
        print(f"提示：这次写下的引擎状态没能提交（{e}），调度器会在下一次提交时一并提交。", file=sys.stderr)


def _message(s: Session, code: int, label: str | None, dirty: list[str]) -> str:
    words = []
    for a in s.argv:
        if a.startswith("-") or len(words) == 3:
            break
        words.append(a)
    head = "aipm " + " ".join(words) + (f"（{label}）" if label else "")
    fmt = lambda t: f"{t[0]} {t[1]}/{t[2]}"
    after = _snapshot(s.project)
    moves = [f"{cid} {fmt(s.before[cid])} → {fmt(t)}" if cid in s.before else f"{cid} 新建，{fmt(t)}"
             for cid, t in sorted(after.items()) if s.before.get(cid) != t]
    touched = sorted({p.split("/")[1] for p in dirty if p.startswith("changes/") and p.count("/") >= 2})
    subject = head + ("：" + "；".join(moves) if moves else f"：{'、'.join(touched)}" if touched else "")
    body = [f"命令：aipm {shlex.join(s.argv)}"[:600], f"执行者：{os.environ.get('AIPM_ROLE') or '人或 CI'}，{now()}"]
    if code:
        body.append(f"命令以退出码 {code} 结束；已经写下的状态照样提交")
    body += ["改动：", *[f"  {p}" for p in sorted(dirty)[:30]]] + ([f"  等 {len(dirty)} 个文件"] if len(dirty) > 30 else [])
    return subject + "\n\n" + "\n".join(body)
