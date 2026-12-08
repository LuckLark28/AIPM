"""系统健康的流程类指标（03-workbench.md 第 6 节、9.11；每个指标的定义见 02-engine.md 27.3）。

函数只接收数据（流转记录的行、各变更的 status.yaml、变更请求、通道表、AI 配置回归的结果）、返回数字，不读文件，方便用
固定的记录测试；读文件的是 gather()。记录不够算的指标给 null 和原因，不给 0。只读：不写任何东西。

已经有命令汇总的不重复算：会话、费用和额度见 aipm stats，可用率和事故见 aipm health report（输出里的 see_also）。
"""
from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone

from . import cr as crs
from . import history
from .repo import Project

WAIT_STATES = ("awaiting_approval", "awaiting_release", "blocked", "awaiting_evaluation")  # 等人（暂缓、已签名等重新审查的时间单独算）
TERMINAL = ("done", "cancelled")
CR_STAGE = {"L4": "plan", "L3": "design", "L2": "architect", "L1": "architect"}  # 变更请求改的是哪个阶段的产出
ACCEPTED = ("accepted", "applied")
OPEN = ("open", "under_review")
VERDICTS = ("code_wrong", "test_wrong", "spec_ambiguous", "undecided")
SEE_ALSO = {"sessions_and_cost": "aipm stats --json", "availability_and_incidents": "aipm health report --json"}


# ---------- 时间 ----------

def _t(text) -> datetime | None:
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


def _seconds(a, b) -> float:
    ta, tb = _t(a), _t(b)
    return max(0.0, (tb - ta).total_seconds()) if ta and tb else 0.0


def in_range(at, since: str | None, until: str | None) -> bool:
    """at 落在 [since, until) 里。没给范围时都算；给了范围而 at 读不懂的不算。"""
    if since is None and until is None:
        return True
    t = _t(at)
    if t is None:
        return False
    return (since is None or t >= _t(since)) and (until is None or t < _t(until))


def stats(values: list[float]) -> dict:
    """个数、中位数（偶数个时取中间两个的平均）、最大值。没有值时中位数和最大值是 null。"""
    vals = [v for v in values]
    if not vals:
        return {"count": 0, "median": None, "max": None}
    num = lambda v: int(v) if float(v).is_integer() else round(v, 1)
    return {"count": len(vals), "median": num(statistics.median(vals)), "max": num(max(vals))}


def _ratio(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None


# ---------- 流转时间 ----------

def timeline(rows: list[dict], change_id: str) -> tuple[list[dict], dict | None]:
    """一个变更从记录还原的时间段：[start, end) 在哪个通道、阶段、状态，是不是人主动暂缓着，是不是已签名、在等重新审查。
    按文件里的顺序。断点是建立、流转（created、transition）、暂缓、恢复（suspend、unsuspend）和先签名后审查的签名、生效、作废
    （rereview 的 signed、effective、voided，16.1）。返回（走完的时间段，最后一个断点之后的位置 {"at", "place"}）：
    最后一段还没结束，不在时间段里。状态离开 blocked 时一定不再是暂缓（暂缓期间取消的变更没有 unsuspend）；
    离开 awaiting_approval 时一定不再等重新审查（签名随之作废，16.1）。旧版本写的行（没有 v）不用。"""
    out, place, suspended, rereview, start, opened = [], None, False, False, None, None
    for e in rows:
        if e.get("change") != change_id or not e.get("v") \
                or e.get("type") not in ("created", "transition", "suspend", "unsuspend", "rereview"):
            continue
        at = e.get("at")
        if place is not None and start is not None:
            out.append({"start": start, "end": at, "place": place, "suspended": suspended, "rereview": rereview,
                        "opened_by": opened, "seconds": _seconds(start, at)})
        if e["type"] in ("created", "transition") and isinstance(e.get("to"), dict):
            place = e["to"]
            if place.get("state") != "blocked":
                suspended = False
            if place.get("state") != "awaiting_approval":
                rereview = False
        elif e["type"] == "suspend":
            suspended = True
        elif e["type"] == "unsuspend":
            suspended = False
        elif e["type"] == "rereview":
            rereview = e.get("event") == "signed"  # 签名了才开始等；生效、作废都结束
        start, opened = at, e["type"]
    return out, ({"at": start, "place": place} if place is not None else None)


def visits(rows: list[dict], change_id: str) -> list[dict]:
    """在一个（通道，阶段）里连续待的一段：从进入它到离开它（换了阶段或通道，或变更完成）。
    以取消结束的不算（没走完），还没离开的不算。每段：通道、阶段、开始和结束时间、总时长（含暂缓）、其中等人的时长、
    暂缓的时长、已签名等重新审查的时长（人没有事要做，是 AI 在审，不算等人）、
    每一次等人（同一个等人的状态连续的一段，不含暂缓和等重新审查的部分）。"""
    out, cur = [], None

    def close(at: str, keep: bool) -> None:
        nonlocal cur
        if cur is not None and keep:
            cur["ended_at"] = at
            out.append(cur)
        cur = None

    segs, tail = timeline(rows, change_id)
    for seg in segs:
        p = seg["place"]
        if p.get("state") in TERMINAL:  # 完成算走完了这一段；取消的不算。之后又被重新打开的（修复被回滚）从新的一段算
            close(seg["start"], p["state"] == "done")
            continue
        key = (p.get("lane"), p.get("stage"))
        if cur is not None and (cur["lane"], cur["stage"]) != key:
            close(seg["start"], True)
        if cur is None:
            cur = {"lane": key[0], "stage": key[1], "started_at": seg["start"], "total": 0.0, "human_wait": 0.0,
                   "suspended": 0.0, "rereview": 0.0, "waits": []}
        cur["total"] += seg["seconds"]
        if seg["suspended"]:
            cur["suspended"] += seg["seconds"]
        elif seg["rereview"] and p.get("state") == "awaiting_approval":
            cur["rereview"] += seg["seconds"]
        elif p.get("state") in WAIT_STATES:
            if seg["opened_by"] == "rereview" and not seg["seconds"]:
                continue  # 生效和随之而来的阶段变化在同一次保存里：中间那一瞬不算又等了一次人
            cur["human_wait"] += seg["seconds"]
            last = cur["waits"][-1] if cur["waits"] else None
            if last and last["state"] == p["state"] and last["end"] == seg["start"]:
                last["seconds"] += seg["seconds"]
                last["end"] = seg["end"]
            else:
                cur["waits"].append({"state": p["state"], "seconds": seg["seconds"], "end": seg["end"]})
    if cur is not None and tail is not None:  # 最后一个断点：到了别的阶段或完成，这一段就走完了；取消、还在这一段里的不算
        p = tail["place"]
        if p.get("state") == "done" or (p.get("state") != "cancelled" and (p.get("lane"), p.get("stage")) != (cur["lane"], cur["stage"])):
            close(tail["at"], True)
    return out


def flow_times(rows: list[dict], change_ids: list[str], since: str | None = None, until: str | None = None) -> list[dict] | None:
    """按（通道，阶段）汇总走完的每一段：个数、总时长、等人的时长、暂缓的时长、已签名等重新审查的时长（中位数、最大值），
    以及每种等人的状态各等了几次、每次多久。按离开的时间切时间范围。一段都没有时 None。"""
    groups: dict[tuple, list[dict]] = {}
    for cid in change_ids:
        for v in visits(rows, cid):
            if in_range(v["ended_at"], since, until):
                groups.setdefault((v["lane"], v["stage"]), []).append(v)
    if not groups:
        return None
    order = ["plan", "design", "architect", "develop", "deploy", "maintain"]
    out = []
    for (lane, stage), vs in sorted(groups.items(), key=lambda kv: (str(kv[0][0]), order.index(kv[0][1]) if kv[0][1] in order else 99)):
        waits = {}
        for state in WAIT_STATES:
            found = [w["seconds"] for v in vs for w in v["waits"] if w["state"] == state]
            if found:
                waits[state] = stats(found)
        out.append({"lane": lane, "stage": stage, "visits": len(vs), "total_seconds": stats([v["total"] for v in vs]),
                    "human_wait_seconds": stats([v["human_wait"] for v in vs]),
                    "suspended_seconds": stats([v["suspended"] for v in vs]),
                    "rereview_wait_seconds": stats([v["rereview"] for v in vs]), "waits": waits})
    return out


# ---------- 被变更请求打回的比率 ----------

def entered_develop(rows: list[dict], change_id: str, status: dict | None) -> tuple[bool, str | None]:
    """这个变更进没进过 develop，第一次进入的时间。记录里没有它的流转时（旧变更），按状态判断，时间不详。"""
    for e in rows:
        if e.get("change") == change_id and e.get("v") and e.get("type") in ("created", "transition") \
                and isinstance(e.get("to"), dict) and e["to"].get("stage") == "develop":
            return True, e.get("at")
    s = status or {}
    if any(e.get("change") == change_id and e.get("v") for e in rows):
        return False, None
    return bool(s.get("baseline_commit")) or s.get("stage") in ("develop", "deploy", "maintain"), None


def cr_bounce(rows: list[dict], statuses: dict[str, dict], crs_by_change: dict[str, list[dict]], lanes: dict,
              since: str | None = None, until: str | None = None) -> dict | None:
    """各阶段被变更请求打回的比率，按变更请求改的是哪个阶段的产出分：L4 → plan（intent），L3 → design（spec），
    L1、L2 → architect（技术方案、契约）。

    分母：进入过 develop（变更请求只在 develop 提出）、走过这个阶段（通道里有这个阶段，通道变过的任何一条有都算）的变更数。
    分子：其中至少有一个改这个阶段产出的变更请求被同意（accepted、applied）的变更数。时间范围按变更第一次进入 develop 的时间切
    （记录里没有这个时间的旧变更只在不限时间时算）。同时给出按级别的变更请求个数：提出、同意、驳回、还没裁决。没有进入过 develop 的变更时 None。"""
    stages = {name: set((lane or {}).get("stages") or []) for name, lane in (lanes or {}).items()}
    picked = []
    for cid, s in statuses.items():
        went, at = entered_develop(rows, cid, s)
        if went and (since is None and until is None or (at is not None and in_range(at, since, until))):
            picked.append(cid)
    if not picked:
        return None
    by_stage = {}
    for stage, levels in (("plan", ["L4"]), ("design", ["L3"]), ("architect", ["L1", "L2"])):
        base = [cid for cid in picked
                if any(stage in stages.get(h.get("lane"), set()) for h in statuses[cid].get("lane_history") or [{"lane": statuses[cid].get("lane")}])]
        bounced = [cid for cid in base if any(c.get("level") in levels and c.get("status") in ACCEPTED for c in crs_by_change.get(cid) or [])]
        by_stage[stage] = {"levels": levels, "changes": len(base), "bounced": len(bounced), "rate": _ratio(len(bounced), len(base)),
                           "why_null": None if base else "没有走过这个阶段、又进入过 develop 的变更"}
    by_level = {}
    for level in ("L1", "L2", "L3", "L4"):
        mine = [c for cid in picked for c in crs_by_change.get(cid) or [] if c.get("level") == level]
        by_level[level] = {"raised": len(mine), "accepted": sum(1 for c in mine if c.get("status") in ACCEPTED),
                           "rejected": sum(1 for c in mine if c.get("status") == "rejected"),
                           "open": sum(1 for c in mine if c.get("status") in OPEN)}
    return {"changes": len(picked), "by_stage": by_stage, "by_level": by_level}


# ---------- 测试争议的裁决分布 ----------

def test_disputes(crs_by_change: dict[str, list[dict]], since: str | None = None, until: str | None = None) -> dict | None:
    """测试争议（带 disputed_test 的变更请求，包括仲裁认定规格有歧义、改成上游请求的那些）按现在的仲裁结论分：
    code_wrong（测试对、实现错）、test_wrong（测试错）、spec_ambiguous（规格有歧义）、undecided（判断不了，转人）、
    pending（还没有结论）。escalated_to_human：现在仍是测试争议、要人仲裁的（同一个测试被争议超过上限，或仲裁给不出结论）。
    人仲裁之后结论会盖掉 undecided，所以 undecided 只数还没被人处理的。按提出的时间切。没有争议时 None。"""
    found = [c for cs in crs_by_change.values() for c in cs or [] if c.get("disputed_test") and in_range(c.get("raised_at"), since, until)]
    if not found:
        return None
    verdicts = {v: 0 for v in (*VERDICTS, "pending")}
    for c in found:
        v = (c.get("arbitration") or {}).get("verdict")
        verdicts[v if v in VERDICTS else "pending"] += 1
    decided = sum(verdicts[v] for v in ("code_wrong", "test_wrong", "spec_ambiguous"))
    return {"disputes": len(found), "verdicts": verdicts,
            "escalated_to_human": sum(1 for c in found if c.get("level") == "dispute" and c.get("requires_human")),
            "test_wrong_rate": _ratio(verdicts["test_wrong"], decided),
            "why_null": None if decided else "还没有给出结论的争议"}


# ---------- 通道变化 ----------

def lane_changes(statuses: dict[str, dict], lanes: dict, since: str | None = None, until: str | None = None) -> dict | None:
    """每个变更的 lane_history 里相邻两条之间的变化，按“从哪条到哪条”数，按后一条的时间切。按 lanes.yaml 的 rank 分升级、降级
    （rank 读不到的方向是 null）。changes_seen：时间范围内建立的（或不限时间时全部的）变更数，作为“多少变更里升了几次”的分母。"""
    rank = {name: (lane or {}).get("rank") for name, lane in (lanes or {}).items()}
    pairs: dict[tuple, int] = {}
    seen = 0
    for s in statuses.values():
        hist = s.get("lane_history") or []
        if hist and in_range(hist[0].get("at"), since, until):
            seen += 1
        for a, b in zip(hist, hist[1:]):
            if a.get("lane") != b.get("lane") and in_range(b.get("at"), since, until):
                pairs[(a.get("lane"), b.get("lane"))] = pairs.get((a.get("lane"), b.get("lane")), 0) + 1
    if not pairs and not seen:
        return None

    def direction(a, b):
        ra, rb = rank.get(a), rank.get(b)
        if not isinstance(ra, (int, float)) or not isinstance(rb, (int, float)):
            return None
        return "upgrade" if rb > ra else "downgrade" if rb < ra else None

    rows = [{"from": a, "to": b, "count": n, "direction": direction(a, b)} for (a, b), n in sorted(pairs.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1])))]
    return {"changes_seen": seen, "upgrades": sum(r["count"] for r in rows if r["direction"] == "upgrade"),
            "downgrades": sum(r["count"] for r in rows if r["direction"] == "downgrade"), "by_pair": rows}


# ---------- 成功标准的达成率 ----------

def outcomes(statuses: dict[str, dict], since: str | None = None, until: str | None = None) -> dict | None:
    """有观察期结论（status.yaml 的 outcome）的变更里，每条成功标准的结论：met、not_met、not_evaluated（等人评估）。
    达成率 = met /（met + not_met），还在等人评估的不进分母。按观察期结束的时间（outcome.evaluated_at）切。
    observing：现在还在观察期内的变更数（不切时间）。没有任何结论时 None。"""
    counts = {"met": 0, "not_met": 0, "not_evaluated": 0}
    changes = 0
    for s in statuses.values():
        o = s.get("outcome") or {}
        if not o.get("criteria") or not in_range(o.get("evaluated_at"), since, until):
            continue
        changes += 1
        for v in o["criteria"].values():
            if v in counts:
                counts[v] += 1
    observing = sum(1 for s in statuses.values() if s.get("stage") == "maintain" and s.get("state") == "in_progress")
    if not changes:
        return None
    judged = counts["met"] + counts["not_met"]
    return {"changes": changes, "criteria": counts, "rate": _ratio(counts["met"], judged),
            "why_null": None if judged else "有结论的标准都还在等人评估", "observing": observing}


# ---------- AI 配置回归的趋势 ----------

def eval_trend(results: list[dict], since: str | None = None, until: str | None = None) -> list[dict] | None:
    """每次 aipm eval run 的结果（.aipm/evals/ 下按时间命名的文件，本机）：时间、是否冒烟、通过率、门槛、是否达标、
    退步的任务数、任务数、配置的指纹（前 12 位）。按时间排。没有时 None。"""
    rows = []
    for r in results:
        if not isinstance(r, dict) or not in_range(r.get("at"), since, until):
            continue
        rows.append({"at": r.get("at"), "smoke": bool(r.get("smoke")), "pass_rate": r.get("pass_rate"),
                     "min_pass_rate": r.get("min_pass_rate"), "passed": r.get("passed"),
                     "regressions": len(r.get("regressions") or []), "tasks": len(r.get("tasks") or {}),
                     "config_hash": (r.get("config_hash") or "")[:12] or None})
    rows.sort(key=lambda r: str(r["at"]))
    return rows or None


# ---------- 汇总 ----------

REASONS = {
    "cr_bounce": "还没有进入过 develop 的变更（变更请求只在 develop 提出）",
    "test_disputes": "还没有测试争议",
    "flow_times": "还没有走完的阶段（还在进行、以取消结束的不算），或流转记录里没有这些变更的流转",
    "lane_changes": "还没有变更",
    "outcomes": "还没有观察期结束、有结论的变更",
    "ai_config_evals": "这台机器上还没有 aipm eval run 的结果（结果在本机的 .aipm/evals/，不在状态分支上）",
}


def summarize(rows: list[dict], statuses: dict[str, dict], crs_by_change: dict[str, list[dict]], lanes: dict,
              evals: list[dict], since: str | None = None, until: str | None = None) -> dict:
    data = {
        "since": since, "until": until,
        "cr_bounce": cr_bounce(rows, statuses, crs_by_change, lanes, since, until),
        "test_disputes": test_disputes(crs_by_change, since, until),
        "flow_times": flow_times(rows, sorted(statuses), since, until),
        "lane_changes": lane_changes(statuses, lanes, since, until),
        "outcomes": outcomes(statuses, since, until),
        "ai_config_evals": eval_trend(evals, since, until),
    }
    data["missing"] = {k: REASONS[k] for k in REASONS if data[k] is None}
    data["see_also"] = dict(SEE_ALSO)
    return data


def gather(project: Project, since: str | None = None, until: str | None = None) -> dict:
    """读流转记录、各变更的状态和变更请求、通道表、本机的回归结果，算出全部指标。只读。"""
    from . import evals  # 避免循环导入
    statuses, by_change = {}, {}
    for cid in project.change_ids():
        try:
            change = project.change(cid)
            statuses[cid] = change.status
            by_change[cid] = crs.all_crs(change)
        except Exception:  # 读不了的状态文件不让整个汇总失败（aipm verify 会报出来）
            continue
    try:
        lanes = project.lanes
    except Exception:
        lanes = {}
    results = []
    folder = project.root / evals.RESULTS_DIR
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        if path.name == "latest.json":  # 和最近一次完整回归那个按时间命名的文件是同一份
            continue
        try:
            results.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return summarize(history.read(project), statuses, by_change, lanes, results, since, until)
