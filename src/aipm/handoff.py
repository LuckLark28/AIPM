"""交给人：变更停下来等人决定的唯一途径（审查报告 C4、C5）。

引擎自己处理不了、角色也修不了的事，都经过这里的 pause：变更转为暂停，状态里记下是哪个闸门（或哪件事）、
原话、人接下来能运行的命令，并发一条提醒信号。不论是闸门没有归属、返工次数用完、连续没有进展、费用超限、
审查谈不拢、变更请求要人裁决、熔断、发布被回滚，还是角色用 aipm escalate 上报问题，都走这一个函数，
不在调用点各写一份“把状态改成 blocked”。tests/test_ownership.py 扫一遍源码，核对没有别处直接改。

规则见 docs/design/02-engine.md 第 19 节。
"""
from __future__ import annotations

from . import history, maintain
from .repo import Project, now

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
