"""发布方案、发布和回滚。

每个变更在 deploy 阶段必须有一份发布方案（deploy-plan.yaml），其中包含回滚命令。
人确认发布时批准的是一个提交，引擎之后执行的发布和回滚命令都从那个提交里的方案读取，
所以批准之后再改方案不会影响实际执行的内容。

执行发布和回滚的是确定性的命令，需要生产凭据，只能由人或 CI 触发，agent 会话不能触发。
"""
from __future__ import annotations

import posixpath
import re
import shlex
import subprocess
from pathlib import Path

import yaml

from . import develop, permissions
from .repo import parse_yaml, AipmError, Change, git, load_yaml, now, schema_errors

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
    root = change.project.root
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
        r = subprocess.run(rehearsal, shell=True, cwd=root, capture_output=True, text=True, errors="replace", timeout=1800)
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


def ready(change: Change, target: str) -> tuple[bool, str, dict | None]:
    """target 这个提交是否已被人确认发布。被确认之后只多了引擎状态类提交的，仍算已确认。"""
    root = change.project.root
    config = change.project.config
    release = approved_release(change.status)
    if release is None:
        return False, "还没有发布确认", None
    if release["decision"] != "approved":
        return False, f"最近一次发布确认是 {release['decision']}", None
    approved = release["commit"]
    if git(root, "merge-base", "--is-ancestor", approved, target) is None:
        return False, f"被确认的提交 {approved[:8]} 不在 {target[:8]} 的历史里", None
    diff = git(root, "diff", "--name-only", approved, target) or ""
    bookkeeping = (permissions.named(config, "engine_state") + permissions.named(config, "change_requests")
                   + ["signals/**", "candidates/**"])
    extra = [f for f in diff.splitlines() if f and not permissions.matches(f, bookkeeping)]
    if extra:
        return False, f"{approved[:8]} 被确认之后又有改动：{'、'.join(extra[:5])}。需要重新走 deploy 闸门和确认", None
    return True, f"{release['by']} 于 {release['at']} 确认发布 {approved[:8]}", release


def _execute(change: Change, command: str, timeout: int = 3600) -> tuple[bool, str]:
    try:
        r = subprocess.run(command, shell=True, cwd=change.project.root, capture_output=True, text=True, errors="replace", timeout=timeout)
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
    ok, detail = _execute(change, plan["deploy"]["command"])
    record(change, "deploy", ok, by, detail, commit)
    notes.append(("发布成功：" if ok else "发布失败：") + detail)
    verify = ((plan.get("verify") or {}).get("command") or "").strip()
    if ok and verify:
        ok, detail = _execute(change, verify)
        record(change, "verify", ok, by, detail, commit)
        notes.append(("发布后检查通过：" if ok else "发布后检查失败：") + detail)
    return ok, notes


def rollback(change: Change, by: str, reason: str) -> tuple[bool, str]:
    """执行被确认的发布方案里的回滚命令。返回 (是否成功, 说明)。"""
    plan, commit = approved_plan(change)
    ok, detail = _execute(change, plan["rollback"]["command"])
    record(change, "rollback", ok, by, detail, commit, reason)
    if ok:
        with change.locked_status() as status:
            if status["stage"] == "maintain" and status["state"] in ("in_progress", "awaiting_evaluation"):
                status["state"], status["blocked_reason"] = "blocked", f"已回滚：{reason}"
    return ok, detail
