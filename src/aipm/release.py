"""发布方案、发布和回滚。

每个变更在 deploy 阶段必须有一份发布方案（deploy-plan.yaml），其中包含回滚命令。
人确认发布时批准的是一个提交，引擎之后执行的发布和回滚命令都从那个提交里的方案读取，
并且在一个停在那个提交上的临时工作区里执行，所以批准之后再改方案或脚本不会影响实际执行的内容，
主检出和变更的工作区里有什么也不影响。

执行发布和回滚的是确定性的命令，需要生产凭据，只能由人或 CI 触发，agent 会话不能触发。
"""
from __future__ import annotations

import fcntl
import json
import os
import posixpath
import re
import shlex
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from . import develop, permissions, proc, workspace
from .repo import parse_yaml, AipmError, Change, command_env, git, git_run, git_show, load_yaml, now, schema_errors
from .state import LEGACY_GLOBS

PLAN = "deploy-plan.yaml"


def plan_path(change: Change) -> Path:
    return change.path(PLAN)


def load_plan(change: Change, commit: str | None = None) -> dict | None:
    """读取发布方案。指定 commit 时读那个提交里的版本。"""
    if commit is None:
        return load_yaml(plan_path(change)) if plan_path(change).is_file() else None
    found = git_show(change.project.root, commit, f"changes/{change.id}/{PLAN}")
    if found is None:
        return None
    data = parse_yaml(found.decode("utf-8"))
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
        # releaser 写的演练命令执行的是 agent 写的东西：经过检查命令的唯一入口，环境变量是白名单，拿不到发布凭据（02-engine.md 第 20 节）
        from . import checks  # 避免循环导入
        r = checks.run(change.project, "rehearsal", rehearsal, cwd=root, change=change, timeout=1800, where="变更的工作区")
        if r.timed_out:
            return errs + [f"回滚演练超过 1800 秒未结束：{rehearsal}"]
        if r.returncode != 0:
            errs.append(f"回滚演练失败（退出码 {r.returncode}）：{rehearsal}\n{r.tail(8)}")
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
    if release.get("via") == "policy":
        # 引擎按策略代替人确认的：发布之前在要发布的提交上把全部条件重新判定一遍
        from . import policy
        if approved != target:
            return False, f"按策略确认的是 {approved[:8]}，要发布的是 {target[:8]}：策略的决定只对它判定过的那个提交有效", None
        from . import checks
        with checks.fresh():  # “当场重新运行”：不用更早的结果（审查报告 G5 的复用不用在这里）
            unmet = policy.recheck(change, release)
        if unmet:
            return False, "按策略自动发布的条件现在不满足，要由人确认：" + "；".join(unmet)[:1500], None
    if git(root, "merge-base", "--is-ancestor", approved, target) is None:
        return False, f"被确认的提交 {approved[:8]} 不在 {target[:8]} 的历史里", None
    base = change.project.base
    trunk = git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}")
    if trunk is None:  # 判定不了是不是包含主干：不能当成包含（审查报告 G6）
        return False, f"找不到主干分支 {base}（aipm.yaml 的 base_branch），判定不了被确认的提交是否包含主干，不能发布", None
    if git(root, "merge-base", "--is-ancestor", trunk, approved) is None:
        return False, (f"被确认的提交 {approved[:8]} 不包含主干 {base} 现在的提交 {trunk[:8]}：确认之后别的变更先发布了，"
                       f"照原样发布会把它们盖掉。这次确认作废，变更要跟上主干、重新过 deploy 闸门并重新确认"), None
    from . import remote  # 避免循环导入
    behind = remote.trunk_problem(change.project, approved)  # 配置了远端：别处发布、本地主干还没跟上的也算
    if behind:
        return False, behind, None
    diff = git(root, "diff", "--name-only", approved, target) or ""
    extra = [f for f in diff.splitlines() if f and not permissions.matches(f, LEGACY_GLOBS)]
    if extra:
        return False, f"{approved[:8]} 被确认之后又有改动：{'、'.join(extra[:5])}。需要重新走 deploy 闸门和确认", None
    who = "引擎按 auto_release 策略" if release.get("via") == "policy" else release["by"]
    return True, f"{who} 于 {release['at']} 确认发布 {approved[:8]}", release


def confirmation(status: dict) -> dict | None:
    """最近一次发布确认，是批准时返回它（人签名的，或引擎按策略的）。"""
    latest = approved_release(status)
    return latest if latest and latest["decision"] == "approved" else None


def unusable(change: Change) -> str | None:
    """已经确认、还没发布的那次确认是不是再也用不了了：等下去也不会好（主干前进了、确认之后又有提交、核对不过、
    按策略的条件不再满足），返回原因。没有确认、找不到要发布的提交这类不归它管的情况返回 None。"""
    if confirmation(change.status) is None:
        return None
    found = target(change)
    if found is None:
        return None
    ok, why, _ = ready(change, found)
    return None if ok else why


def void(change: Change, why: str) -> bool:
    """引擎把用不了的发布确认作废（via: engine 的“作废”记录，和退回阶段时一样），变更回到 deploy 的进行中，
    之后照常跟上主干、重新过闸门、重新确认。返回是否作废了什么。"""
    with change.locked_status() as status:
        latest: dict[str, dict] = {}
        for a in status["approvals"]:
            if a["stage"] == "deploy":
                latest[a["artifact"]] = a
        voided = False
        for artifact, a in latest.items():
            if a["decision"] != "approved":
                continue
            record = {"stage": "deploy", "artifact": artifact, "sha256": a["sha256"], "decision": "superseded", "by": "engine",
                      "at": now(), "comment": f"发布确认作废：{why}"[:1000], "via": "engine"}
            if a.get("commit"):
                record["commit"] = a["commit"]
            status["approvals"].append(record)
            voided = True
        if status["stage"] == "deploy" and status["state"] == "awaiting_release":
            status["state"], status["blocked_reason"], status["approval_reasons"] = "in_progress", None, []
    return voided


STEP_TIMEOUT = 3600  # 发布、发布后检查、回滚每条命令各自的上限（秒）


def _execute(change: Change, command: str, tree: Path, commit: str, timeout: int = STEP_TIMEOUT, reap: bool = False) -> tuple[bool, str]:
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
        status.setdefault("releases", []).append(_entry(action, ok, by, detail, commit, reason))


def _entry(action: str, ok: bool, by: str, detail: str, commit: str, reason: str = "", signal: str | None = None) -> dict:
    item = {"action": action, "ok": ok, "at": now(), "by": by, "commit": commit, "reason": reason, "detail": detail[:2000]}
    if signal:
        item["incident"] = signal  # 哪次事故引起的回滚：中断之后接着做时据此认出这一次的结果
    return item


# ---------- 回滚开始了、还没有结果（02-engine.md 25.1） ----------
# 有的回滚脚本执行两次会把出问题的版本换回来，所以“不知道执行过没有”时绝不再执行一次。执行之前在变更的状态里
# 留下 rollback_pending（和执行之后的结果在同一个文件里，结果记下的同一次保存去掉它）；执行期间持有这台机器上这个变更的
# 回滚锁。看到 rollback_pending 而锁没有人拿着：上一次回滚开始了、进程在有结果之前没了，按回滚失败交给人，不重试。

PENDING = "rollback_pending"


class RollbackBusy(AipmError):
    """另一个进程正在回滚这个变更：不能再执行一次，等它的结果。"""


def _lock_path(change: Change) -> Path:
    return change.project.root / ".aipm" / "locks" / f"rollback-{change.id}.lock"


@contextmanager
def _rollback_lock(change: Change):
    path = _lock_path(change)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RollbackBusy(f"另一个进程正在回滚 {change.id}（{path} 被占着）：不能再执行一次回滚命令，等它的结果") from None
        yield


def running(change: Change) -> bool:
    """这台机器上有没有进程正拿着这个变更的回滚锁（正在回滚）。"""
    path = _lock_path(change)
    if not path.is_file():
        return False
    with path.open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
    return False


def pending(change: Change) -> dict | None:
    """回滚开始了、还没有结果的记录（没有就是 None）。"""
    return change.status.get(PENDING)


def interrupted(change: Change) -> dict | None:
    """回滚开始了、没有结果，而且没有进程在做：上一次的回滚中断了，不知道回滚命令执行完没有。"""
    found = pending(change)
    return found if found and not running(change) else None


def abandon(change: Change, by: str, why: str) -> dict | None:
    """把中断了的回滚记成失败（结果不明），去掉“开始了”。不执行任何命令。返回原来的记录。"""
    with change.locked_status() as status:
        found = status.pop(PENDING, None)
        if found:
            detail = (f"回滚命令在 {found['at']} 开始执行（{found['by']}），之后进程中断，没有留下结果：不知道它执行完没有，"
                      f"引擎不再执行一次（有的回滚脚本执行两次会换回出问题的版本）。{why}")
            status.setdefault("releases", []).append(_entry("rollback", False, by, detail, found["commit"],
                                                            found.get("reason") or "", found.get("signal")))
    return found


def recorded_result(change: Change, signal: str, since: str) -> dict | None:
    """这次事故（signal）在 since 之后记下的回滚结果。"""
    for r in reversed(change.status.get("releases") or []):
        if r["action"] == "rollback" and r.get("incident") == signal and r["at"] >= since:
            return r
    return None


# ---------- 发布正在执行 ----------
# 发布期间变更的状态一直是 awaiting_release，最长能有几小时：同一台机器上再来一次 aipm deploy run 会和它同时执行。
# 执行期间持有这个变更的发布锁，锁文件里写着谁在什么时候开始发布哪个提交；正常结束（不论成败）清空它。
# 锁没有人拿着、内容还在：上一次发布在有结果之前中断了，不知道发布命令执行到哪一步。引擎不替人决定要不要再执行，只如实给出来。

class ReleaseBusy(AipmError):
    """另一个进程正在发布这个变更：不能再执行一次，也不能在它执行期间改这个变更的去向。"""


def _deploy_lock_path(change: Change) -> Path:
    return change.project.root / ".aipm" / "locks" / f"deploy-{change.id}.lock"


@contextmanager
def executing(change: Change, by: str):
    """执行发布期间（发布、发布后检查、失败时的回滚、记录结果）拿着发布锁。已经有人拿着时抛 ReleaseBusy。"""
    path = _deploy_lock_path(change)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as f:  # 不能用 w：没拿到锁就会清空正在执行的那一次的记录
        for attempt in range(5):
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 4:
                    raise ReleaseBusy(busy_text(change)) from None
                time.sleep(0.1)  # aipm status 看锁的那一瞬间也占着它
        status = change.status
        if (status["stage"], status["state"]) != ("deploy", "awaiting_release"):  # 等锁、签名期间别的进程发布过、撤回了
            raise AipmError(f"{change.id} 现在是 {status['stage']} / {status['state']}，已经不在等待发布的状态，没有执行发布命令。")
        f.truncate(0)
        f.write(json.dumps({"at": now(), "by": by, "commit": (confirmation(status) or {}).get("commit"),
                            "host": socket.gethostname()[:100], "pid": os.getpid()}, ensure_ascii=False))
        f.flush()
        yield
        f.truncate(0)  # 有结果了。中途抛出的错误不到这里：记录留着，和进程没了一样算中断


def _deploy_marker(change: Change) -> tuple[bool, dict | None]:
    """（有没有进程正在发布它，锁文件里的记录）。"""
    path = _deploy_lock_path(change)
    try:
        with path.open("r") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                held = False
            except BlockingIOError:
                held = True
            text = f.read()
    except OSError:
        return False, None
    try:
        data = json.loads(text) if text.strip() else None
    except ValueError:
        data = None
    return held, data if isinstance(data, dict) else None


def deploying(change: Change) -> bool:
    """这台机器上有没有进程正在发布这个变更。"""
    return _deploy_marker(change)[0]


def busy_text(change: Change) -> str:
    found = _deploy_marker(change)[1] or {}
    who = f"{found.get('by')} 在 {found.get('at')} 开始，进程 {found.get('pid')}" if found else "刚开始"
    return f"{change.id} 正在发布（{who}）：等它的结果，现在不能再执行一次，也不能撤回、退回、暂缓、取消或回滚"


def progress(change: Change, status: dict) -> dict | None:
    """正在这台机器上执行的、或开始了却没有结果的发布和回滚；都没有时 None。给 aipm status --json 用，只读。

    running 为 False 时是中断了：不知道命令执行到哪一步。回滚的记录在状态里，能看到别的机器上的，那时判断不了有没有在执行，running 是 None。"""
    found = status.get(PENDING)
    if found:
        here = found.get("host") == socket.gethostname()[:100]
        return {"action": "rollback", "running": running(change) if here else None,
                **{k: found.get(k) for k in ("at", "by", "commit", "host", "pid")}}
    held, data = _deploy_marker(change)
    if held:
        return {"action": "deploy", "running": True, **{k: (data or {}).get(k) for k in ("at", "by", "commit", "host", "pid")}}
    confirmed = confirmation(status)
    # 中断的记录只在还等着发布同一个提交时有意义：撤回、回滚、重新确认之后就过去了
    if data and status["state"] == "awaiting_release" and confirmed and confirmed.get("commit") == data.get("commit"):
        return {"action": "deploy", "running": False, **{k: data.get(k) for k in ("at", "by", "commit", "host", "pid")}}
    return None


def live(status: dict) -> dict | None:
    """这个变更现在算在线上的那次发布：最后一次成功的发布，之后没有成功回滚过。没有就是 None。"""
    last = last_deploy(status)
    if last is None:
        return None
    releases = status.get("releases") or []
    after = releases[max(i for i, r in enumerate(releases) if r is last) + 1:]
    return None if any(r["action"] == "rollback" and r["ok"] for r in after) else last


def sheet(change: Change) -> dict:
    """发布审核单的内容（aipm deploy show），只读：不运行闸门，不作废确认。有发布确认时是被确认的提交里的方案（发布和回滚执行的就是它），
    还没确认时是变更分支现在的提交里的（aipm approve 确认的就是它）。"""
    status, root = change.status, change.project.root
    confirmed = confirmation(status)
    commit = confirmed["commit"] if confirmed else target(change) if change.project.uses_git else None
    plan, problem = None, None
    if commit is None:
        problem = "找不到要发布的提交"
    else:
        plan = load_plan(change, commit)
        errors = schema_errors(plan, "deploy-plan") if plan else []
        if plan is None:
            problem = f"提交 {commit[:8]} 里没有发布方案（{PLAN}）"
        elif errors:
            plan, problem = None, f"提交 {commit[:8]} 里的发布方案不合法：" + "；".join(str(e) for e in errors[:3])
    size = None
    if commit and not live(status):  # 发布之后主干已经包含它，和主干比没有意义
        stat = git(root, "diff", "--numstat", f"refs/heads/{change.project.base}...{commit}")
        if stat is not None:
            rows = [r.split("\t") for r in stat.splitlines() if r.count("\t") >= 2]
            count = lambda i: sum(int(r[i]) for r in rows if r[i].isdigit())  # noqa: E731（二进制文件是 -）
            size = {"files": len(rows), "insertions": count(0), "deletions": count(1)}
    return {"change_id": change.id, "stage": status["stage"], "state": status["state"], "commit": commit,
            "confirmation": {k: confirmed.get(k) for k in ("by", "at", "via", "commit")} if confirmed else None,
            "plan": plan, "problem": problem, "size": size, "live": live(status), "step_timeout_seconds": STEP_TIMEOUT,
            "release_run": progress(change, status)}


def rollback_plan_problem(change: Change, commit: str) -> str | None:
    """只回滚有被确认过的回滚方案的发布（第 25.2 节）：这个变更最近一次发布确认是批准、确认的就是线上的那个提交。
    只看状态，不读 git（读方案时 git 判定不了按回滚失败处理，在 rollback 里）。"""
    confirmed = confirmation(change.status)
    if confirmed is None:
        return f"{change.id} 没有有效的发布确认（被作废、驳回过，或从来没有），没有被确认过的回滚方案"
    if confirmed.get("commit") != commit:
        return f"{change.id} 被确认的是 {str(confirmed.get('commit'))[:10]}，线上的是 {commit[:10]}：线上这一版没有被确认过的回滚方案"
    return None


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


def rollback(change: Change, by: str, reason: str, signal: str | None = None) -> tuple[bool, str]:
    """执行被确认的发布方案里的回滚命令。返回 (是否成功, 说明)。成功时变更不再算已发布（reopen）。

    执行之前留下“开始了”（rollback_pending），执行之后在同一次保存里记下结果、去掉它。上一次回滚开始了、没有结果的，
    这里不执行，按回滚失败返回（02-engine.md 25.1）。另一个进程正在回滚它时抛 RollbackBusy，什么都不做。"""
    from . import steps  # 避免循环导入

    confirmed = approved_release(change.status)
    with _rollback_lock(change):
        stale = abandon(change, by, "这次不执行回滚，按回滚失败交给人") if pending(change) else None
        if stale:
            return False, f"上一次回滚（{stale['at']}，{stale['by']}）开始执行之后中断了，不知道执行完没有：不再执行一次，按回滚失败交给人"
        try:
            plan, commit = approved_plan(change)
        except AipmError as e:
            if not confirmed or confirmed["decision"] != "approved":
                raise  # 从来没有确认过发布：没有可回滚的，是用法不对
            # 读不到被确认的方案（git 查询超时、出错）：回滚命令没有执行。按回滚失败处理，调用方会发起紧急处理。
            # 不能让错误直接冒出去：事故已经记下了，冒出去的话之后的探测不会再回滚，也没有人被叫到
            record_result(change, False, by, f"回滚命令没有执行：{e}", confirmed["commit"], reason, signal)
            return False, f"回滚命令没有执行：{e}"
        with change.locked_status() as status:
            status[PENDING] = {"at": now(), "by": by, "commit": commit, "reason": reason[:500], "signal": signal,
                               "host": socket.gethostname()[:100], "pid": os.getpid()}
        steps.reached("marker")
        try:
            with workspace.release_tree(change, commit) as tree:
                ok, detail = _execute(change, plan["rollback"]["command"], tree, commit)
        except AipmError as e:
            # 检出不了被确认的提交：回滚命令没有执行（执行之后的清理出错不会到这里，workspace.release_tree）
            ok, detail = False, f"回滚命令没有执行：{e}"
        steps.reached("executed")
        record_result(change, ok, by, detail, commit, reason, signal)
    steps.reached("recorded")
    if ok:
        reopen(change, reason, commit, signal)
    return ok, detail


def record_result(change: Change, ok: bool, by: str, detail: str, commit: str, reason: str, signal: str | None) -> None:
    """回滚的结果：和去掉“开始了”在同一次保存里。"""
    with change.locked_status() as status:
        status.pop(PENDING, None)
        status.setdefault("releases", []).append(_entry("rollback", ok, by, detail, commit, reason, signal))


ROLLED_BACK_NEXT = ("线上已退回发布之前的版本，这个变更不再算已发布。下一步由人决定：查明原因后 aipm resume"
                    "（人确认的发布确认仍然有效时回到等待发布，可以再次 aipm deploy run；按策略的确认只用于一次发布，"
                    "恢复时作废，回到 deploy 重新确认），或 aipm regress / aipm cancel")


def reopen(change: Change, reason: str, commit: str, signal: str | None = None) -> None:
    """回滚成功：不论变更之前在 deploy、maintain 还是已经完成，都回到 deploy 阶段并暂停，如实表示“没有在线上”。
    取消了的变更保持取消。变更完成后分支已经清理掉的，在被回滚的提交上重建变更分支，文档和工作区找得回来。"""
    from . import handoff  # 避免循环导入

    with change.locked_status() as status:
        if status["state"] == "cancelled":
            return
        # 交给人，和别的暂停一样经过 handoff.pause：记下原因、人能运行的命令，发提醒
        handoff.pause(change.project, change.id, f"已回滚：{reason}。{ROLLED_BACK_NEXT}", status=status, gate=handoff.ROLLBACK, signal=signal,
                      quote=f"回滚的原因：{reason}；被回滚的提交 {commit[:10]}",
                      stage="deploy" if "deploy" in change.lane["stages"] else None,
                      states=("in_progress", "awaiting_approval", "awaiting_release", "awaiting_evaluation", "done", "blocked"),
                      commands=[f"aipm resume --change {change.id} --reason \"<查明的原因>\"（发布确认仍然有效时回到等待发布）",
                                f"aipm regress --change {change.id} --to <plan|design|architect> --reason \"<理由>\"",
                                f"aipm cancel --change {change.id} --reason \"<理由>\""])
        branch = status["branch"]
    root = change.project.root
    if change.project.uses_git and git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is None:
        git_run(root, "branch", branch, commit)


def last_rollback(status: dict) -> dict | None:
    return next((r for r in reversed(status.get("releases") or []) if r["action"] == "rollback"), None)


def last_deploy(status: dict) -> dict | None:
    """最后一次成功的发布（之后的发布后检查也通过了），不管之后有没有被回滚。"""
    found = None
    for r in status.get("releases") or []:
        if r["action"] == "deploy":
            found = r if r["ok"] else None
        elif r["action"] == "verify" and not r["ok"]:
            found = None
    return found
