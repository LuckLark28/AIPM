"""批准时重新审查（03-workbench.md 9.4，02-engine.md 16.1）：先签名，审查通过后才生效。

等人审批时，被独立审查过的内容（design 的 spec、architect 的技术方案）又改过，审查结论作废。以前这时批准被拒绝，人只能驳回，
驳回又会重新启动起草的角色。现在人仍然可以 aipm approve：

- 只在唯一没通过的闸门是“审查之后内容变了”（D4 或 A4，归属只有 review）时。别的闸门不通过照旧拒绝，什么签名都不记。
- 签名照常绑定这时文档的内容（文档的哈希），被签的内容里另写明 after_review（哪种审查、这时被审内容的指纹）：
  这份签名只有在对这份内容的重新审查通过之后才算批准。状态仍是 awaiting_approval，另记一条 rereview（state: waiting）。
- 引擎请 reviewer 重新审查（不启动起草的角色）。审查有结论之后由引擎（调度器的 rereview 动作）核对、处理：
  通过、文档和签名时逐字节相同、签名仍然有效、签名人仍然有权批准 → 用记下的签名批准，进入下一阶段，
  审批记录带 after_review（审查、指纹、第几轮、生效时间）；不通过 → 签名作废，回到等人处理，不启动起草的角色。
- 签名之后到审查有结论之前，文档只读：内容再变、人撤回、驳回、暂缓、暂停、退回、取消、改通道，签名都作废，记下原因。

状态只由引擎改：这里的 normalize 由 Change.save_status 调用（和 paused 一样），任何一条路径让变更离开等审批、离开这个阶段、
换了通道，等着的签名就作废，不需要每个命令各自记得。流转记录里的 rereview 记录（signed、voided、effective）由
history.status_events 按保存前后的 rereview 产生。
"""
from __future__ import annotations

import copy
import json

from .repo import Change, now

# 有独立审查、可以先签名后审查的阶段 → 审查的种类。plan 的 intent 没有独立审查，deploy 批准的是提交，都不适用
KINDS = {"design": "spec", "architect": "plan"}
GATES = {"design": "D4", "architect": "A4"}
# 签名作废的原因（rereview.void_reason，流转记录 rereview 的 reason）
VOID_REASONS = {
    "review_failed": "重新审查没有通过",
    "content_changed": "签名之后被审的内容又变了",
    "signature_invalid": "签名核对不过，或签名人已无权批准",
    "gates_failed": "重新审查通过了，但别的闸门在审查之后不通过",
    "withdrawn": "人撤回了签名",
    "rejected": "人撤回签名并驳回",
    "paused": "变更暂停，交给人处理",
    "suspended": "人暂缓了变更",
    "cancelled": "变更被取消",
    "stage_changed": "变更离开了这个阶段（退回或推进）",
    "lane_changed": "变更改了通道",
    "state_changed": "变更不再等审批",
}


def kind_for(stage: str) -> str | None:
    return KINDS.get(stage)


def waiting(status: dict) -> dict | None:
    """已经签名、在等重新审查的记录；没有时 None。"""
    r = status.get("rereview")
    return r if isinstance(r, dict) and r.get("state") == "waiting" else None


def public(record: dict | None) -> dict | None:
    """给人和客户端看的：去掉被签的内容和签名本身（它们在 status.yaml 和 audit/human.jsonl 里），只说有没有签名。"""
    if not record:
        return None
    out = {k: v for k, v in record.items() if k != "signed"}
    out["has_signature"] = bool(record.get("signed"))
    if record.get("void_reason"):
        out["void_reason_text"] = VOID_REASONS.get(record["void_reason"], record["void_reason"])
    return out


def void(record: dict, reason: str, detail: str | None = None) -> dict:
    """把等着的签名记为作废。签名本身去掉（作废的签名不能再被用来批准），其余留着给人看。"""
    record["state"] = "voided"
    record["voided_at"] = now()
    record["void_reason"] = reason
    record["void_detail"] = " ".join(str(detail or VOID_REASONS.get(reason, reason)).split())[:1500]
    record.pop("signed", None)
    return record


def implied_void(status: dict, record: dict) -> tuple[str, str] | None:
    """状态本身说明等着的签名用不了了：返回（原因，说明）；还在等就是 None。"""
    stage, state = status.get("stage"), status.get("state")
    if stage != record.get("stage"):
        return "stage_changed", f"变更从 {record.get('stage')} 阶段到了 {stage} 阶段"
    if status.get("lane") != record.get("lane"):
        return "lane_changed", f"通道从 {record.get('lane')} 改成了 {status.get('lane')}"
    if state == "cancelled":
        return "cancelled", status.get("blocked_reason") or VOID_REASONS["cancelled"]
    if state == "blocked":
        from . import handoff  # 避免循环导入
        if handoff.suspended(status):
            return "suspended", status.get("blocked_reason") or VOID_REASONS["suspended"]
        return "paused", status.get("blocked_reason") or VOID_REASONS["paused"]
    if state != "awaiting_approval":
        return "state_changed", f"状态变成了 {state}"
    return None


def normalize(before: dict | None, status: dict) -> None:
    """Change.save_status 在写入之前调用：等着的签名在变更离开等审批（或这个阶段、这个通道）时作废；
    作废的记录留着给人看，直到变更离开这个阶段、结束，或下一次进入等审批（那时是新的一次审批）。"""
    r = status.get("rereview")
    if not isinstance(r, dict):
        status.pop("rereview", None)
        return
    if r.get("state") == "waiting":
        found = implied_void(status, r)
        if found:
            void(r, *found)
    entering = (before is not None and before.get("state") != "awaiting_approval" and status.get("state") == "awaiting_approval")
    if (status.get("stage") != r.get("stage") or status.get("state") in ("done", "cancelled")
            or (r.get("state") == "voided" and entering)):
        status.pop("rereview")


def new_record(status: dict, kind: str, by: str, signed: dict | None, artifacts: dict, fingerprint: str, comment: str,
               next_round: int) -> dict:
    """签名之后记下的等重新审查的记录。signed_at 是被签的内容里的时间（没有启用签名时是现在）。"""
    signed_at = json.loads(signed["payload"]).get("at") if signed else now()
    record = {"state": "waiting", "stage": status["stage"], "review": kind, "lane": status["lane"], "by": by,
              "signed_at": signed_at, "artifacts": dict(artifacts), "fingerprint": fingerprint, "comment": comment,
              "round": next_round}
    if signed:
        record["signed"] = copy.deepcopy(signed)
    return record


def approval_records(record: dict, round_no: int, effective_at: str) -> list[dict]:
    """审查通过之后，用记下的签名写的审批记录：每个文档一条，时间是签名的时间，带 after_review。"""
    extra = {"signed": copy.deepcopy(record["signed"])} if record.get("signed") else {}
    after = {"review": record["review"], "fingerprint": record["fingerprint"], "round": round_no, "effective_at": effective_at}
    return [{"stage": record["stage"], "artifact": name, "sha256": digest, "decision": "approved", "by": record["by"],
             "at": record["signed_at"], "comment": record.get("comment") or "", **extra, "after_review": dict(after)}
            for name, digest in record["artifacts"].items()]


def passing_round(data: dict, fingerprint: str, signed_at: str, round_no: int | None = None) -> tuple[int | None, str | None]:
    """审查记录里对这份内容、在签名之后完成、每一条都满足的一轮：返回（第几轮，问题）。
    round_no 给出时只看那一轮（G3 核对记下的轮次）；不给时看最后一轮（引擎处理结论时）。"""
    rounds = data.get("rounds") or []
    if not rounds:
        return None, "审查记录里没有任何完成的一轮"
    index = (round_no - 1) if round_no else len(rounds) - 1
    if index < 0 or index >= len(rounds):
        return None, f"审查记录里没有第 {round_no} 轮"
    entry = rounds[index]
    if entry.get("fingerprint") != fingerprint:
        return None, f"第 {index + 1} 轮审查的不是签名时的内容"
    if str(entry.get("at") or "") < str(signed_at or ""):
        return None, f"第 {index + 1} 轮审查在签名之前就结束了，不是签名之后的重新审查"
    verdicts = entry.get("verdicts") or {}
    items = entry.get("items") or list(verdicts)
    bad = [i for i in items if (verdicts.get(i) or {}).get("verdict") != "pass"]
    if not items or bad:
        return None, f"第 {index + 1} 轮审查有不满足或没有结论的条目：{'、'.join(bad) or '（没有条目）'}"
    return index + 1, None


def record_problem(change: Change, a: dict) -> str | None:
    """闸门 G3 用：一条人的批准记录和“先签名后审查”是否一致。
    - 被签的内容写着 after_review（要等重新审查）而记录没有审查结论：签名在审查通过之前不算批准；
    - 记录写着 after_review 而签名里没有：结论是后加的；
    - 两边的审查种类、指纹要一致，审查记录里记下的那一轮是签名之后、对这份内容、每一条都满足，审查记录没有被绕过引擎改过。"""
    from . import review, signing  # 避免循环导入

    if a.get("decision") != "approved" or a.get("via"):
        return None
    claimed = None
    if signing.enabled(change.project) and isinstance(a.get("signed"), dict):
        try:
            claimed = json.loads(a["signed"]["payload"]).get("after_review")
        except (ValueError, TypeError, KeyError):
            return None  # 签名本身的问题由 signing.approval_problem 报
    has = a.get("after_review")
    if claimed and not has:
        return "签名写明要等重新审查通过才生效，记录里没有审查通过的结论"
    if not has:
        return None
    if signing.enabled(change.project):
        if not claimed:
            return "记录写着经重新审查生效，签名里没有要等重新审查的内容"
        if claimed.get("review") != has.get("review") or claimed.get("fingerprint") != has.get("fingerprint"):
            return "记录里的重新审查和签名里写的不是同一份内容"
    kind = has.get("review")
    if kind not in review.KINDS:
        return f"没有 {kind} 这种审查"
    forged = review.tampered(change, kind)
    if forged:
        return forged
    _, why = passing_round(review.load(change, kind), has.get("fingerprint"), a.get("at"), has.get("round"))
    return f"重新审查的结论核对不过：{why}" if why else None


def status_lines(status: dict) -> list[str]:
    """aipm status 的文字输出里这一段。"""
    r = status.get("rereview")
    if not isinstance(r, dict):
        return []
    what = {"spec": "spec（对照 intent）", "plan": "技术方案（对照 spec）"}.get(r.get("review"), r.get("review"))
    if r.get("state") == "waiting":
        return [f"已签名，等重新审查：{r['by']} 在 {r['signed_at']} 签名批准 {r['stage']}（{'、'.join(r.get('artifacts') or {})}）。"
                f"审查者在重新审查{what}，通过后按这次签名进入下一阶段，不通过这次签名作废、回到等人处理。这期间文档只读",
                f"  撤回签名：aipm approve --withdraw --change {status['change_id']} --reason \"<理由>\"（回到等审批）；"
                f"撤回并退回修改：aipm reject --change {status['change_id']} --reason \"<理由>\""]
    return [f"上一次签名已作废：{r['by']} 在 {r['signed_at']} 签名，{r.get('voided_at')} 作废，"
            f"原因：{VOID_REASONS.get(r.get('void_reason'), r.get('void_reason'))}。{r.get('void_detail') or ''}".rstrip()]
