"""交给人：变更停下来等人决定的唯一途径（审查报告 C4、C5）。

引擎自己处理不了、角色也修不了的事，都经过这里的 pause：变更转为暂停，状态里记下是哪个闸门（或哪件事）、
原话、人接下来能运行的命令，并发一条提醒信号。不论是闸门没有归属、返工次数用完、连续没有进展、费用超限、
审查谈不拢、变更请求要人裁决、熔断、发布被回滚，还是角色用 aipm escalate 上报问题，都走这一个函数，
不在调用点各写一份“把状态改成 blocked”。tests/test_ownership.py 扫一遍源码，核对没有别处直接改。

规则见 docs/design/02-engine.md 第 19 节。
"""
from __future__ import annotations

from . import history, maintain
from .repo import AipmError, Project, now

PAUSABLE = ("in_progress", "awaiting_approval", "awaiting_release")
QUOTE_MAX = 1500

# 不是闸门引起的暂停，gate 写触发它的事
ESCALATION = "上报"
STALL = "无进展"
COST = "费用上限"
REVIEW_ROUNDS = "审查轮数"
BREAKER = "熔断"
CHANGE_REQUEST = "变更请求"
TEST_FIX = "修复次数"
MERGE = "合并"
CATCH_UP = "跟上主干"
ROLLBACK = "回滚"
# 人主动暂缓（aipm suspend，02-engine.md 19.7）：gate 和 key 都是固定值，客户端据此把它和别的暂停分开
SUSPENDED = "暂缓"
SUSPENDED_KEY = "suspended"
SUSPENDABLE_STAGES = ("plan", "design", "architect", "develop", "deploy")  # 只在上线之前
SUSPENDABLE_STATES = PAUSABLE + ("blocked",)


def default_commands(change_id: str) -> list[str]:
    """人处理完之后能运行的命令。具体的暂停可以给出更具体的。"""
    return [f"aipm resume --change {change_id} --reason \"<怎么处理的>\"",
            f"aipm regress --change {change_id} --to <plan|design|architect> --reason \"<理由>\"",
            f"aipm cancel --change {change_id} --reason \"<理由>\""]


def _flat(quote) -> str:
    text = quote if isinstance(quote, str) else "；".join(str(q) for q in quote or [])
    text = " ".join(text.split())
    return text if len(text) <= QUOTE_MAX else text[:QUOTE_MAX] + f"…（截断，原长 {len(text)} 字）"


def pause(project: Project, change_id: str, why: str, advice: str | None = None, *, gate: str = "", quote=None,
          commands: list[str] | None = None, key: str | None = None, status: dict | None = None, stage: str | None = None,
          states: tuple[str, ...] = PAUSABLE, signal: str | None = None) -> str:
    """暂停变更，把问题带给人。返回提醒信号的 ID。

    why：给人看的一句话（成为 blocked_reason）；gate：哪个闸门，不是闸门引起的写触发它的事（上报、无进展……）；
    quote：原话（闸门的说明、角色的问题）；commands：人接下来能运行的命令，不给时是恢复、退回、取消；
    advice：旧的调用方式里给人的建议，放进提醒里；key：和别的对象的联系（变更请求、上报的问题），解除暂停时据此对应。
    status：调用方已经在变更的锁里拿着 status.yaml 时传进来，这里只改它，由调用方保存；否则这里自己加锁保存。
    stage：同时把阶段改成它（回滚之后回到 deploy）。states：哪些状态会被暂停，其余状态只发提醒、不改状态。
    signal：已经有一条发给人的信号说的就是这件事（健康探测、监控项判定的事故，on_incident 已经通知了人）时，用它，不另发提醒。
    已经暂停的变更不改原来的暂停原因（第一个原因为准），只另发一条提醒。"""
    text = _flat(quote) or _flat(why)  # 原话一定有：调用方没给时就是这句原因本身
    cmds = list(commands or default_commands(change_id))
    summary = f"{change_id}：{why}"
    if text and text not in why:
        summary += f"。原话：{text[:600]}"
    if advice:
        summary += f"。{advice}"
    summary += "。下一步：" + "；".join(cmds)
    from . import isolation  # 避免循环导入
    unboxed = isolation.describe(project)  # 没有隔离时写明（第 26 节）：只看缓存的自检结果，不运行任何东西
    if unboxed:
        summary += "。注意：" + "；".join(unboxed)
    sig = signal or maintain.ingest(project, type="reminder", source="engine", change=change_id, severity="high", summary=summary)["id"]
    history.log(project, {"type": "pause", "change": change_id, "why": why, "gate": gate or None, "signal": sig})
    record = {"gate": gate or "（未写明）", "quote": text, "commands": cmds, "signal": sig, "at": now()}
    if key:
        record["key"] = key

    def apply(s: dict) -> None:
        if s["state"] not in states:
            return
        record["from"] = s["state"]
        if stage:
            s["stage"] = stage
        s["state"], s["blocked_reason"] = "blocked", why
        s["paused"] = record

    if status is not None:
        apply(status)
    else:
        with history.engine(why), project.change(change_id).locked_status() as s:
            apply(s)
    return sig


def close_reminders(project: Project, change_id: str, state: str) -> None:
    """变更离开暂停了（回答、恢复、退回、取消……）：引擎为它的暂停发的提醒都关掉，不要人处理完一件事再来点一次“忽略”。
    由 Change.save_status 调用。只关提醒：回滚引起的暂停用的是事故信号，那个由人或复盘了结。人已经处理掉的不动。"""
    mine = {e.get("signal") for e in history.read(project) if e.get("type") == "pause" and e.get("change") == change_id}
    if not any(s["id"] in mine and s["status"] == "new" and s["type"] == "reminder" for s in maintain.signals(project)):
        return
    with maintain.project_lock(project):
        for s in maintain.signals(project):
            if s["id"] in mine and s["status"] == "new" and s["type"] == "reminder":
                s.update(status="dismissed", dismissed={"by": "engine", "at": now(), "reason": f"{change_id} 已经不在暂停了（{state}）"})
                maintain._save(project, "signal", s)


def paused_by(status: dict, kind: str | None = None) -> dict | None:
    """这个变更现在的暂停记录（只在暂停时有意义）。kind 给出时只在 gate 是它时返回。"""
    p = status.get("paused") if status.get("state") == "blocked" else None
    if p and kind is not None and p.get("gate") != kind:
        return None
    return p


def waits_for(status: dict, key: str) -> bool:
    """变更是不是因为 key（变更请求、熔断、上报的问题）暂停着。旧的状态文件把变更请求的编号直接写在暂停原因里，也认。"""
    if status.get("state") != "blocked":
        return False
    p = status.get("paused") or {}
    return p.get("key") == key or status.get("blocked_reason") == key


# ---------- 人主动暂缓（aipm suspend）和从暂缓恢复 ----------

def suspended(status: dict) -> dict | None:
    """变更是不是被人主动暂缓着：是就返回暂缓的记录（paused），否则 None。"""
    p = paused_by(status)
    return p if p and p.get("key") == SUSPENDED_KEY else None


def hidden_while_suspended(statuses: dict[str, dict]) -> tuple[set[str], set[str]]:
    """暂缓期间不出现在任何等人的列表里，也不提醒（03-workbench.md 9.1、9.2）：返回（暂缓着的变更，要一起藏起来的信号）。
    信号是暂缓之前那条暂停的提醒（paused.held 里的 signal，可能是事故信号：回滚引起的暂停用事故信号本身）。
    别的提醒信号由调用方按变更号跳过。恢复之后这些都重新列出：它们本来就还在，只是这里不再藏。"""
    changes, signals = set(), set()
    for cid, status in statuses.items():
        record = suspended(status)
        if record is None:
            continue
        changes.add(cid)
        held = (record.get("held") or {}).get("paused") or {}
        if held.get("signal"):
            signals.add(held["signal"])
    return changes, signals


def suspended_hint(change_id: str, status: dict) -> str:
    """暂缓着的变更上，只能在特定状态下做的命令被拒绝时给人看的话。"""
    p = suspended(status) or {}
    return (f"{change_id} 已暂缓（{p.get('by') or '人'} 在 {p.get('at') or '—'} 叫停：{p.get('quote') or '没有写理由'}），"
            f"暂缓期间不能做这件事。先 aipm resume --change {change_id} --reason \"<理由>\" 回到暂缓之前的状态"
            f"（{p.get('from') or 'in_progress'}），再做")


def suspend_problem(status: dict) -> str | None:
    """现在能不能暂缓：只在上线之前（plan 到 deploy），没有完成、取消，没有已经暂缓。返回不能的原因。"""
    stage, state = status["stage"], status["state"]
    if state in ("done", "cancelled"):
        return f"已经是 {state}，没有可以暂缓的"
    if stage == "maintain" or state == "awaiting_evaluation":
        return f"已经上线（{stage} / {state}），暂缓只在上线之前（plan 到 deploy）可用"
    if stage not in SUSPENDABLE_STAGES or state not in SUSPENDABLE_STATES:
        return f"现在是 {stage} / {state}，暂缓只在上线之前（plan 到 deploy）可用"
    if suspended(status):
        p = suspended(status)
        return f"已经暂缓了（{p.get('by')} 在 {p.get('at')}：{p.get('quote')}），不用再暂缓。要继续用 aipm resume"
    return None


def suspend(project: Project, change_id: str, status: dict, by: str, reason: str) -> dict:
    """人主动暂缓：变更转为暂停（state: blocked），暂停记录的 gate 是“暂缓”、key 是 suspended，from 是暂缓之前的状态。
    调用方拿着变更的锁和 status.yaml，由它保存。不关闭工作区、不清任何计数、不发提醒（暂缓期间不提醒人）。

    原来就暂停着（等人处理）的：原来的暂停记录和暂停原因整个存进 held，恢复时原样放回去，原来的事项重新等人处理。"""
    problem = suspend_problem(status)
    if problem:
        raise AipmError(f"{change_id} {problem}。")
    why = f"{by} 暂缓：{_flat(reason)}"
    record = {"gate": SUSPENDED, "key": SUSPENDED_KEY, "quote": _flat(reason),
              "commands": [f"aipm resume --change {change_id} --reason \"<理由>\"（回到暂缓之前的状态，计数都不清）",
                           f"aipm cancel --change {change_id} --reason \"<理由>\""],
              "signal": None, "at": now(), "from": status["state"], "by": by}
    if status["state"] == "blocked":
        record["held"] = {"paused": status.get("paused"), "blocked_reason": status.get("blocked_reason")}
    # 单独的记录类型：不记成 pause（那是引擎交给人，aipm stats 按它数人工介入）
    history.record(project, "suspend", change=change_id, before=status["state"], why=why)
    status["state"], status["blocked_reason"] = "blocked", why
    status["paused"] = record
    return record


def unsuspend(project: Project, status: dict, why: str) -> str:
    """从暂缓恢复：回到暂缓之前的状态。返回暂缓之前的状态（awaiting_release 时这里先回到 in_progress，
    由调用方核对发布确认：仍然有效再回到 awaiting_release，和上报的问题回答完之后一样）。调用方拿着锁、保存。
    原来暂停着的，原来的暂停记录和原因原样放回去。"""
    record = suspended(status)
    if record is None:
        raise AipmError(f"{status.get('change_id')} 没有被暂缓。")
    before = record.get("from") or "in_progress"
    history.record(project, "unsuspend", change=status["change_id"], before=before, why=why)
    if before == "blocked":
        held = record.get("held") or {}
        status["state"], status["blocked_reason"] = "blocked", held.get("blocked_reason")
        if held.get("paused"):
            status["paused"] = held["paused"]
        else:
            status.pop("paused", None)
    else:
        status["state"] = "in_progress" if before == "awaiting_release" else before
        status["blocked_reason"] = None
    return before
