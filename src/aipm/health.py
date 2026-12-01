"""服务健康：在用户入口处定时探测，量出可用率；探测连续失败时判定事故、找到该负责的发布、记录恢复用了多久。

和 maintain 里的监控项不同：监控项跟着某个变更的成功标准走，只在它的观察期内有效；
健康探测跟着服务走，不管现在有没有变更在观察期，也不管变更走的是哪条通道。可用率和恢复时间只能从这里量。

探测命令由项目提供（monitoring.health.command），退出码 0 表示可用。引擎不关心它是 HTTP 请求、冒烟脚本还是别的。
探测记录和事故记录放在 .aipm/health/ 下，是运行环境的本地状态，不进 git：定时任务要在一个保留工作目录的环境里运行。
"""
from __future__ import annotations

import json
import subprocess
import time
from datetime import timedelta
from pathlib import Path

from .maintain import parse_time, project_lock
from .repo import Project, now

DEFAULTS = {"timeout_seconds": 10, "failures_to_alarm": 2, "attribute_within_hours": 24}
DEFAULT_TARGETS = {"availability_percent": 99.5, "recover_minutes": 5}


def settings(project: Project) -> dict:
    return {**DEFAULTS, **((project.config.get("monitoring") or {}).get("health") or {})}


def targets(project: Project) -> dict:
    return {**DEFAULT_TARGETS, **(settings(project).get("targets") or {})}


def _dir(project: Project) -> Path:
    path = project.root / ".aipm" / "health"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _read(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _append(path: Path, item: dict) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\n")


def probes(project: Project) -> list[dict]:
    return _read(_dir(project) / "probes.jsonl")


def incidents(project: Project) -> list[dict]:
    """已经结束的事故，加上还没恢复的那一个（如果有）。"""
    done = _read(_dir(project) / "incidents.jsonl")
    current = open_incident(project)
    return done + ([current] if current else [])


def open_incident(project: Project) -> dict | None:
    path = _dir(project) / "open-incident.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def save_open(project: Project, incident: dict | None) -> None:
    path = _dir(project) / "open-incident.json"
    if incident is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(json.dumps(incident, ensure_ascii=False, indent=2), encoding="utf-8")


def probe(project: Project, at: str | None = None) -> dict:
    """探测一次并记下来。返回 {at, ok, ms, detail}。没有配置探测命令时抛 ValueError。"""
    conf = settings(project)
    command = (conf.get("command") or "").strip()
    if not command:
        raise ValueError("aipm.yaml 没有配置 monitoring.health.command（在用户入口处检查服务是否可用的命令，退出码 0 表示可用）")
    started = time.monotonic()
    try:
        r = subprocess.run(command, shell=True, cwd=project.root, capture_output=True, text=True, errors="replace",
                           timeout=conf["timeout_seconds"])
        ok, tail = r.returncode == 0, (r.stdout + r.stderr).strip().splitlines()[-3:]
        detail = "" if ok else f"退出码 {r.returncode}" + (f"：{' | '.join(tail)}" if tail else "")
    except subprocess.TimeoutExpired:
        ok, detail = False, f"超过 {conf['timeout_seconds']} 秒没有响应"
    item = {"at": at or now(), "ok": ok, "ms": round((time.monotonic() - started) * 1000), "detail": detail[:500]}
    with project_lock(project):
        _append(_dir(project) / "probes.jsonl", item)
    return item


def failing_streak(project: Project) -> list[dict]:
    """最近连续失败的那几次探测，按时间顺序。最近一次是成功的就返回空。"""
    streak = []
    for item in reversed(probes(project)):
        if item["ok"]:
            break
        streak.append(item)
    return streak[::-1]


def live_release(project: Project) -> dict | None:
    """现在线上跑的是哪个变更发布的：最近一次成功发布、之后没有被回滚的那一个。返回 {change_id, at, commit}。"""
    latest = None
    for change_id in project.change_ids():
        state = None
        for r in project.change(change_id).status.get("releases") or []:
            if r["action"] == "deploy":
                state = {"change_id": change_id, "at": r["at"], "commit": r["commit"]} if r["ok"] else None
            elif r["action"] == "verify" and not r["ok"]:
                state = None
            elif r["action"] == "rollback" and r["ok"]:
                state = None
        if state and (latest is None or parse_time(state["at"]) >= parse_time(latest["at"])):
            latest = state
    return latest


def responsible_release(project: Project, at: str) -> dict | None:
    """这次事故该算在哪次发布头上：线上的那次发布如果是在 attribute_within_hours 之内做的，就是它。

    更早发布、已经稳定运行了这么久的版本突然不可用，更可能是基础设施的问题，回滚它解决不了，交给人。"""
    release = live_release(project)
    if release is None:
        return None
    age = parse_time(at) - parse_time(release["at"])
    return release if age <= timedelta(hours=settings(project)["attribute_within_hours"]) else None


def start_incident(project: Project, streak: list[dict], release: dict | None, signal_id: str) -> dict:
    incident = {"signal": signal_id, "change": release["change_id"] if release else None,
                "kind": "change" if release else "infrastructure",
                "first_failure_at": streak[0]["at"], "detected_at": streak[-1]["at"],
                "rollback": None, "recovered_at": None, "detail": streak[-1]["detail"]}
    save_open(project, incident)
    return incident


def close_incident(project: Project, at: str) -> dict | None:
    """探测恢复正常：结束当前的事故，记下恢复时间。"""
    incident = open_incident(project)
    if incident is None:
        return None
    incident["recovered_at"] = at
    with project_lock(project):
        _append(_dir(project) / "incidents.jsonl", incident)
    save_open(project, None)
    return incident


def seconds_between(start: str | None, end: str | None) -> float | None:
    return (parse_time(end) - parse_time(start)).total_seconds() if start and end else None


def report(project: Project, since: str | None = None, until: str | None = None) -> dict:
    """可用率和每次事故的恢复用时。

    可用率按探测结果算：每次探测的结果算到下一次探测为止。不可用时间按事故归类：
    发布引起的（引擎负责）和基础设施的（单独记录）。"""
    items = [p for p in probes(project) if (since is None or p["at"] >= since) and (until is None or p["at"] <= until)]
    goal = targets(project)
    out = {"since": since or (items[0]["at"] if items else None), "until": until or (items[-1]["at"] if items else None),
           "probes": len(items), "failed_probes": sum(1 for p in items if not p["ok"]),
           "availability_percent": None, "availability_excluding_infrastructure_percent": None,
           "downtime_seconds": {"change": 0.0, "infrastructure": 0.0, "unattributed": 0.0},
           "incidents": [], "targets": goal, "met": {}}
    found = [i for i in incidents(project) if (since is None or i["detected_at"] >= since) and (until is None or i["detected_at"] <= until)]
    total = 0.0
    for current, following in zip(items, items[1:]):
        span = (parse_time(following["at"]) - parse_time(current["at"])).total_seconds()
        total += span
        if current["ok"]:
            continue
        owner = next((i for i in found if i["first_failure_at"] <= current["at"] and (i["recovered_at"] is None or current["at"] < i["recovered_at"])), None)
        out["downtime_seconds"][owner["kind"] if owner else "unattributed"] += span
    down = sum(out["downtime_seconds"].values())
    if total > 0:
        out["availability_percent"] = round(100 * (total - down) / total, 4)
        out["availability_excluding_infrastructure_percent"] = round(100 * (total - down + out["downtime_seconds"]["infrastructure"]) / total, 4)
    for i in found:
        rollback = i.get("rollback") or {}
        out["incidents"].append({
            **i,
            "seconds_to_detect": seconds_between(i["first_failure_at"], i["detected_at"]),
            "seconds_to_roll_back": seconds_between(i["detected_at"], rollback.get("finished_at")),
            "seconds_to_recover": seconds_between(i["detected_at"], i["recovered_at"]),
        })
    limit = goal["recover_minutes"] * 60
    judged = [i for i in out["incidents"] if i["kind"] == "change"]
    out["met"] = {
        "availability": None if out["availability_excluding_infrastructure_percent"] is None
        else out["availability_excluding_infrastructure_percent"] >= goal["availability_percent"],
        "recovery": None if not judged else all(i["seconds_to_recover"] is not None and i["seconds_to_recover"] <= limit for i in judged),
    }
    return out
