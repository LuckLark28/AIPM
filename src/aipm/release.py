"""发布方案、发布和回滚。

每个变更在 deploy 阶段必须有一份发布方案（deploy-plan.yaml），其中包含回滚命令。
人确认发布时批准的是一个提交，引擎之后执行的发布和回滚命令都从那个提交里的方案读取，
并且在一个停在那个提交上的临时工作区里执行，所以批准之后再改方案或脚本不会影响实际执行的内容，
主检出和变更的工作区里有什么也不影响。

执行发布和回滚的是确定性的命令，需要生产凭据，只能由人或 CI 触发，agent 会话不能触发。
"""
from __future__ import annotations

import posixpath
import re
import shlex
import subprocess
from pathlib import Path

import yaml

from . import develop, permissions, proc, workspace
from .repo import parse_yaml, AipmError, Change, command_env, git, load_yaml, now, schema_errors
from .state import LEGACY_GLOBS

PLAN = "deploy-plan.yaml"


def plan_path(change: Change) -> Path:
    return change.path(PLAN)


def load_plan(change: Change, commit: str | None = None) -> dict | None:
    """读取发布方案。指定 commit 时读那个提交里的版本。"""
    if commit is None:
        return load_yaml(plan_path(change)) if plan_path(change).is_file() else None
    rel = f"changes/{change.id}/{PLAN}"
    r = subprocess.run(["git", "-C", str(change.project.root), "show", f"{commit}:{rel}"], capture_output=True)
    if r.returncode != 0:
        return None
    data = parse_yaml(r.stdout.decode("utf-8"))
    return data if isinstance(data, dict) else None


SHELLS = ("bash", "sh", "zsh", "dash", "ksh")
INTERPRETER = re.compile(rf"^(?:{'|'.join(SHELLS)}|python[\d.]*|node|ruby|perl)$")


def script_path(command: str) -> str | None:
    """命令如果是运行仓库里的一个脚本，返回脚本相对项目根目录的路径。

    认得直接执行（scripts/x.sh）和经解释器执行（bash scripts/x.sh、python3 -u scripts/x.py）两种写法。
    认不出的返回 None：内联代码、按模块名运行、仓库外的绝对路径、路径里有变量。只看第一条命令。"""
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    while words and (re.match(r"^[A-Za-z_]\w*=", words[0]) or posixpath.basename(words[0]) == "env"):
        words.pop(0)
    if not words:
        return None
    first = words.pop(0)
    name = posixpath.basename(first)
    if INTERPRETER.match(name):
        while words and words[0].startswith("-"):
            flag = words.pop(0)
            if name in SHELLS:
                if not flag.startswith("--") and "c" in flag:
                    return None  # -c、-lc：后面是内联代码
                takes_value = not flag.startswith("--") and flag.endswith("o")  # -o pipefail、-euo pipefail
            elif name.startswith("python"):
                if flag in ("-c", "-m"):
                    return None
                takes_value = flag in ("-W", "-X")
            else:
                if flag in ("-e", "-p"):
                    return None
                takes_value = False
            if takes_value and words:
                words.pop(0)
        script = words[0] if words else ""
    else:
        script = first if "/" in first else ""
    if not script or "$" in script or script.startswith("/"):
        return None
    script = posixpath.normpath(script)
    return None if script.startswith("..") else script


def plan_errors(change: Change) -> list[str]:
    """发布方案是否完整可用。用于 deploy 闸门 R5。"""
    plan = load_plan(change)
    if plan is None:
        return [f"没有发布方案 changes/{change.id}/{PLAN}"]
    errs = [f"{PLAN} {e}" for e in schema_errors(plan, "deploy-plan")]
    if errs:
        return errs
    if plan["change_id"] != change.id:
        errs.append(f"{PLAN} 的 change_id 应为 {change.id}")
    root = change.workspace
    dirty = set(develop.dirty_files(change) or [])
    for label, section in (("发布", "deploy"), ("发布后检查", "verify"), ("回滚", "rollback")):
        command = (plan.get(section) or {}).get("command") or ""
        if not command.strip():
            if section != "verify":
                errs.append(f"{label}命令不能为空")
            continue
        script = script_path(command)
        if script is None:
            continue
        if not (root / script).is_file():
            errs.append(f"{label}命令引用的脚本不存在：{script}")
        elif script in dirty:
            errs.append(f"{label}脚本还没有提交：{script}")
    if not errs and not (plan["rollback"].get("steps") or []):
        errs.append("回滚方案没有写步骤说明")
    rehearsal = (plan["rollback"].get("rehearsal_command") or "").strip()
    if not errs and rehearsal:
        try:
            r = proc.run(rehearsal, cwd=root, env=command_env(change.project, change), timeout=1800)
        except subprocess.TimeoutExpired:
            return errs + [f"回滚演练超过 1800 秒未结束：{rehearsal}"]
        if r.returncode != 0:
            tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-8:])
            errs.append(f"回滚演练失败（退出码 {r.returncode}）：{rehearsal}\n{tail}")
    return errs


def approved_release(status: dict) -> dict | None:
    """最近一次发布确认记录（可能是驳回）。"""
    latest = None
    for a in status["approvals"]:
        if a["artifact"] == "release":
            latest = a
    return latest


def target(change: Change, commit: str | None = None) -> str | None:
    """要发布的提交：指定的，或变更分支现在的提交。变更关闭后分支可能已经删了，就是被确认的那个提交。"""
    root, branch = change.project.root, change.status["branch"]
    found = git(root, "rev-parse", "--verify", "--quiet", f"{commit or 'refs/heads/' + branch}^{{commit}}")
    if found or commit:
        return found
    release = approved_release(change.status)
    return release["commit"] if release and release["decision"] == "approved" else None


def ready(change: Change, target: str) -> tuple[bool, str, dict | None]:
    """target 这个提交是否已被人确认发布。引擎状态不在代码分支上，被确认之后代码分支上不该再有任何改动；
    只有一个例外：迁移时删除旧位置状态文件的提交。被确认的提交还必须包含现在的主干，否则发布会盖掉先发布的变更。"""
    root = change.project.root
    release = approved_release(change.status)
    if release is None:
        return False, "还没有发布确认", None
    if release["decision"] != "approved":
        return False, f"最近一次发布确认是 {release['decision']}", None
    from . import gates  # 避免循环导入

    # 发布之前重新核对全部审批的签名：直接写进状态文件的发布确认或阶段批准不算数
    problems, _ = gates.approval_problems(change)
    if problems:
        return False, "审批记录核对不过（G3），不能发布：" + "；".join(problems[:3]), None
    approved = release["commit"]
    if git(root, "merge-base", "--is-ancestor", approved, target) is None:
        return False, f"被确认的提交 {approved[:8]} 不在 {target[:8]} 的历史里", None
    base = change.project.base
    trunk = git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}")
    if trunk and git(root, "merge-base", "--is-ancestor", trunk, approved) is None:
        return False, (f"被确认的提交 {approved[:8]} 不包含主干 {base} 现在的提交 {trunk[:8]}：确认之后别的变更先发布了，"
                       f"照原样发布会把它们盖掉。这次确认作废，变更要跟上主干、重新过 deploy 闸门并重新确认"), None
    diff = git(root, "diff", "--name-only", approved, target) or ""
    extra = [f for f in diff.splitlines() if f and not permissions.matches(f, LEGACY_GLOBS)]
    if extra:
        return False, f"{approved[:8]} 被确认之后又有改动：{'、'.join(extra[:5])}。需要重新走 deploy 闸门和确认", None
    return True, f"{release['by']} 于 {release['at']} 确认发布 {approved[:8]}", release


def _execute(change: Change, command: str, tree: Path, commit: str, timeout: int = 3600, reap: bool = False) -> tuple[bool, str]:
    """在停在被确认的提交上的临时工作区里执行。主检出和变更的工作区的位置在环境变量里。

    发布和回滚命令可能有意启动长期运行的服务，正常结束时不清理它留下的进程（reap=False），只在超时时结束整个进程组。"""
    env = command_env(change.project, change, AIPM_RELEASE_COMMIT=commit)
    try:
        r = proc.run(command, cwd=tree, env=env, timeout=timeout, reap=reap)
    except subprocess.TimeoutExpired:
        return False, f"超过 {timeout} 秒未结束：{command}"
    tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-10:])
    return r.returncode == 0, f"{command}（退出码 {r.returncode}）" + (f"\n{tail}" if tail and r.returncode != 0 else "")


def record(change: Change, action: str, ok: bool, by: str, detail: str, commit: str, reason: str = "") -> None:
    with change.locked_status() as status:
        status.setdefault("releases", []).append(
            {"action": action, "ok": ok, "at": now(), "by": by, "commit": commit, "reason": reason, "detail": detail[:2000]})


def approved_plan(change: Change) -> tuple[dict, str]:
    release = approved_release(change.status)
    if release is None or release["decision"] != "approved":
        raise AipmError(f"{change.id} 没有被确认过的发布，没有可以执行的方案。")
    plan = load_plan(change, release["commit"])
    if plan is None or schema_errors(plan, "deploy-plan"):
        raise AipmError(f"被确认的提交 {release['commit'][:8]} 里没有合法的发布方案。")
    return plan, release["commit"]


def deploy(change: Change, by: str) -> tuple[bool, list[str]]:
    """执行被确认的发布方案。发布或发布后检查失败时立即回滚。返回 (是否成功, 说明)。"""
    plan, commit = approved_plan(change)
    notes = []
    with workspace.release_tree(change, commit) as tree:
        ok, detail = _execute(change, plan["deploy"]["command"], tree, commit)
        record(change, "deploy", ok, by, detail, commit)
        notes.append(("发布成功：" if ok else "发布失败：") + detail)
        verify = ((plan.get("verify") or {}).get("command") or "").strip()
        if ok and verify:
            ok, detail = _execute(change, verify, tree, commit, reap=True)
            record(change, "verify", ok, by, detail, commit)
            notes.append(("发布后检查通过：" if ok else "发布后检查失败：") + detail)
    return ok, notes


def rollback(change: Change, by: str, reason: str) -> tuple[bool, str]:
    """执行被确认的发布方案里的回滚命令。返回 (是否成功, 说明)。"""
    plan, commit = approved_plan(change)
    try:
        with workspace.release_tree(change, commit) as tree:
            ok, detail = _execute(change, plan["rollback"]["command"], tree, commit)
    except AipmError as e:  # 检出不了被确认的提交，回滚命令没有执行：按回滚失败处理，调用方会发起紧急处理
        ok, detail = False, str(e)
    record(change, "rollback", ok, by, detail, commit, reason)
    if ok:
        with change.locked_status() as status:
            if status["stage"] == "maintain" and status["state"] in ("in_progress", "awaiting_evaluation"):
                status["state"], status["blocked_reason"] = "blocked", f"已回滚：{reason}"
    return ok, detail
