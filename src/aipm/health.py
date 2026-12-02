"""服务健康：在用户入口处定时探测，量出可用率；探测连续失败时判定事故、找到该负责的发布、记录恢复用了多久。

和 maintain 里的监控项不同：监控项跟着某个变更的成功标准走，只在它的观察期内有效；
健康探测跟着服务走，不管现在有没有变更在观察期，也不管变更走的是哪条通道。可用率和恢复时间只能从这里量。

探测命令由项目提供（monitoring.health.command），退出码 0 表示可用。引擎不关心它是 HTTP 请求、冒烟脚本还是别的。
探测记录和事故记录在状态分支的 health/ 下（.aipm/state/health/），随状态一起提交和共享：定时任务换一台机器，历史还在。
"""
from __future__ import annotations

import json
import subprocess
import time
from datetime import timedelta
from pathlib import Path

from . import proc
from .maintain import parse_time, project_lock
from .repo import Project, append_line, command_env, now, read_jsonl, remove, write_text

DEFAULTS = {"timeout_seconds": 10, "failures_to_alarm": 2, "attribute_within_hours": 24}
DEFAULT_TARGETS = {"availability_percent": 99.5, "recover_minutes": 5, "fix_minutes": 60}


def settings(project: Project) -> dict:
    return {**DEFAULTS, **((project.config.get("monitoring") or {}).get("health") or {})}


def targets(project: Project) -> dict:
    return {**DEFAULT_TARGETS, **(settings(project).get("targets") or {})}


def _dir(project: Project) -> Path:
    return project.state_root / "health"


def _read(path: Path) -> list[dict]:
    return read_jsonl(path)


def _append(path: Path, item: dict) -> None:
    append_line(path, json.dumps(item, ensure_ascii=False))


def probes(project: Project) -> list[dict]:
    """全部探测记录，包括归档了的（第 25.5 节）。"""
    from . import archive  # 避免循环导入
    return archive.read(project, "probes")


def incidents(project: Project) -> list[dict]:
    """已经结束的事故（包括归档了的），加上还没恢复的那一个（如果有）。"""
    from . import archive  # 避免循环导入
    done = archive.read(project, "incidents")
    current = open_incident(project)
    return done + ([current] if current else [])


def open_incident(project: Project) -> dict | None:
    path = _dir(project) / "open-incident.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def save_open(project: Project, incident: dict | None) -> None:
    path = _dir(project) / "open-incident.json"
    if incident is None:
        remove(path)
    else:
        write_text(path, json.dumps(incident, ensure_ascii=False, indent=2))


def probe(project: Project, at: str | None = None) -> dict:
    """探测一次并记下来。返回 {at, ok, ms, detail}。没有配置探测命令时抛 ValueError。"""
    conf = settings(project)
    command = (conf.get("command") or "").strip()
    if not command:
        raise ValueError("aipm.yaml 没有配置 monitoring.health.command（在用户入口处检查服务是否可用的命令，退出码 0 表示可用）")
    started = time.monotonic()
    try:
        r = proc.run(command, cwd=project.root, env=command_env(project), timeout=conf["timeout_seconds"])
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


def attribution(project: Project) -> dict:
    """归因和回滚的规则（monitoring.attribution，02-engine.md 25.2）：
    window_hours：线上的版本在这么多小时之内发布的，事故先算在它头上（没写时用旧的 health.attribute_within_hours，默认 24）；
    max_rollbacks：一次事故最多逐个回滚几次发布（从新到旧，每次回滚后探测，恢复了就停）。没写时是 1，和以前一样只回滚线上的那一个。"""
    conf = (project.config.get("monitoring") or {}).get("attribution") or {}
    window = conf.get("window_hours", settings(project)["attribute_within_hours"])
    try:
        window = float(window)
        most = int(conf.get("max_rollbacks", 1))
    except (TypeError, ValueError):
        raise ValueError("aipm.yaml 的 monitoring.attribution 写错了：window_hours 是小时数，max_rollbacks 是正整数")
    if window < 0 or most < 1:  # 0 小时：不把事故算在任何发布头上（一律按基础设施故障交给人）
        raise ValueError("aipm.yaml 的 monitoring.attribution 写错了：window_hours 不能是负数，max_rollbacks 至少是 1")
    return {"window_hours": window, "max_rollbacks": most}


def next_suspect(project: Project, at: str, tried: list | None = None, rule: dict | None = None) -> tuple[dict | None, str]:
    """下一个该回滚的发布：现在线上的那一个（之前回滚掉的已经不算线上了，所以逐个往前），要在归因窗口之内。
    返回（发布 {change_id, at, commit}，不是它时的原因）。"""
    rule = rule or attribution(project)
    release = live_release(project)
    if release is None:
        return None, "引擎没有记录过别的、还在线上的发布"
    if any(t.get("change") == release["change_id"] and t.get("commit") == release["commit"] for t in tried or []):
        return None, f"线上的版本仍是已经回滚过的 {release['change_id']}（回滚命令成功了，线上却没有变）"
    age = parse_time(at) - parse_time(release["at"])
    if age > timedelta(hours=rule["window_hours"]):
        return None, (f"线上的版本是 {release['change_id']} 在 {release['at']} 发布的，已经超过 "
                      f"{rule['window_hours']:g} 小时（monitoring.attribution.window_hours）")
    return release, ""


def responsible_release(project: Project, at: str) -> dict | None:
    """这次事故该算在哪次发布头上：线上的那次发布如果是在归因窗口之内做的，就是它（第一个嫌疑）。

    更早发布、已经稳定运行了这么久的版本突然不可用，更可能是基础设施的问题，回滚它解决不了，交给人。"""
    return next_suspect(project, at)[0]


def start_incident(project: Project, first_failure_at: str, detected_at: str, detail: str, release: dict | None, signal_id: str) -> dict:
    incident = {"signal": signal_id, "change": release["change_id"] if release else None,
                "kind": "change" if release else "infrastructure",
                "first_failure_at": first_failure_at, "detected_at": detected_at,
                "rollback": None, "first_rollback_at": None, "rollbacks": 0, "recovered_at": None, "detail": detail}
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
            # 5 分钟的目标两种算法都报：到第一次回滚做完（逐个回滚时第一次不一定就恢复），和到恢复可用（25.2）
            "seconds_to_first_rollback": seconds_between(i["detected_at"], i.get("first_rollback_at") or rollback.get("finished_at")),
            "seconds_to_recover": seconds_between(i["detected_at"], i["recovered_at"]),
        })
    limit = goal["recover_minutes"] * 60
    judged = [i for i in out["incidents"] if i["kind"] == "change"]
    out["fixes"] = fix_summary(project, since, until, goal["fix_minutes"] * 60)
    by_signal = {f["signal"]: f for f in out["fixes"]["items"]}
    for i in out["incidents"]:
        i["fix"] = by_signal.get(i["signal"])
    out["met"] = {
        "availability": None if out["availability_excluding_infrastructure_percent"] is None
        else out["availability_excluding_infrastructure_percent"] >= goal["availability_percent"],
        "recovery": None if not judged else all(i["seconds_to_recover"] is not None and i["seconds_to_recover"] <= limit for i in judged),
        "fix": out["fixes"]["met"],
    }
    # 按“第一次回滚做完”算的 5 分钟（逐个回滚时第一次回滚不一定恢复；没有回滚过的算不达标）
    out["first_rollback"] = {"target_minutes": goal["recover_minutes"], "met": None if not judged else all(
        i["seconds_to_first_rollback"] is not None and i["seconds_to_first_rollback"] <= limit for i in judged)}
    return out


def fix_summary(project: Project, since: str | None, until: str | None, limit: float) -> dict:
    """从事故确认（判定事故）到修复上线（修复发布、发布之后探测确认可用）的用时，对照目标。

    只看发布引起的事故（健康探测和监控项判定的都算）。分四类：自动修复并达标的、超时的（修好了但超过目标，
    或还在修、已经超过目标）、交给人的、还在修且没超时的。交给人的不算达标；基础设施故障单独列出，不算引擎的。"""
    from . import incident  # 避免循环导入

    current = parse_time(until) if until else parse_time(now())
    items, groups = [], {"fixed_in_time": [], "late": [], "handed_to_human": [], "in_progress": [], "infrastructure": []}
    for r in incident.records(project):
        if (since and r["detected_at"] < since) or (until and r["detected_at"] > until):
            continue
        took = seconds_between(r["detected_at"], r.get("fix_confirmed_at"))
        elapsed = (current - parse_time(r["detected_at"])).total_seconds()
        if r["kind"] == "infrastructure":
            group = "infrastructure"
        elif r["outcome"] == "fixed":
            group = "fixed_in_time" if took is not None and took <= limit else "late"
        elif r["outcome"] == "handed_to_human":
            group = "handed_to_human"
        else:
            group = "late" if elapsed > limit else "in_progress"
        groups[group].append(r["signal"])
        items.append({**r, "seconds_to_fix": took, "group": group, "timeline": incident.timeline(project, r["signal"])})
    judged = [i for i in items if i["group"] in ("fixed_in_time", "late", "handed_to_human")]
    return {"target_minutes": limit / 60, "items": items, **groups,
            "met": None if not judged else all(i["group"] == "fixed_in_time" for i in judged)}
