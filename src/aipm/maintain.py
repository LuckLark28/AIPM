"""maintain 阶段：信号、intent 候选池、线上监控。

- 信号（signals/）：监控、用户反馈、工单、事故、复盘产生的原始输入。
- 候选（candidates/）：由信号整理出的需求，调度器为每个候选启动 planner 起草需求文档（存在候选的旁边，reqdoc.py）；
  人批准候选就是批准它的需求文档，一次签名建出变更并越过需求阶段。
- 监控：确定性地按 trace.yaml 里的监控项取数，对比目标和事故阈值。

这两类文件在状态分支上（.aipm/state/），只由引擎写。整理信号的 triager agent 通过 aipm candidate 命令操作。
"""
from __future__ import annotations

import fcntl
import re
import subprocess
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import proc
from .repo import AipmError, Change, Project, command_env, dump_yaml, load_yaml, now, schema_errors, yaml_text

SIGNAL_TYPES = ("metrics", "feedback", "ticket", "incident", "postmortem", "reminder")
USERS = {"few": 1, "some": 2, "most": 3, "unknown": 1}
SEVERITY = {"low": 1, "medium": 2, "high": 3}
CONFIDENCE = {"low": 0.5, "medium": 0.75, "high": 1.0}
_COMPARE = re.compile(r"^(>=|<=|>|<|==) ?(-?\d+(?:\.\d+)?)$")
OPS = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b,
       "<": lambda a, b: a < b, "==": lambda a, b: a == b}


@contextmanager
def project_lock(project: Project):
    lock_dir = project.root / ".aipm" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / "project.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def parse_time(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def used_ids(project: Project, prefix: str) -> list[str]:
    """已经用掉的信号（SIG）或候选（CAND）编号：状态里有的，加上判定事故时预先占住、信号还没写的（health/starting/）。"""
    directory = project.state_root / ("signals" if prefix == "SIG" else "candidates")
    found = [p.stem for p in directory.glob(f"{prefix}-*.yaml")] if directory.is_dir() else []
    if prefix == "SIG":
        starting = project.state_root / "health" / "starting"
        found += [p.stem for p in starting.glob("SIG-*.json")] if starting.is_dir() else []
    return found


def new_id(project: Project, prefix: str) -> str:
    """下一个信号或候选的编号。调用方拿着 project_lock。配置了远端时编号在远端占住（ids.py，审查报告 A6）。"""
    from . import ids  # 避免循环导入
    return ids.allocate(project, prefix, used_ids(project, prefix))


def _save(project: Project, kind: str, item: dict) -> None:
    """信号和候选唯一的写入途径。流转记录在这里产生：新建时记下内容，之后记变化（例如信号归入候选、候选被批准成了哪个变更）。"""
    from . import history  # 避免循环导入

    schema, directory = ("signal", "signals") if kind == "signal" else ("candidate", "candidates")
    errs = schema_errors(item, schema)
    if errs:
        raise AipmError(f"引擎内部错误：将要写入的 {item['id']} 不合法：\n  " + "\n  ".join(errs))
    path = project.state_root / directory / f"{item['id']}.yaml"
    before = load_yaml(path) if path.is_file() else None
    if kind == "signal":
        refs = history._refs(changes=item.get("change"), candidates=item.get("candidate"))
    else:  # 只引用被批准成的变更：related.changes 是“相关的”，不是这个候选的去向
        refs = history._refs(signals=[s["signal"] for s in item.get("sources") or []],
                             changes=(item.get("decision") or {}).get("change_id"))
    history.save(project, path, yaml_text(item), history.object_events(kind, item["id"], before, item, refs=refs))


def _load_all(project: Project, directory: str, prefix: str) -> list[dict]:
    d = project.state_root / directory
    return [load_yaml(p) for p in sorted(d.glob(f"{prefix}-*.yaml"))] if d.is_dir() else []


# ---------- 信号 ----------

def signals(project: Project) -> list[dict]:
    return _load_all(project, "signals", "SIG")


def signal(project: Project, signal_id: str) -> dict:
    path = project.state_root / "signals" / f"{signal_id}.yaml"
    if not path.is_file():
        raise AipmError(f"没有信号 {signal_id}。")
    return load_yaml(path)


def ingest(project: Project, *, type: str, summary: str, source: str, change: str | None = None,
           monitor: str | None = None, severity: str = "medium", at: str | None = None, id: str | None = None) -> dict:
    """记一条信号。id：判定事故时预先占住的编号（incident.begin），其余时候由这里分配。"""
    with project_lock(project):
        if id and (project.state_root / "signals" / f"{id}.yaml").is_file():
            raise AipmError(f"引擎内部错误：信号 {id} 已经存在")
        item = {"id": id or new_id(project, "SIG"), "type": type, "at": at or now(), "summary": summary,
                "source": source, "change": change, "monitor": monitor, "severity": severity,
                "status": "new", "candidate": None}
        _save(project, "signal", item)
    return item


def _set_signal(project: Project, signal_id: str, **fields) -> None:
    item = signal(project, signal_id)
    item.update(fields)
    _save(project, "signal", item)


def mark_handled(project: Project, refs: list[str], change_id: str) -> None:
    """一个变更直接由信号发起（例如事故触发的 hotfix）时，这些信号视为已处理。"""
    for ref in refs:
        if (project.state_root / "signals" / f"{ref}.yaml").is_file():
            _set_signal(project, ref, status="triaged", change=change_id)


# ---------- 候选 ----------

def candidates(project: Project) -> list[dict]:
    return _load_all(project, "candidates", "CAND")


def candidate(project: Project, cand_id: str) -> dict:
    path = project.state_root / "candidates" / f"{cand_id}.yaml"
    if not path.is_file():
        raise AipmError(f"没有候选 {cand_id}。")
    return load_yaml(path)


def score(users: str, severity: str, confidence: str) -> int:
    """优先级：影响面 × 严重程度 × 证据充分程度，范围 5–90。公式固定，不由 agent 打分。"""
    return round(USERS[users] * SEVERITY[severity] * CONFIDENCE[confidence] * 10)


def pending(project: Project) -> list[dict]:
    items = [c for c in candidates(project) if c["status"] == "pending"]
    return sorted(items, key=lambda c: (-c["priority"]["score"], c["id"]))


def new_candidate(project: Project, *, title: str, signal_ids: list[str], problem: str, proposal: str, lane: str,
                  users: str, severity: str, confidence: str, related_changes: list[str],
                  previously_rejected: list[str], created_by: str, due_at: str | None = None) -> dict:
    if not signal_ids:
        raise AipmError("候选必须来自至少一条信号（--signal）。")
    with project_lock(project):
        sources = []
        for sid in signal_ids:
            s = signal(project, sid)
            if s["status"] == "triaged" and s["candidate"]:
                raise AipmError(f"{sid} 已经归入 {s['candidate']}。相同的问题请合并进去（aipm candidate merge），不要重复建候选。")
            if s["status"] == "dismissed":
                raise AipmError(f"{sid} 已被忽略。")
            sources.append({"signal": sid, "type": s["type"], "summary": s["summary"]})
        for cid in previously_rejected:
            if candidate(project, cid)["status"] != "rejected":
                raise AipmError(f"{cid} 没有被否决过。")
        item = {
            "id": new_id(project, "CAND"), "created_at": now(), "created_by": created_by,
            "title": title, "sources": sources,
            "related": {"changes": related_changes, "candidates": [], "previously_rejected": previously_rejected},
            "problem": problem, "proposal": proposal, "suggested_lane": lane,
            "priority": {"score": score(users, severity, confidence), "users_affected": users,
                         "severity": severity, "confidence": confidence},
            "due_at": due_at, "status": "pending", "decision": None,
        }
        # 需求文档（03-workbench.md 9.10）：调度器接着为它启动 planner 起草，存在候选的旁边（reqdoc.py）
        item["doc"] = {"state": "not_started", "lane": None, "lane_reason": None, "by": None, "at": None,
                       "intent_sha256": None, "trace_sha256": None, "since": item["created_at"], "reason": None}
        _save(project, "candidate", item)
        for sid in signal_ids:
            _set_signal(project, sid, status="triaged", candidate=item["id"])
    return item


def merge(project: Project, keep_id: str, absorb_id: str) -> dict:
    with project_lock(project):
        keep, absorb = candidate(project, keep_id), candidate(project, absorb_id)
        if keep_id == absorb_id or keep["status"] != "pending" or absorb["status"] != "pending":
            raise AipmError("只能合并两个不同的、待处理的候选。")
        have = {s["signal"] for s in keep["sources"]}
        keep["sources"] += [s for s in absorb["sources"] if s["signal"] not in have]
        keep["related"]["candidates"].append(absorb_id)
        # 合并后按两者里更高的评估来排序
        for key, table in (("users_affected", USERS), ("severity", SEVERITY), ("confidence", CONFIDENCE)):
            if table[absorb["priority"][key]] > table[keep["priority"][key]]:
                keep["priority"][key] = absorb["priority"][key]
        p = keep["priority"]
        p["score"] = score(p["users_affected"], p["severity"], p["confidence"])
        if absorb.get("due_at") and (not keep.get("due_at") or absorb["due_at"] < keep["due_at"]):
            keep["due_at"] = absorb["due_at"]
        absorb.update(status="merged", decision={"by": "engine", "at": now(), "reason": f"合并进 {keep_id}", "change_id": None})
        # 需求文档：留下的那个按合并后的来源重写（回到起草中，已有的文档是起点），被合并的那个的文档丢掉
        from . import reqdoc  # 避免循环导入
        keep["doc"] = {**reqdoc.doc_meta(keep), "state": "drafting", "since": now(), "reason": f"合并了 {absorb_id}，按合并后的来源重写"}
        absorb["doc"] = {**reqdoc.doc_meta(absorb), "state": "discarded", "since": now(), "reason": f"合并进 {keep_id}，文档丢掉",
                         "intent_sha256": None, "trace_sha256": None}
        reqdoc.discard_stored(project, absorb_id)
        _save(project, "candidate", keep)
        _save(project, "candidate", absorb)
        for s in absorb["sources"]:
            _set_signal(project, s["signal"], candidate=keep_id)
    return keep


def decide(project: Project, cand_id: str, *, approved: bool, by: str, reason: str, change_id: str | None = None) -> dict:
    with project_lock(project):
        item = candidate(project, cand_id)
        if item["status"] != "pending":
            raise AipmError(f"{cand_id} 的状态是 {item['status']}，不能再处理。")
        item["status"] = "approved" if approved else "rejected"
        item["decision"] = {"by": by, "at": now(), "reason": reason, "change_id": change_id}
        from . import reqdoc  # 避免循环导入
        meta = reqdoc.doc_meta(item)
        if not approved and meta["state"] != "drafted":  # 否决：不再起草。起草好了的文档留着，是当时的记录
            item["doc"] = {**meta, "state": "stopped", "since": now(), "reason": "候选被否决，不再起草"}
        _save(project, "candidate", item)
    return item


def overdue_postmortems(project: Project, at: str | None = None) -> list[dict]:
    """超过时限还没被人处理的 hotfix 复盘。存在时不能再开新的 hotfix。"""
    current = parse_time(at or now())
    return [c for c in candidates(project)
            if c["status"] == "pending" and c.get("due_at") and parse_time(c["due_at"]) < current
            and any(s["type"] == "postmortem" for s in c["sources"])]


def open_postmortem(project: Project, change: Change, by: str) -> dict:
    """hotfix 发布后自动起草复盘：记录一条信号，建一个带时限的候选。"""
    status = change.status
    hours = (project.config.get("thresholds") or {}).get("hotfix_postmortem_hours", 48)
    due = (parse_time(now()) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sig = ingest(project, type="postmortem", summary=f"hotfix {change.id} 已发布：{status['title']}",
                 source="engine", change=change.id, severity="high")
    item = new_candidate(
        project, title=f"复盘：{status['title']}", signal_ids=[sig["id"]],
        problem=f"{change.id} 是一次临时修复。需要查明根因，判断这个修复是否足够。来源：{', '.join(status['origin']['refs']) or '未记录'}",
        proposal="补充根因分析；说明临时修复做了什么；判断是否需要正式修复，以及能否加一个回归任务防止再次发生",
        lane="minor", users="unknown", severity="high", confidence="high",
        related_changes=[change.id], previously_rejected=[], created_by=by, due_at=due)
    # 引擎起草的初稿放在和别的候选一样的位置（reqdoc.py），planner 补全，人批准的是补全之后的需求文档
    from . import reqdoc  # 避免循环导入
    reqdoc.seed_postmortem(project, item["id"], change.id, item["title"], item["problem"], item["proposal"])
    return candidate(project, item["id"])


# ---------- 监控 ----------

def compare(value: float, expr: str) -> bool:
    m = _COMPARE.match(expr.strip())
    if not m:
        raise AipmError(f"无法解析的比较式：{expr}")
    return OPS[m.group(1)](value, float(m.group(2)))


def query(project: Project, monitor: dict, change: Change | None = None) -> tuple[float | None, str]:
    """按监控项取一个数。取不到时返回 (None, 原因)。指标来源是项目级的，在主检出里运行。"""
    sources = (project.config.get("monitoring") or {}).get("sources") or {}
    source = sources.get(monitor["source"])
    if not source or not source.get("command"):
        return None, f"aipm.yaml 的 monitoring.sources 里没有配置 {monitor['source']} 的 command"
    command = source["command"].replace("{query}", monitor["query"])
    try:
        r = proc.run(command, cwd=project.root, env=command_env(project, change), timeout=source.get("timeout_seconds", 60))
    except subprocess.TimeoutExpired:
        return None, f"取数超时：{command}"
    if r.returncode != 0:
        return None, f"取数失败（退出码 {r.returncode}）：{command}"
    try:
        return float(r.stdout.strip().splitlines()[-1]), ""
    except (ValueError, IndexError):
        return None, f"取数命令的输出不是一个数：{command}"


def released_at(status: dict) -> str | None:
    """观察期从什么时候算：发布命令成功的时间（发布确认不等于已发布）。没有发布记录的旧数据退回到确认的时间。"""
    from .release import last_deploy  # 避免循环导入

    found = last_deploy(status)
    if found:
        return found["at"]
    at = None
    for a in status["approvals"]:
        if a["artifact"] == "release" and a["decision"] == "approved":
            at = a["at"]
    return at


def _open_incident(project: Project, change_id: str, monitor_id: str) -> dict | None:
    for s in signals(project):
        if s["type"] == "incident" and s["status"] == "new" and s["change"] == change_id and s["monitor"] == monitor_id:
            return s
    return None


def window_days(project: Project, trace: dict) -> int:
    """观察期多长：可度量的成功标准里最长的观察窗口，没有的用 monitoring.default_window_days。
    一条可度量的标准、一个监控项都没有时是 0：没有数可看，等下去不会多知道什么，发布之后直接请人评估。"""
    measured = [c["metric"]["window_days"] for c in trace.get("success_criteria") or [] if c.get("measurable")]
    if not measured and not trace.get("monitors"):
        return 0
    return max(measured or [(project.config.get("monitoring") or {}).get("default_window_days", 30)])


def _window_end(project: Project, change: Change) -> datetime:
    status = change.status
    return parse_time(released_at(status) or status["updated_at"]) + timedelta(days=window_days(project, change.trace or {}))


def due(project: Project, at: str) -> list[str]:
    """调度器现在该检查哪些上线了的变更（02-engine.md 25.3）。有监控项的隔 monitoring.report_interval_minutes 查一次，
    按上一次监控报告的时间算，所以另有定时任务在跑 aipm monitor run 的项目不会查两遍；没有监控项的只在观察期结束时查。"""
    minutes = (project.config.get("monitoring") or {}).get("report_interval_minutes") or 60
    out = []
    for cid in project.change_ids():
        change = project.change(cid)
        status = change.status
        if status["stage"] == "maintain" and status["state"] == "awaiting_evaluation":
            outcome = status.get("outcome") or {}
            if not outcome.get("reminder_signal") and outcome.get("evaluate_by") and parse_time(at) > parse_time(outcome["evaluate_by"]):
                out.append(cid)
            continue
        if not (status["stage"] == "maintain" and status["state"] == "in_progress") and not tracked_after_release(project, change, at):
            continue
        if not (change.trace or {}).get("monitors"):
            if parse_time(at) >= _window_end(project, change):
                out.append(cid)
            continue
        path = project.state_root / "signals" / "reports" / f"{cid}.yaml"
        last = (load_yaml(path) or {}).get("at") if path.is_file() else None
        if last is None or parse_time(at) >= parse_time(last) + timedelta(minutes=minutes):
            out.append(cid)
    return out


def monitor_change(project: Project, change: Change, at: str, keep_done: bool = False) -> dict:
    """检查一个处于 maintain 阶段的变更。观察期结束时给出每条成功标准的结论并关闭变更。

    keep_done：没有 maintain 阶段的通道（minor、hotfix）发布之后的跟踪（审查报告 D2，第 25.3 节）。监控项照样取数、
    突破事故阈值照样判定事故；观察期结束时记下结论、没达成的照样生成信号，但变更仍是“已完成”，不等人工评估。"""
    status, trace = change.status, change.trace or {}
    start = released_at(status) or status["updated_at"]
    criteria = {s["id"]: s for s in trace.get("success_criteria") or []}
    report = {"change_id": change.id, "at": at, "released_at": start, "monitors": [], "incidents": [], "errors": [],
              "closed": False, "outcome": None, "signals": [], "after_done": keep_done}

    by_criterion: dict[str, list[bool]] = {}
    for m in trace.get("monitors") or []:
        value, error = query(project, m, change)
        row = {"id": m["id"], "measures": m["measures"], "value": value, "target": m["target"], "met": None, "breach": False}
        if value is None:
            row["error"] = error
            report["errors"].append(f"{m['id']}：{error}")
        else:
            row["met"] = compare(value, m["target"])
            by_criterion.setdefault(m["measures"], []).append(row["met"])
            if m.get("slo_breach") and compare(value, m["slo_breach"]):
                row["breach"] = True
                existing = _open_incident(project, change.id, m["id"])
                if existing is None:
                    # 判定事故和健康探测走同一条路（incident.begin）：先写开始记录，信号、后续记录、告警中断了也接得上
                    from . import incident  # 避免循环导入
                    from .release import last_deploy
                    deployed = last_deploy(status) or {}
                    summary = f"{change.id} 的 {m['id']} 突破事故阈值：当前 {value:g}，阈值 {m['slo_breach']}"
                    record = incident.begin(project, source="monitor", kind="change", change=change.id, commit=deployed.get("commit"),
                                            released_at=deployed.get("at"), detected_at=at, first_failure_at=at, detail=summary,
                                            summary=summary, monitor=m["id"])
                    existing = signal(project, record["signal"])
                    report["signals"].append(existing["id"])
                report["incidents"].append(existing["id"])
        report["monitors"].append(row)

    report["window_ends_at"] = (parse_time(start) + timedelta(days=window_days(project, trace))).strftime("%Y-%m-%dT%H:%M:%SZ")
    # 取不到数时不下结论，等下一次运行
    if parse_time(at) >= parse_time(report["window_ends_at"]) and not report["errors"]:
        outcome = {}
        for sc_id, sc in criteria.items():
            results = by_criterion.get(sc_id)
            outcome[sc_id] = "not_evaluated" if not sc.get("measurable") or not results else ("met" if all(results) else "not_met")
        unmet = [i for i, v in outcome.items() if v == "not_met"]
        if unmet:
            detail = "；".join(f"{r['id']} 当前 {r['value']:g}，目标 {r['target']}" for r in report["monitors"]
                              if r["measures"] in unmet and r["met"] is False)
            sig = ingest(project, type="metrics", source="monitor", change=change.id, severity="medium", at=at,
                         summary=f"{change.id} 观察期结束，未达成功标准 {'、'.join(unmet)}：{detail}")
            report["signals"].append(sig["id"])
        # 机器给不出结论的标准（不可度量的）留给人评估，全部有结论后才关闭
        waiting = [i for i, v in outcome.items() if v == "not_evaluated"]
        days = (project.config.get("thresholds") or {}).get("evaluation_days", 14)
        if keep_done:  # 变更早就完成了：只记下结论，不改状态，不可度量的不等人评估（这些通道发布时就不要求评估人）
            waiting = []
        with change.locked_status() as locked:
            locked["outcome"] = {"evaluated_at": at, "criteria": outcome, "evaluations": {}, "reminder_signal": None}
            if keep_done:
                pass
            elif waiting:
                locked["outcome"]["evaluate_by"] = (parse_time(at) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
                locked["state"] = "awaiting_evaluation"
            else:
                locked["state"] = "done"
        report.update(closed=not waiting, outcome=outcome, awaiting=pending_evaluations(change))
    dump_yaml(report, project.state_root / "signals" / "reports" / f"{change.id}.yaml")
    return report


def human_evaluations(change: Change) -> list[dict]:
    """由人评估的成功标准，按需求里的顺序，带上当初写下的判断方式。verdict 是人的结论（met、not_met），还没评估的是 None。"""
    outcome = change.status.get("outcome") or {}
    verdicts, done = outcome.get("criteria") or {}, outcome.get("evaluations") or {}
    out = []
    for sc in (change.trace or {}).get("success_criteria") or []:
        waiting = verdicts.get(sc["id"]) == "not_evaluated"
        if waiting or sc["id"] in done:
            ev = sc.get("evaluation") or {}
            out.append({"id": sc["id"], "statement": sc["statement"], "how": sc.get("reason") or "",
                        "by": ev.get("by") or "未指定", "when": ev.get("when") or "未指定",
                        "verdict": None if waiting else verdicts.get(sc["id"]), "note": (done.get(sc["id"]) or {}).get("note")})
    return out


def pending_evaluations(change: Change) -> list[dict]:
    """还在等人评估的成功标准。"""
    return [{k: c[k] for k in ("id", "statement", "how", "by", "when")} for c in human_evaluations(change) if c["verdict"] is None]


def set_outcome(project: Project, change: Change, sc_id: str, verdict: str, note: str, by: str) -> tuple[dict, str | None]:
    """记录人对一条成功标准的结论。全部有结论后关闭变更。返回 (status, 新信号的 ID)。"""
    signal_id = None
    with change.locked_status() as status:
        if status["stage"] != "maintain" or status["state"] != "awaiting_evaluation":
            raise AipmError(f"{change.id} 当前是 {status['stage']} / {status['state']}，不在等待评估的状态。")
        criteria = status["outcome"]["criteria"]
        if sc_id not in criteria:
            raise AipmError(f"{change.id} 没有成功标准 {sc_id}。")
        if criteria[sc_id] != "not_evaluated":
            raise AipmError(f"{sc_id} 已有结论（{criteria[sc_id]}）。可度量的标准由监控判定，不能人工修改。")
        criteria[sc_id] = verdict
        status["outcome"].setdefault("evaluations", {})[sc_id] = {"by": by, "at": now(), "note": note}
        if verdict == "not_met":
            sig = ingest(project, type="metrics", source="human-evaluation", change=change.id, severity="medium",
                         summary=f"{change.id} 的成功标准 {sc_id} 经人工评估未达成：{note}")
            signal_id = sig["id"]
        if "not_evaluated" not in criteria.values():
            status["state"] = "done"
        result = dict(status)
    reminder = (result["outcome"] or {}).get("reminder_signal")
    if result["state"] == "done" and reminder:  # 催评估的提醒：评估完了就关掉，不要人再点一次“忽略”
        with project_lock(project):
            s = signal(project, reminder)
            if s["status"] == "new":
                s.update(status="dismissed", dismissed={"by": "engine", "at": now(), "reason": f"{change.id} 的成功标准都评估完了"})
                _save(project, "signal", s)
    return result, signal_id


def remind_overdue(project: Project, change: Change, at: str) -> str | None:
    """人工评估超过时限时发一条提醒信号。只发一次。"""
    outcome = change.status.get("outcome") or {}
    if outcome.get("reminder_signal") or not outcome.get("evaluate_by") or parse_time(at) <= parse_time(outcome["evaluate_by"]):
        return None
    waiting = pending_evaluations(change)
    who = "、".join(sorted({w["by"] for w in waiting}))
    sig = ingest(project, type="reminder", source="engine", change=change.id, severity="medium", at=at,
                 summary=f"{change.id} 的成功标准 {'、'.join(w['id'] for w in waiting)} 等待人工评估，已超过时限 {outcome['evaluate_by']}。评估人：{who}")
    with change.locked_status() as status:
        status["outcome"]["reminder_signal"] = sig["id"]
    return sig["id"]


def run_monitor(project: Project, at: str | None, only: str | None = None) -> list[dict]:
    at = at or now()
    reports = []
    for change_id in project.change_ids():
        change = project.change(change_id)
        status = change.status
        if only not in (None, change_id):
            continue
        if status["stage"] != "maintain":
            if tracked_after_release(project, change, at):
                reports.append(monitor_change(project, change, at, keep_done=True))
            continue
        if status["state"] == "in_progress":
            reports.append(monitor_change(project, change, at))
        elif status["state"] == "awaiting_evaluation":
            reminder = remind_overdue(project, change, at)
            reports.append({"change_id": change.id, "at": at, "monitors": [], "incidents": [], "errors": [], "closed": False,
                            "outcome": status["outcome"]["criteria"], "signals": [reminder] if reminder else [],
                            "window_ends_at": status["outcome"]["evaluated_at"], "awaiting": pending_evaluations(change),
                            "evaluate_by": status["outcome"].get("evaluate_by")})
    return reports  # 新的事故在判定时（incident.begin）已经运行过 on_incident


def tracked_after_release(project: Project, change: Change, at: str) -> bool:
    """没有 maintain 阶段的通道（minor、hotfix）发布之后，追溯链里登记的监控项同样在观察期内检查（审查报告 D2）。

    条件：变更已完成（发布命令成功过，被回滚了的会回到 deploy，不在这里）、通道没有 maintain 阶段、登记了监控项、
    还没有观察期的结论；并且还在观察期内，或者之前已经检查过（观察期刚结束、还没下结论）。升级之前就完成、
    观察期早就过了、从来没被检查过的旧变更不补查，不会在升级后突然生成一批“没达成”的信号。"""
    from .release import last_deploy  # 避免循环导入

    status = change.status
    if status["state"] != "done" or (status.get("outcome") or {}).get("evaluated_at"):
        return False
    if last_deploy(status) is None or not status.get("lane"):  # 很早的变更没有发布记录、没有通道
        return False
    try:
        if "maintain" in change.lane["stages"]:
            return False
    except AipmError:
        return False
    if not (change.trace or {}).get("monitors"):
        return False
    in_window = parse_time(at) < _window_end(project, change)
    return in_window or (project.state_root / "signals" / "reports" / f"{change.id}.yaml").is_file()


def notify_incident(project: Project, signal_ids: list[str]) -> None:
    """出现新的事故信号时运行 monitoring.on_incident（告警等）。确定性脚本，不经过 AI。"""
    command = (project.config.get("monitoring") or {}).get("on_incident")
    if command and signal_ids:
        try:  # 告警命令可能有意留下后台进程（例如通知服务），正常结束时不清理，只在超时时结束
            proc.run(command, cwd=project.root, timeout=600, reap=False,
                     env=command_env(project, AIPM_INCIDENT_SIGNALS=" ".join(signal_ids)))
        except subprocess.TimeoutExpired:
            pass
