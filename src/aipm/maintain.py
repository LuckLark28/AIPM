"""maintain 阶段：信号、intent 候选池、线上监控。

- 信号（signals/）：监控、用户反馈、工单、事故、复盘产生的原始输入。
- 候选（candidates/）：由信号整理出的 intent 草稿，等人批量审批；批准后成为一个新变更。
- 监控：确定性地按 trace.yaml 里的监控项取数，对比目标和事故阈值。

这两类文件只由引擎写。整理信号的 triager agent 通过 aipm candidate 命令操作。
"""
from __future__ import annotations

import fcntl
import re
import subprocess
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .repo import AipmError, Change, Project, dump_yaml, load_yaml, now, schema_errors

SIGNAL_TYPES = ("metrics", "feedback", "ticket", "incident", "postmortem")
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


def _next_id(directory: Path, prefix: str) -> str:
    nums = [int(p.stem.split("-")[1]) for p in directory.glob(f"{prefix}-*.yaml")] if directory.is_dir() else []
    return f"{prefix}-{(max(nums) + 1 if nums else 1):04d}"


def _save(project: Project, kind: str, item: dict) -> None:
    schema, directory = ("signal", "signals") if kind == "signal" else ("candidate", "candidates")
    errs = schema_errors(item, schema)
    if errs:
        raise AipmError(f"引擎内部错误：将要写入的 {item['id']} 不合法：\n  " + "\n  ".join(errs))
    (project.root / directory).mkdir(exist_ok=True)
    dump_yaml(item, project.root / directory / f"{item['id']}.yaml")


def _load_all(project: Project, directory: str, prefix: str) -> list[dict]:
    d = project.root / directory
    return [load_yaml(p) for p in sorted(d.glob(f"{prefix}-*.yaml"))] if d.is_dir() else []


# ---------- 信号 ----------

def signals(project: Project) -> list[dict]:
    return _load_all(project, "signals", "SIG")


def signal(project: Project, signal_id: str) -> dict:
    path = project.root / "signals" / f"{signal_id}.yaml"
    if not path.is_file():
        raise AipmError(f"没有信号 {signal_id}。")
    return load_yaml(path)


def ingest(project: Project, *, type: str, summary: str, source: str, change: str | None = None,
           monitor: str | None = None, severity: str = "medium", at: str | None = None) -> dict:
    with project_lock(project):
        item = {"id": _next_id(project.root / "signals", "SIG"), "type": type, "at": at or now(), "summary": summary,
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
        if (project.root / "signals" / f"{ref}.yaml").is_file():
            _set_signal(project, ref, status="triaged", change=change_id)


# ---------- 候选 ----------

def candidates(project: Project) -> list[dict]:
    return _load_all(project, "candidates", "CAND")


def candidate(project: Project, cand_id: str) -> dict:
    path = project.root / "candidates" / f"{cand_id}.yaml"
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
            "id": _next_id(project.root / "candidates", "CAND"), "created_at": now(), "created_by": created_by,
            "title": title, "sources": sources,
            "related": {"changes": related_changes, "candidates": [], "previously_rejected": previously_rejected},
            "problem": problem, "proposal": proposal, "suggested_lane": lane,
            "priority": {"score": score(users, severity, confidence), "users_affected": users,
                         "severity": severity, "confidence": confidence},
            "due_at": due_at, "status": "pending", "decision": None,
        }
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
    return new_candidate(
        project, title=f"复盘：{status['title']}", signal_ids=[sig["id"]],
        problem=f"{change.id} 是一次临时修复。需要查明根因，判断这个修复是否足够。来源：{', '.join(status['origin']['refs']) or '未记录'}",
        proposal="补充根因分析；说明临时修复做了什么；判断是否需要正式修复，以及能否加一个回归任务防止再次发生",
        lane="minor", users="unknown", severity="high", confidence="high",
        related_changes=[change.id], previously_rejected=[], created_by=by, due_at=due)


# ---------- 监控 ----------

def compare(value: float, expr: str) -> bool:
    m = _COMPARE.match(expr.strip())
    if not m:
        raise AipmError(f"无法解析的比较式：{expr}")
    return OPS[m.group(1)](value, float(m.group(2)))


def query(project: Project, monitor: dict) -> tuple[float | None, str]:
    """按监控项取一个数。取不到时返回 (None, 原因)。"""
    sources = (project.config.get("monitoring") or {}).get("sources") or {}
    source = sources.get(monitor["source"])
    if not source or not source.get("command"):
        return None, f"aipm.yaml 的 monitoring.sources 里没有配置 {monitor['source']} 的 command"
    command = source["command"].replace("{query}", monitor["query"])
    try:
        r = subprocess.run(command, shell=True, cwd=project.root, capture_output=True, text=True,
                           timeout=source.get("timeout_seconds", 60))
    except subprocess.TimeoutExpired:
        return None, f"取数超时：{command}"
    if r.returncode != 0:
        return None, f"取数失败（退出码 {r.returncode}）：{command}"
    try:
        return float(r.stdout.strip().splitlines()[-1]), ""
    except (ValueError, IndexError):
        return None, f"取数命令的输出不是一个数：{command}"


def released_at(status: dict) -> str | None:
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


def monitor_change(project: Project, change: Change, at: str) -> dict:
    """检查一个处于 maintain 阶段的变更。观察期结束时给出每条成功标准的结论并关闭变更。"""
    status, trace = change.status, change.trace or {}
    start = released_at(status) or status["updated_at"]
    criteria = {s["id"]: s for s in trace.get("success_criteria") or []}
    default_days = (project.config.get("monitoring") or {}).get("default_window_days", 30)
    report = {"change_id": change.id, "at": at, "released_at": start, "monitors": [], "incidents": [], "errors": [],
              "closed": False, "outcome": None, "signals": []}

    by_criterion: dict[str, list[bool]] = {}
    for m in trace.get("monitors") or []:
        value, error = query(project, m)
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
                    existing = ingest(project, type="incident", source="monitor", change=change.id, monitor=m["id"], severity="high", at=at,
                                      summary=f"{change.id} 的 {m['id']} 突破事故阈值：当前 {value:g}，阈值 {m['slo_breach']}")
                    report["signals"].append(existing["id"])
                report["incidents"].append(existing["id"])
        report["monitors"].append(row)

    days = max([c["metric"]["window_days"] for c in criteria.values() if c.get("measurable")] or [default_days])
    report["window_ends_at"] = (parse_time(start) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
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
        with change.locked_status() as locked:
            locked["outcome"] = {"evaluated_at": at, "criteria": outcome}
            locked["state"] = "done"
        report.update(closed=True, outcome=outcome)
    reports = project.root / "signals" / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    dump_yaml(report, reports / f"{change.id}.yaml")
    return report


def run_monitor(project: Project, at: str | None, only: str | None = None) -> list[dict]:
    at = at or now()
    reports = []
    for change_id in project.change_ids():
        change = project.change(change_id)
        status = change.status
        if status["stage"] == "maintain" and status["state"] == "in_progress" and only in (None, change_id):
            reports.append(monitor_change(project, change, at))
    command = (project.config.get("monitoring") or {}).get("on_incident")
    new_incidents = [s for r in reports for s in r["signals"] if s in r["incidents"]]
    if command and new_incidents:
        # 事故的处置（告警、回滚）是确定性脚本，不经过 AI
        subprocess.run(command, shell=True, cwd=project.root, timeout=600,
                       env={**__import__("os").environ, "AIPM_INCIDENT_SIGNALS": " ".join(new_incidents)})
    return reports
