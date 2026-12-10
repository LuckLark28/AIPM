"""待人处理的汇总和调度器的状态（03-workbench.md 第 4 节、9.2；规则见 02-engine.md 第 27 节）。

- collect() 一次列出所有等人处理的事项：审批、发布确认、交给人的暂停、由人提出停在需求阶段的变更、角色上报的问题、
  要人裁决的变更请求和测试争议、上线评估、需求候选、逾期的 hotfix 复盘、未处理的事故和提醒。每项有固定的类型（TYPES）、
  所属变更、标题和原话、从什么时候开始等、人能运行的命令和这一类自己的字段（detail），按阻塞的影响面排序（RANK）。
- 每项的 discussion：这个变更或候选上开着的讨论（02-engine.md 第 30 节，本机的标记），没有时 null；discussions 列出全部开着的。
- 变更的事项另有 discuss：现在能不能开讨论、和哪个角色、是不是只读（discuss.offer；暂停着时也能讨论，30.2），别的事项是 null。
- 只读：读状态文件、流转记录、变更文档和本机的调度记录，不写任何东西，不产生状态提交、不写流转记录。
- 人主动暂缓的变更（9.1）和它名下的事项都不列：原来的暂停（paused.held）、那条暂停的提醒信号、待定问题、上报的问题、
  变更请求、别的提醒。恢复之后这些照旧还在，重新列出。aipm dispatch 的等待列表用同一个过滤（handoff.hidden_while_suspended）。
- 调度器的状态：调度锁现在是否被占着（试一下锁，不等）和锁里记的开始时间；最近一次调度的开始、结束时间和结果
  记在本机的 .aipm/locks/dispatch-last.json（record_dispatch，由 aipm dispatch 在锁里写），不进状态分支。
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import threading
from datetime import datetime, timezone

from . import cr as crs
from . import discuss, handoff, history, maintain, permissions, questions, release, reqdoc, rereview
from .repo import Change, Project, now

# 事项的类型。字段名定了就写进了 02-engine.md 27.1，客户端照着解析：只增不改
TYPES = (
    "incident",             # 未处理的事故信号（引擎没有自动修好的）
    "rolled_back",          # 发布被回滚后的暂停（paused.gate 是“回滚”）
    "release_approval",     # deploy 阶段等人确认发布
    "awaiting_release",     # 人已确认发布，等执行发布（aipm deploy run）；按策略确认的由调度器执行，不列
    "paused",               # 交给人的暂停：无进展、费用上限、审查轮数、熔断、修复次数、合并、跟上主干、归人的闸门……
    "approved_doc_edited",  # 已批准的文档被改动（paused.gate 是 G1）
    "approval",             # plan、design、architect 阶段等人审批
    "plan_discussion",      # 由人提出、停在需求阶段的变更：没有角色在做，等人和 AI 讨论后提交、批准
    "question",             # 角色上报的问题（变更里的 Q-n；triager 上报的是项目级的，change_id 为 null）
    "change_request",       # 要人裁决的变更请求：L3、L4、破坏性的 L2
    "test_dispute",         # 升级到人的测试争议
    "evaluation",           # 上线评估：观察期结束后等人评估不可度量的成功标准
    "postmortem_overdue",   # 逾期的 hotfix 复盘（候选），存在时不能再开新的 hotfix
    "candidate",            # 需求候选
    "reminder",             # 其余没处理的提醒信号（偶发失败的提醒、会话启动不起来……）
)
# 按阻塞的影响面排序：数字小的在前，同一组里等得久的在前。事故的修复变更（status.yaml 有 incident）名下的事项都在第 0 组
RANK = {"incident": 0, "rolled_back": 0, "release_approval": 1, "awaiting_release": 1, "paused": 2, "approved_doc_edited": 2,
        "approval": 3, "plan_discussion": 3, "question": 4, "change_request": 4, "test_dispute": 4, "evaluation": 5,
        "postmortem_overdue": 6, "candidate": 7, "reminder": 8}
TITLES = {"incident": "事故", "rolled_back": "已回滚，等你决定", "release_approval": "发布确认", "awaiting_release": "等执行发布",
          "paused": "交给人的暂停", "approved_doc_edited": "已批准的文档被改动", "approval": "阶段审批",
          "plan_discussion": "需求等你和 AI 讨论", "question": "角色上报的问题", "change_request": "变更请求",
          "test_dispute": "测试争议", "evaluation": "上线评估", "postmortem_overdue": "逾期的 hotfix 复盘",
          "candidate": "需求候选", "reminder": "提醒"}
DOC_OF_STAGE = {"plan": "intent.md", "design": "spec.md"}  # 待定问题要在这个阶段批准之前答完的文档

LOCK = ".aipm/locks/dispatch.lock"
LAST_RUN = ".aipm/locks/dispatch-last.json"
_LOCK_TEXT = re.compile(r"进程 (\d+)，(\S+) 开始")


# ---------- 时间 ----------

def parse_time(text) -> datetime | None:
    """引擎写的时间（2026-01-31T00:00:00Z）。读不懂时 None：等了多久就算不出来，不当成 0。"""
    if not text:
        return None
    try:
        return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            found = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        except ValueError:
            return None
        return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def waited(since, at) -> int | None:
    """从 since 到 at 的整秒数。任何一个读不懂就是 None；at 早于 since（时钟不一致）按 0。"""
    a, b = parse_time(since), parse_time(at)
    return None if a is None or b is None else max(0, int((b - a).total_seconds()))


# ---------- 事项 ----------

def _item(type_: str, key: str, *, status: dict | None = None, change_id: str | None = None, title: str, text: str | None,
          since: str | None, commands: list[str], detail: dict) -> dict:
    fix = bool(status and status.get("incident"))
    return {"type": type_, "key": key, "change_id": change_id or (status or {}).get("change_id"), "title": title,
            "text": text, "lane": (status or {}).get("lane"), "stage": (status or {}).get("stage"),
            "state": (status or {}).get("state"), "since": since, "waiting_seconds": None, "commands": commands,
            "incident_fix": fix, "rank": 0 if fix else RANK[type_], "detail": detail}


def _entered(rows: list[dict]) -> dict[str, tuple[dict, str]]:
    """每个变更最近一次流转到的位置（通道、阶段、状态）和时间：从什么时候开始在现在这个状态里等。"""
    out: dict[str, tuple[dict, str]] = {}
    for e in rows:
        if e.get("v") and e.get("type") in ("created", "transition") and e.get("change") and isinstance(e.get("to"), dict):
            out[e["change"]] = (e["to"], e.get("at"))
    return out


def _place(s: dict) -> dict:
    return {"lane": s.get("lane"), "stage": s.get("stage"), "state": s.get("state")}


def _returned(status: dict) -> dict | None:
    """回到需求阶段的原因：plan 阶段最近一次驳回或作废（退回、修改请求被同意、通道升级时引擎作废之前的批准）。新建的变更没有。"""
    found = None
    for a in status.get("approvals") or []:
        if a.get("stage") == "plan" and a.get("decision") in ("rejected", "superseded"):
            found = a
        elif a.get("stage") == "plan" and a.get("decision") == "approved":
            found = None
    if found is None:
        return None
    return {"decision": found["decision"], "by": found.get("by"), "at": found.get("at"), "reason": found.get("comment")}


def _change_items(change: Change, s: dict, entered: tuple[dict, str] | None, at: str) -> list[dict]:
    cid, stage, state = change.id, s["stage"], s["state"]
    if state in ("done", "cancelled"):
        return []
    since_state = entered[1] if entered and entered[0] == _place(s) else s.get("updated_at")
    out: list[dict] = []

    # 角色上报的问题（没回答的）。问题的原文是角色写的；只读的 aipm status 同样列出它
    asked = [q for q in s.get("questions") or [] if q.get("answer") is None]
    gaps = [g for g in permissions.scope_gaps(change.project.config, change.trace) if g["why_not"] is None] if asked else []
    for q in asked:
        # 问的是方案分给了角色、权限却没放开的文件：回答时能一起放开。只列问题里提到的，别的问题不带出这个按钮
        wants = [{k: g[k] for k in ("role", "path", "tasks")} for g in gaps if g["path"] in (q.get("text") or "")]
        out.append(_item("question", f"question:{cid}:{q['id']}", status=s, title=f"{q.get('role')} 在 {q.get('stage')} 阶段上报的问题",
                         text=q.get("text"), since=q.get("at"),
                         commands=[f"aipm answer {q['id']} --change {cid} --text \"<回答>\"（要签名；回答不是批准。要改方案的，"
                                   "回答“这需要改方案”，让角色改提变更请求）",
                                   *([f"aipm answer {q['id']} --change {cid} --text \"允许，按方案继续\" "
                                      + " ".join(f"--allow-write {shlex.quote(p)}" for p in dict.fromkeys(w["path"] for w in wants))
                                      + "（要签名；同时在 aipm.yaml 里允许）"] if wants else [])],
                         detail={"question_id": q["id"], "role": q.get("role"), "stage": q.get("stage"), "signal": None, "allow_write": wants}))
    # 要人裁决的变更请求、升级到人的测试争议
    waiting_crs = [c for c in crs.all_crs(change) if c.get("status") in ("open", "under_review") and c.get("requires_human")]
    for c in waiting_crs:
        if c.get("level") == "dispute":
            arb = c.get("arbitration")
            out.append(_item("test_dispute", f"test_dispute:{cid}:{c['id']}", status=s, title=f"测试争议 {c['id']}（{c.get('disputed_test')}）",
                             text=c.get("claim"), since=c.get("raised_at"),
                             commands=[f"aipm cr show {c['id']} --change {cid}",
                                       f"aipm cr arbitrate {c['id']} --change {cid} --verdict <code_wrong|test_wrong|spec_ambiguous> "
                                       "--cite \"<引用的条款>\" --reasoning \"<理由>\"（要签名）"],
                             detail={"cr_id": c["id"], "disputed_test": c.get("disputed_test"), "raised_by": c.get("raised_by"),
                                     "evidence": c.get("evidence") or [], "blocking_tasks": c.get("blocking_tasks") or [],
                                     "arbitration": ({"verdict": arb.get("verdict"), "cited_clauses": arb.get("cited_clauses") or [],
                                                      "reasoning": arb.get("reasoning")} if arb else None), "signal": None}))
        else:
            out.append(_item("change_request", f"change_request:{cid}:{c['id']}", status=s,
                             title=f"变更请求 {c['id']}（{c.get('level')}，{c.get('raised_by')} 提出）", text=c.get("claim"),
                             since=c.get("raised_at"),
                             commands=[f"aipm cr show {c['id']} --change {cid}",
                                       f"aipm cr resolve {c['id']} --change {cid} --accept --reason \"<理由>\"（要签名；同意后退回上游阶段）",
                                       f"aipm cr resolve {c['id']} --change {cid} --reject --reason \"<理由>\"（要签名）"],
                             detail={"cr_id": c["id"], "level": c.get("level"), "target": c.get("target"), "breaking": c.get("breaking"),
                                     "raised_by": c.get("raised_by"), "evidence": c.get("evidence") or [],
                                     "proposed_change": c.get("proposed_change"), "blocking_tasks": c.get("blocking_tasks") or [],
                                     "signal": None}))

    if state == "awaiting_approval" and rereview.waiting(s):
        # 已经签名、在等重新审查（03-workbench.md 9.4）：状态仍是 awaiting_approval，但不是在等人，不列
        pass
    elif state == "awaiting_approval":
        reasons = list(s.get("approval_reasons") or [])
        if stage == "deploy":
            out.append(_item("release_approval", f"release_approval:{cid}", status=s, title=f"确认发布：{s['title']}",
                             text="；".join(reasons) or None, since=since_state,
                             commands=[f"aipm check --change {cid}", f"aipm approve --change {cid}（要签名；确认的是变更分支现在的提交）",
                                       f"aipm reject --change {cid} --reason \"<理由>\"（要签名）"],
                             detail={"stage": stage, "approval_reasons": reasons}))
        else:
            doc = DOC_OF_STAGE.get(stage)
            open_qs = [q for q in questions.unanswered(change) if q["doc"] == doc] if doc else []
            cmds = [f"aipm check --change {cid}"]
            if open_qs:
                cmds += [f"aipm open-question list --change {cid}",
                         f"aipm open-question resolve <文档:编号> --change {cid} --text \"<答案>\"（要签名；答完才能批准）"]
            cmds += [f"aipm approve --change {cid}（要签名）", f"aipm reject --change {cid} --reason \"<理由>\"（要签名）"]
            out.append(_item("approval", f"approval:{cid}:{stage}", status=s, title=f"审批 {stage} 阶段：{s['title']}",
                             text="；".join(reasons) or None, since=since_state, commands=cmds,
                             detail={"stage": stage, "approval_reasons": reasons,
                                     "open_questions": {"count": len(open_qs), "ids": [q["id"] for q in open_qs]},
                                     # 上一次签名作废了（重新审查没通过、人撤回……）：作废的记录，带原因和审查意见（9.4）；没有时 null
                                     "rereview": rereview.public(s.get("rereview"))}))
    elif state == "awaiting_release":
        conf = release.confirmation(s)
        if conf and conf.get("via") != "policy":  # 按策略确认的由调度器自己执行，不等人
            out.append(_item("awaiting_release", f"awaiting_release:{cid}", status=s, title=f"等执行发布：{s['title']}",
                             text=None, since=conf.get("at") or since_state,
                             commands=[f"aipm deploy run --change {cid}（要签名；生产凭据只在这一步用到）",
                                       f"aipm reject --change {cid} --reason \"<理由>\"（要签名；撤回发布确认）"],
                             detail={"commit": conf.get("commit"), "confirmed_by": conf.get("by"), "confirmed_at": conf.get("at")}))
    elif state == "awaiting_evaluation":
        outcome = s.get("outcome") or {}
        by = outcome.get("evaluate_by")
        out.append(_item("evaluation", f"evaluation:{cid}", status=s, title=f"评估成功标准：{s['title']}", text=None,
                         since=outcome.get("evaluated_at") or since_state,
                         commands=[f"aipm outcome show --change {cid}",
                                   f"aipm outcome set <SC-n> <met|not_met> --change {cid} --note \"<依据>\"（要签名）"],
                         detail={"criteria": maintain.pending_evaluations(change), "all": maintain.human_evaluations(change), "evaluate_by": by,
                                 "overdue": bool(by and parse_time(by) and parse_time(at) and parse_time(at) > parse_time(by))}))
    elif state == "blocked":
        p = handoff.paused_by(s) or {}
        gate, key = p.get("gate"), p.get("key")
        covered = (gate == handoff.ESCALATION and asked) or \
                  (gate == handoff.CHANGE_REQUEST and any(c["id"] in (key, s.get("blocked_reason")) for c in waiting_crs))
        if covered and p.get("signal"):  # 那条暂停的提醒也由它们代表
            for i in out:
                if i["type"] in ("question", "change_request", "test_dispute") and not i["detail"].get("signal"):
                    i["detail"]["signal"] = p["signal"]
        if not covered:  # 上报和变更请求的暂停由上面那两类事项代表，不再列一次
            kind = "rolled_back" if gate == handoff.ROLLBACK else "approved_doc_edited" if gate == "G1" else "paused"
            out.append(_item(kind, f"{kind}:{cid}:{p.get('at') or s.get('updated_at')}", status=s,
                             title=f"{gate or '暂停'}：{s['title']}", text=p.get("quote") or s.get("blocked_reason"),
                             since=p.get("at") or since_state, commands=list(p.get("commands") or handoff.default_commands(cid)),
                             detail={"gate": gate, "quote": p.get("quote"), "key": key, "signal": p.get("signal"),
                                     "from": p.get("from"), "blocked_reason": s.get("blocked_reason")}))
    elif state == "in_progress" and stage == "plan" and (s.get("origin") or {}).get("type") == "human":
        # 由人提出的需求停在需求阶段：引擎不启动 planner（02-engine.md 11.1），没有角色在做它
        returned = _returned(s)
        out.append(_item("plan_discussion", f"plan_discussion:{cid}:{since_state}", status=s, title=f"需求等你和 AI 讨论：{s['title']}",
                         text=(returned or {}).get("reason"), since=since_state,
                         commands=[f"在变更的工作区里写好 changes/{cid}/intent.md 和 trace.yaml 的 success_criteria 并提交",
                                   f"aipm submit --change {cid}", f"aipm approve --change {cid}（要签名）"],
                         detail={"returned": returned}))
    return out


def _signal_items(signals: list[dict], statuses: dict[str, dict], quiet: set[str], held: set[str], claimed: set[str]) -> list[dict]:
    out = []
    for sig in signals:
        if sig.get("status") != "new" or sig["id"] in held or sig["id"] in claimed:
            continue
        status = statuses.get(sig.get("change") or "")
        question = sig.get("question") or {}
        if question.get("role") == "triager" and not question.get("answer"):
            out.append(_item("question", f"question:{sig['id']}", change_id=None, title="triager 上报的问题（项目级）",
                             text=question.get("text"), since=question.get("at") or sig.get("at"),
                             commands=[f"aipm answer {sig['id']} --text \"<回答>\"（要签名）"],
                             detail={"question_id": sig["id"], "role": "triager", "stage": None, "signal": sig["id"]}))
        elif sig.get("type") == "incident":
            cmds = ["aipm health report"]
            if sig.get("change"):
                cmds.append(f"aipm rollback run --change {sig['change']} --reason \"<理由>\"（要签名）")
            cmds.append(f"aipm signal dismiss {sig['id']} --reason \"<为什么是误报>\"（要签名）")
            item = _item("incident", f"incident:{sig['id']}", status=status, change_id=sig.get("change"),
                         title=f"事故 {sig['id']}", text=sig.get("summary"), since=sig.get("at"), commands=cmds,
                         detail={"signal": sig["id"], "severity": sig.get("severity"), "monitor": sig.get("monitor")})
            out.append(item)
        elif sig.get("type") == "reminder" and sig.get("change") not in quiet:
            item = _item("reminder", f"reminder:{sig['id']}", status=status, change_id=sig.get("change"), title=f"提醒 {sig['id']}",
                         text=sig.get("summary"), since=sig.get("at"),
                         commands=[f"aipm signal dismiss {sig['id']} --reason \"<怎么处理的>\""],
                         detail={"signal": sig["id"], "severity": sig.get("severity")})
            out.append(item)
    return out


def _candidate_items(project: Project, at: str) -> list[dict]:
    out = []
    current = parse_time(at)
    for c in maintain.pending(project):
        postmortem = any(src.get("type") == "postmortem" for src in c.get("sources") or [])
        due = parse_time(c.get("due_at"))
        overdue = bool(postmortem and due and current and due < current)
        kind = "postmortem_overdue" if overdue else "candidate"
        doc = reqdoc.summary(project, c)  # 需求文档：起草的状态、P1–P3、待定问题、能不能批准（02-engine.md 第 28 节）
        left = _candidate_questions(project, c) if doc["state"] == "drafted" else []
        commands = [f"aipm candidate show {c['id']}"]
        if doc["ready"]:
            commands.append(f"aipm candidate approve {c['id']}（要签名）")
        if left:
            commands += [f"aipm open-question list --candidate {c['id']}",
                         f"aipm open-question resolve <编号> --candidate {c['id']} --text \"<答案>\"（要签名）"]
        commands += [f"aipm candidate reject {c['id']} --reason \"<理由>\"（要签名）", f"aipm candidate merge <留下的候选> {c['id']}"]
        out.append(_item(kind, f"{kind}:{c['id']}", change_id=None, title=c.get("title") or c["id"], text=c.get("problem"),
                         since=c.get("created_at"), commands=commands,
                         detail={"candidate_id": c["id"], "sources": [{"signal": src.get("signal"), "type": src.get("type"),
                                                                       "summary": src.get("summary")} for src in c.get("sources") or []],
                                 "suggested_lane": c.get("suggested_lane"), "priority": (c.get("priority") or {}).get("score"),
                                 "related_changes": (c.get("related") or {}).get("changes") or [],
                                 "previously_rejected": (c.get("related") or {}).get("previously_rejected") or [],
                                 "due_at": c.get("due_at"), "postmortem": postmortem,
                                 "doc_state": doc["state"], "doc_lane": doc["lane"], "gates": doc["gates"],
                                 "open_questions": {"count": doc["open_questions"], "ids": left},
                                 "ready": doc["ready"], "why_not": doc["why_not"]}))
    return out


def _candidate_questions(project: Project, c: dict) -> list[str]:
    d = reqdoc.candidate_docset(project, c)
    return [q["id"] for q in questions.listing(d) if not q["answered"]] if d is not None else []


def _order(item: dict) -> tuple:
    w = item["waiting_seconds"]
    return (item["rank"], 0 if w is not None else 1, -(w or 0), TYPES.index(item["type"]), item["key"])


def collect(project: Project, at: str | None = None, rows: list[dict] | None = None) -> dict:
    """全部等人处理的事项，排好序；加上调度器的状态。at：以这个时间算等了多久（默认现在）。只读。"""
    at = at or now()
    rows = history.read(project) if rows is None else rows
    entered = _entered(rows)
    statuses: dict[str, dict] = {}
    for cid in project.change_ids():
        try:
            statuses[cid] = project.change(cid).status
        except Exception:  # 读不了的状态文件不让整个汇总失败（aipm status、aipm verify 会报出来）
            continue
    quiet, held = handoff.hidden_while_suspended(statuses)
    items: list[dict] = []
    for cid, s in statuses.items():
        if cid in quiet:  # 人主动暂缓的变更：它名下的一切都不列（03-workbench.md 9.1、9.2）
            continue
        items += _change_items(project.change(cid), s, entered.get(cid), at)
    claimed = {i["detail"].get("signal") for i in items if i["detail"].get("signal")}  # 暂停自己的那条提醒由暂停代表
    items += _signal_items(maintain.signals(project), statuses, quiet, held, claimed)
    items += _candidate_items(project, at)
    talking = {d["target"]: d for d in discuss.all_active(project)}  # 开着的讨论（第 30 节）：本机的标记，过期了不算
    offers: dict[str, dict] = {}
    for i in items:
        i["waiting_seconds"] = waited(i["since"], at)
        i["discussion"] = talking.get(i["change_id"] or i["detail"].get("candidate_id") or "")
        # 变更的事项：现在能不能开讨论、和哪个角色、是不是只读（30.2；暂停着时也能讨论）。别的事项是 null
        cid = i["change_id"] if i["change_id"] in statuses else None
        if cid and cid not in offers:
            offers[cid] = discuss.offer(project, cid)
        i["discuss"] = offers.get(cid) if cid else None
    items.sort(key=_order)
    counts = {t: sum(1 for i in items if i["type"] == t) for t in TYPES if any(i["type"] == t for i in items)}
    return {"at": at, "items": items, "counts": counts, "dispatcher": dispatcher_status(project),
            "discussions": list(talking.values())}


# ---------- 调度器的状态 ----------

def lock_text(pid: int, started_at: str) -> str:
    """调度锁里写的内容（被锁挡住的调度把它原样告诉人）。"""
    return f"进程 {pid}，{started_at} 开始\n"


def parse_lock(text: str) -> tuple[int | None, str | None]:
    m = _LOCK_TEXT.search(text or "")
    return (int(m.group(1)), m.group(2)) if m else (None, None)


def dispatcher_status(project: Project) -> dict:
    """running：调度锁现在是否被占着（试一下共享锁，不等；锁随进程结束释放，所以占着就是有调度在运行）。
    current：在运行的那一次的进程号和开始时间（锁里记的）。last：最近一次结束了的调度（record_dispatch 记的），从没调度过是 null。
    只读：锁文件不存在时不建它。"""
    running, current = False, None
    path = project.root / LOCK
    if path.is_file():
        with path.open("r", encoding="utf-8") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                running = True
                pid, started = parse_lock(f.read())
                current = {"pid": pid, "started_at": started}
            else:
                fcntl.flock(f, fcntl.LOCK_UN)
    return {"running": running, "current": current, "last": last_dispatch(project)}


def last_dispatch(project: Project) -> dict | None:
    path = project.root / LAST_RUN
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def dispatch_summary(rounds: list[dict], refused: bool, unstarted: bool) -> dict:
    """一次调度做了什么，取 aipm dispatch --json 里现成的数：几轮、几件事（各轮决定执行的事之和）、没做成的几件
    （会话失败或超时、引擎的动作没完成；交给人、退回返工、因为隔离或返工上限跳过的不算）。"""
    results = [r for entry in rounds for r in entry.get("results") or []]
    failed = sum(1 for r in results if not r.get("skipped") and not r.get("ok") and not r.get("handed_off") and not r.get("paused"))
    problem = ("会话因为隔离用不上没有启动（isolation.mode: required）" if refused else
               "会话没有启动起来（模型一个 token 都没有用：登录失效、命令不对、额度用完……）" if unstarted else None)
    return {"rounds": len(rounds), "jobs": sum(len(entry.get("jobs") or []) for entry in rounds), "failed_jobs": failed,
            "problem": problem}


def record_dispatch(project: Project, pid: int, started_at: str, ended_at: str, code: int, summary: dict, error: str | None) -> dict:
    """记下这次调度（本机文件，不进状态分支，不算引擎写了状态：空转的调度不产生状态提交）。被锁挡住的调度不调用它。"""
    previous = last_dispatch(project) or {}
    failed = summary.get("failed_jobs") or 0
    problem = error or summary.get("problem") or (f"{failed} 件事没做成（会话失败或超时、引擎的动作没完成），见 aipm dispatch 的输出和会话日志"
                                                  if failed else None)
    if code != 0 and not problem:
        problem = ("做完了，但状态没推到远端（之后的命令会补推）" if code in (4, 5) else f"aipm dispatch 以退出码 {code} 结束，见它的输出")
    ok = code == 0 and not problem  # 退出码是 0、会话都启动了、每件事都做成了（交给人、退回返工不算没做成）
    record = {"pid": pid, "started_at": started_at, "ended_at": ended_at, "exit_code": code, "ok": ok,
              "rounds": summary.get("rounds"), "jobs": summary.get("jobs"), "failed_jobs": summary.get("failed_jobs"),
              "error": problem, "consecutive_failures": 0 if ok else int(previous.get("consecutive_failures") or 0) + 1}
    path = project.root / LAST_RUN
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:  # 先写临时文件再改名；不经过 repo.write_text：那会把这次调度算成“写了状态”，空转时也去碰 git
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return record


# ---------- 给人看的文字 ----------

def duration_text(seconds: int | None) -> str:
    if seconds is None:
        return "等了多久算不出来"
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} 天 {hours} 小时"
    if hours:
        return f"{hours} 小时 {minutes} 分钟"
    if minutes:
        return f"{minutes} 分钟"
    return f"{secs} 秒"


def dispatcher_lines(d: dict) -> list[str]:
    cur, last = d.get("current"), d.get("last")
    lines = [f"调度器：正在运行（进程 {cur.get('pid') or '不详'}，{cur.get('started_at') or '开始时间不详'} 开始）" if d.get("running")
             else "调度器：现在没有调度在运行"]
    if last is None:
        lines.append("  最近一次调度：没有记录（从没调度过，或者是这个功能加上之前调度的）")
    else:
        result = ("成功" if last.get("ok") else f"没有成功（退出码 {last.get('exit_code')}）：{last.get('error') or '见调度的输出'}")
        lines.append(f"  最近一次调度：{last.get('started_at')} 开始，{last.get('ended_at')} 结束，{result}；"
                     f"{last.get('rounds') or 0} 轮、{last.get('jobs') or 0} 件事、没做成 {last.get('failed_jobs') or 0} 件")
        if (last.get("consecutive_failures") or 0) > 1:
            lines.append(f"  已经连续 {last['consecutive_failures']} 次调度没有成功")
    return lines


def text(data: dict) -> str:
    items = data["items"]
    lines = [f"待人处理：{len(items)} 项（{data['at']}）" if items else f"待人处理：没有（{data['at']}）"]
    seen: list[str] = []
    for i in items:
        if i["type"] not in seen:
            seen.append(i["type"])
    for t in seen:
        group = [i for i in items if i["type"] == t]
        lines.append(f"\n{TITLES[t]}（{len(group)}）")
        for i in group:
            fix = "【事故修复】" if i["incident_fix"] else ""
            talking = "  讨论中" if i.get("discussion") else ""
            lines.append(f"  {i['change_id'] or '项目'}  {fix}{i['title']}  已等 {duration_text(i['waiting_seconds'])}{talking}")
            said = " ".join(str(i["text"]).split())[:160] if i.get("text") else ""
            lines.append("    " + (f"{said}。" if said else "") + (f"可以运行：{i['commands'][0]}" if i["commands"] else ""))
    lines += ["", *dispatcher_lines(data["dispatcher"])]
    return "\n".join(lines)
