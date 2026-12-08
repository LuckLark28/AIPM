"""系统健康的流程类指标（03-workbench.md 9.11，02-engine.md 27.3）。

算法只吃数据（流转记录、状态、变更请求、通道表、回归结果）：用固定的时间和固定的记录测每个数；记录不够时给 null 和原因，
不给 0；时间范围；暂缓的时间不算等人。最后用真实的流程跑一次命令，看输出的结构，并且命令什么都不改。
"""
from __future__ import annotations

import json

from aipm import metrics
from aipm.repo import Project
from test_bash_guard import ok
from test_develop import dev, git, started  # noqa: F401

LANES = {"hotfix": {"rank": 0, "stages": ["develop", "deploy"]}, "minor": {"rank": 1, "stages": ["plan", "architect", "develop", "deploy"]},
         "feature": {"rank": 2, "stages": ["plan", "design", "architect", "develop", "deploy", "maintain"]},
         "critical": {"rank": 3, "stages": ["plan", "design", "architect", "develop", "deploy", "maintain"]}}


def t(day: int, hour: int = 0) -> str:
    return f"2026-01-{day:02d}T{hour:02d}:00:00Z"


def place(stage: str, state: str, lane: str = "feature") -> dict:
    return {"lane": lane, "stage": stage, "state": state}


def flow(cid: str, *steps) -> list[dict]:
    """steps：（时间，类型，位置）；第一步是建立。"""
    rows = []
    for at, kind, to in steps:
        e = {"v": 2, "at": at, "type": kind, "change": cid}
        if kind in ("created", "transition"):
            e["to"] = to
        rows.append(e)
    return rows


# 一个 feature 变更：plan 做了 1 天、等审批 1 天；design 做了 1 天、暂停等人 2 小时、暂缓 1 天（不算等人）、恢复后又等了 1 小时、
# 解除后做了 1 天；architect 做了半天就完成（直接到 done，模拟走完）
STEPS = flow(
    "CHG-0001",
    (t(1), "created", place("plan", "in_progress")),
    (t(2), "transition", place("plan", "awaiting_approval")),
    (t(3), "transition", place("design", "in_progress")),
    (t(4), "transition", place("design", "blocked")),
    (t(4, 2), "suspend", None),
    (t(5, 2), "unsuspend", None),
    (t(5, 3), "transition", place("design", "in_progress")),
    (t(6, 3), "transition", place("architect", "in_progress")),
    (t(6, 15), "transition", place("architect", "done")),
)


# ---------- 基础 ----------

def test_stats_give_count_median_and_max_and_null_when_empty():
    assert metrics.stats([]) == {"count": 0, "median": None, "max": None}
    assert metrics.stats([3, 1, 2]) == {"count": 3, "median": 2, "max": 3}
    assert metrics.stats([1, 2]) == {"count": 2, "median": 1.5, "max": 2}


def test_time_range_is_half_open_and_unreadable_times_are_left_out():
    assert metrics.in_range(t(1), t(1), t(2)) and not metrics.in_range(t(2), t(1), t(2))
    assert metrics.in_range("看不懂", None, None) and not metrics.in_range("看不懂", t(1), None)


# ---------- 流转时间 ----------

def test_visits_split_human_wait_and_suspended_time():
    plan, design, architect = metrics.visits(STEPS, "CHG-0001")
    assert (plan["stage"], plan["total"], plan["human_wait"], plan["suspended"]) == ("plan", 2 * 86400, 86400, 0)
    assert plan["waits"] == [{"state": "awaiting_approval", "seconds": 86400, "end": t(3)}]
    assert design["total"] == 3 * 86400 + 3 * 3600  # 从进入 design 到进入 architect，含暂缓
    assert design["suspended"] == 86400  # 暂缓的一天
    assert design["human_wait"] == 2 * 3600 + 3600  # 暂缓前等了 2 小时、恢复后又等了 1 小时
    assert [w["seconds"] for w in design["waits"]] == [7200, 3600]
    assert (architect["total"], architect["ended_at"]) == (12 * 3600, t(6, 15))


def rereview(at: str, event: str, cid: str = "CHG-0001") -> dict:
    """先签名后审查（02-engine.md 16.1）的流转记录：signed、effective、voided。"""
    return {"v": 2, "at": at, "type": "rereview", "change": cid, "event": event, "stage": "design", "review": "spec"}


def test_time_signed_and_waiting_for_rereview_is_not_human_wait():
    """签名之后、重新审查有结论之前，状态仍是等审批，但人没有事要做：这段单独算，不算等人。签名到生效。"""
    rows = flow("CHG-0001", (t(1), "created", place("design", "in_progress")), (t(2), "transition", place("design", "awaiting_approval")))
    rows += [rereview(t(2, 3), "signed"), rereview(t(2, 5), "effective")]
    rows += flow("CHG-0001", (t(2, 5), "transition", place("architect", "in_progress")), (t(3), "transition", place("architect", "done")))
    design, _ = metrics.visits(rows, "CHG-0001")
    assert (design["total"], design["human_wait"], design["rereview"], design["suspended"]) == (86400 + 5 * 3600, 3 * 3600, 2 * 3600, 0)
    assert design["waits"] == [{"state": "awaiting_approval", "seconds": 3 * 3600, "end": t(2, 3)}]
    found = next(r for r in metrics.flow_times(rows, ["CHG-0001"]) if r["stage"] == "design")
    assert found["rereview_wait_seconds"] == {"count": 1, "median": 7200, "max": 7200}
    assert found["human_wait_seconds"]["max"] == 3 * 3600


def test_a_voided_signature_puts_the_wait_back_on_the_human():
    """签名到作废（审查没通过）：作废之后人又有事要做了，从作废起算回等人。"""
    rows = flow("CHG-0001", (t(1), "created", place("design", "in_progress")), (t(2), "transition", place("design", "awaiting_approval")))
    rows += [rereview(t(2, 1), "signed"), rereview(t(2, 3), "voided")]
    rows += flow("CHG-0001", (t(2, 6), "transition", place("architect", "in_progress")), (t(3), "transition", place("architect", "done")))
    design, _ = metrics.visits(rows, "CHG-0001")
    assert (design["human_wait"], design["rereview"]) == (3600 + 3 * 3600, 2 * 3600)
    assert [w["seconds"] for w in design["waits"]] == [3600, 3 * 3600]  # 签名前一次、作废后一次


def test_leaving_awaiting_approval_ends_the_rereview_wait_even_without_its_record():
    """离开等审批时签名一定作废（16.1）；即使缺了作废那一条，之后暂停的时间照样算等人。"""
    rows = flow("CHG-0001", (t(1), "created", place("design", "awaiting_approval")))
    rows += [rereview(t(1, 1), "signed")]
    rows += flow("CHG-0001", (t(1, 2), "transition", place("design", "blocked")), (t(1, 5), "transition", place("architect", "in_progress")))
    [design] = metrics.visits(rows, "CHG-0001")
    assert (design["human_wait"], design["rereview"]) == (3600 + 3 * 3600, 3600)


def test_cancelled_and_unfinished_visits_are_not_counted():
    rows = flow("CHG-0002", (t(1), "created", place("plan", "in_progress")), (t(2), "transition", place("plan", "cancelled")))
    rows += flow("CHG-0003", (t(1), "created", place("plan", "in_progress")), (t(2), "transition", place("plan", "awaiting_approval")))
    assert metrics.visits(rows, "CHG-0002") == [] and metrics.visits(rows, "CHG-0003") == []
    assert metrics.flow_times(rows, ["CHG-0002", "CHG-0003"]) is None


def test_a_reopened_change_starts_a_new_visit():
    rows = flow("CHG-0004", (t(1), "created", place("develop", "in_progress", "hotfix")),
                (t(2), "transition", place("develop", "done", "hotfix")),
                (t(3), "transition", place("develop", "in_progress", "hotfix")),
                (t(5), "transition", place("deploy", "in_progress", "hotfix")))
    assert [(v["stage"], v["total"]) for v in metrics.visits(rows, "CHG-0004")] == [("develop", 86400), ("develop", 2 * 86400)]


def test_flow_times_group_by_lane_and_stage_and_filter_by_when_the_visit_ended():
    other = flow("CHG-0005", (t(10), "created", place("plan", "in_progress")), (t(10, 6), "transition", place("plan", "awaiting_approval")),
                 (t(11), "transition", place("design", "in_progress")))
    rows = STEPS + other
    found = metrics.flow_times(rows, ["CHG-0001", "CHG-0005"])
    plan = next(r for r in found if r["stage"] == "plan")
    assert plan["visits"] == 2 and plan["total_seconds"] == {"count": 2, "median": 86400 * 1.5, "max": 2 * 86400}
    assert plan["human_wait_seconds"] == {"count": 2, "median": (86400 + 18 * 3600) / 2, "max": 86400}
    assert plan["waits"] == {"awaiting_approval": {"count": 2, "median": (86400 + 18 * 3600) / 2, "max": 86400}}
    assert [r["stage"] for r in found] == ["plan", "design", "architect"]
    design = next(r for r in found if r["stage"] == "design")
    assert design["suspended_seconds"]["max"] == 86400 and set(design["waits"]) == {"blocked"}
    only_late = metrics.flow_times(rows, ["CHG-0001", "CHG-0005"], since=t(7))
    assert [(r["stage"], r["visits"]) for r in only_late] == [("plan", 1)]
    assert metrics.flow_times(rows, ["CHG-0001"], since=t(20)) is None


def test_old_records_without_a_version_are_ignored():
    rows = [{**e, "v": None} for e in STEPS]
    assert metrics.visits(rows, "CHG-0001") == []


# ---------- 被变更请求打回 ----------

def status(lane: str = "feature", stage: str = "develop", history=None, **kw) -> dict:
    return {"lane": lane, "stage": stage, "state": "in_progress", "lane_history": history or [{"lane": lane, "at": t(1)}], **kw}


def entered(cid: str, at: str, lane: str = "feature") -> list[dict]:
    return flow(cid, (t(1), "created", place("plan", "in_progress", lane)), (at, "transition", place("develop", "in_progress", lane)))


def cr(level: str, state: str, **kw) -> dict:
    return {"level": level, "status": state, "raised_at": t(5), **kw}


def test_bounce_rate_per_stage_counts_changes_with_an_accepted_request():
    rows = entered("CHG-0001", t(3)) + entered("CHG-0002", t(4)) + entered("CHG-0003", t(5), "minor") \
        + flow("CHG-0004", (t(1), "created", place("plan", "in_progress")))
    statuses = {"CHG-0001": status(), "CHG-0002": status(), "CHG-0003": status("minor"), "CHG-0004": status(stage="plan")}
    by = {"CHG-0001": [cr("L3", "applied"), cr("L3", "rejected")], "CHG-0002": [cr("L4", "open"), cr("L1", "accepted")],
          "CHG-0003": [cr("L2", "accepted")]}
    r = metrics.cr_bounce(rows, statuses, by, LANES)
    assert r["changes"] == 3  # 没进过 develop 的不算
    assert r["by_stage"]["design"] == {"levels": ["L3"], "changes": 2, "bounced": 1, "rate": 0.5, "why_null": None}  # minor 没有 design
    assert (r["by_stage"]["plan"]["changes"], r["by_stage"]["plan"]["bounced"], r["by_stage"]["plan"]["rate"]) == (3, 0, 0.0)
    assert (r["by_stage"]["architect"]["bounced"], r["by_stage"]["architect"]["rate"]) == (2, round(2 / 3, 4))
    assert r["by_level"]["L3"] == {"raised": 2, "accepted": 1, "rejected": 1, "open": 0}
    assert r["by_level"]["L4"] == {"raised": 1, "accepted": 0, "rejected": 0, "open": 1}
    late = metrics.cr_bounce(rows, statuses, by, LANES, since=t(4))
    assert late["changes"] == 2 and late["by_stage"]["design"]["changes"] == 1


def test_bounce_rate_is_null_with_a_reason_when_nobody_reached_develop_or_the_stage():
    rows = flow("CHG-0001", (t(1), "created", place("plan", "in_progress")))
    assert metrics.cr_bounce(rows, {"CHG-0001": status(stage="plan")}, {}, LANES) is None
    rows = entered("CHG-0001", t(2), "hotfix")
    r = metrics.cr_bounce(rows, {"CHG-0001": status("hotfix")}, {}, LANES)
    assert r["by_stage"]["design"]["rate"] is None and r["by_stage"]["design"]["why_null"]


# ---------- 测试争议 ----------

def test_dispute_verdicts_are_counted_and_the_test_wrong_rate_ignores_undecided():
    by = {"CHG-0001": [cr("dispute", "applied", disputed_test="TS-01", arbitration={"verdict": "test_wrong"}),
                       cr("dispute", "rejected", disputed_test="TS-02", arbitration={"verdict": "code_wrong"}),
                       cr("dispute", "open", disputed_test="TS-03", requires_human=True, arbitration={"verdict": "undecided"}),
                       cr("L3", "open", disputed_test="TS-04", arbitration={"verdict": "spec_ambiguous"}),
                       cr("dispute", "open", disputed_test="TS-05"), cr("L1", "accepted")]}
    r = metrics.test_disputes(by)
    assert r["disputes"] == 5
    assert r["verdicts"] == {"code_wrong": 1, "test_wrong": 1, "spec_ambiguous": 1, "undecided": 1, "pending": 1}
    assert r["escalated_to_human"] == 1 and r["test_wrong_rate"] == round(1 / 3, 4) and r["why_null"] is None
    assert metrics.test_disputes({}) is None
    only_pending = metrics.test_disputes({"CHG-0001": [cr("dispute", "open", disputed_test="TS-01")]})
    assert only_pending["test_wrong_rate"] is None and only_pending["why_null"]
    assert metrics.test_disputes(by, since=t(6)) is None


# ---------- 通道变化 ----------

def test_lane_changes_by_pair_with_direction_from_the_rank():
    statuses = {"CHG-0001": status("feature", history=[{"lane": "minor", "at": t(1)}, {"lane": "feature", "at": t(3)}]),
                "CHG-0002": status("critical", history=[{"lane": "minor", "at": t(2)}, {"lane": "feature", "at": t(4)},
                                                        {"lane": "critical", "at": t(5)}]),
                "CHG-0003": status("minor", history=[{"lane": "feature", "at": t(2)}, {"lane": "minor", "at": t(6)}]),
                "CHG-0004": status("odd", history=[{"lane": "feature", "at": t(2)}, {"lane": "odd", "at": t(6)}])}
    r = metrics.lane_changes(statuses, LANES)
    assert (r["changes_seen"], r["upgrades"], r["downgrades"]) == (4, 3, 1)
    assert {(p["from"], p["to"]): (p["count"], p["direction"]) for p in r["by_pair"]} == {
        ("minor", "feature"): (2, "upgrade"), ("feature", "critical"): (1, "upgrade"), ("feature", "minor"): (1, "downgrade"),
        ("feature", "odd"): (1, None)}
    assert metrics.lane_changes(statuses, LANES, since=t(5))["by_pair"] == [
        {"from": "feature", "to": "critical", "count": 1, "direction": "upgrade"},
        {"from": "feature", "to": "minor", "count": 1, "direction": "downgrade"},
        {"from": "feature", "to": "odd", "count": 1, "direction": None}]
    assert metrics.lane_changes({}, LANES) is None


# ---------- 成功标准 ----------

def test_outcome_rate_leaves_out_criteria_still_waiting_for_a_human():
    statuses = {"CHG-0001": status(stage="maintain", state="done", outcome={"evaluated_at": t(3), "criteria": {"SC-1": "met", "SC-2": "not_met"}}),
                "CHG-0002": status(stage="maintain", outcome={"evaluated_at": t(5), "criteria": {"SC-1": "met", "SC-2": "not_evaluated"}}),
                "CHG-0003": status(stage="maintain")}
    r = metrics.outcomes(statuses)
    assert r == {"changes": 2, "criteria": {"met": 2, "not_met": 1, "not_evaluated": 1}, "rate": round(2 / 3, 4), "why_null": None,
                 "observing": 2}
    late = metrics.outcomes(statuses, since=t(4))
    assert (late["changes"], late["rate"], late["criteria"]["not_evaluated"]) == (1, 1.0, 1)
    statuses["CHG-0002"]["outcome"]["criteria"] = {"SC-2": "not_evaluated"}
    waiting = metrics.outcomes(statuses, since=t(4))
    assert waiting["rate"] is None and waiting["why_null"] and waiting["criteria"] == {"met": 0, "not_met": 0, "not_evaluated": 1}
    assert metrics.outcomes({"CHG-0003": statuses["CHG-0003"]}) is None


# ---------- AI 配置回归 ----------

def test_eval_trend_is_sorted_by_time():
    results = [{"at": t(5), "smoke": False, "pass_rate": 0.9, "min_pass_rate": 0.8, "passed": True, "regressions": [], "tasks": {"a": {}, "b": {}},
                "config_hash": "0123456789abcdef"},
               {"at": t(2), "smoke": True, "pass_rate": 0.5, "min_pass_rate": 0.8, "passed": False, "regressions": ["a"], "tasks": {"a": {}}}]
    r = metrics.eval_trend(results)
    assert [x["at"] for x in r] == [t(2), t(5)]
    assert r[0] == {"at": t(2), "smoke": True, "pass_rate": 0.5, "min_pass_rate": 0.8, "passed": False, "regressions": 1, "tasks": 1,
                    "config_hash": None}
    assert r[1]["config_hash"] == "0123456789ab"
    assert metrics.eval_trend([]) is None and metrics.eval_trend(results, until=t(1)) is None


# ---------- 汇总 ----------

def test_nothing_to_count_gives_null_with_reasons_not_zero():
    data = metrics.summarize([], {}, {}, LANES, [])
    for key in ("cr_bounce", "test_disputes", "flow_times", "lane_changes", "outcomes", "ai_config_evals"):
        assert data[key] is None and data["missing"][key]
    assert data["see_also"] == {"sessions_and_cost": "aipm stats --json", "availability_and_incidents": "aipm health report --json"}


# ---------- 命令 ----------

def test_the_command_on_a_real_flow(started, monkeypatch):
    before = (git(started.root, "rev-list", "--count", "refs/heads/aipm-state"), git(started.root, "status", "--porcelain"))
    code, out = started.run("metrics", "--json")
    assert code == 0, out
    data = json.loads(out)
    assert set(data) == {"since", "until", "cr_bounce", "test_disputes", "flow_times", "lane_changes", "outcomes", "ai_config_evals",
                         "missing", "see_also"}
    stages = [(r["lane"], r["stage"]) for r in data["flow_times"]]
    assert stages == [("feature", "plan"), ("feature", "design"), ("feature", "architect")]
    assert data["cr_bounce"]["changes"] == 1 and data["cr_bounce"]["by_stage"]["design"]["rate"] == 0.0
    assert data["lane_changes"] == {"changes_seen": 1, "upgrades": 0, "downgrades": 0, "by_pair": []}
    assert data["test_disputes"] is None and set(data["missing"]) == {"test_disputes", "outcomes", "ai_config_evals"}
    code, text = started.run("metrics")
    assert code == 0 and "feature / plan：1 段" in text and "aipm stats --json" in text
    assert (git(started.root, "rev-list", "--count", "refs/heads/aipm-state"), git(started.root, "status", "--porcelain")) == before
    future = json.loads(started.run("metrics", "--json", "--since", "2099-01-01")[1])
    assert future["since"] == "2099-01-01T00:00:00Z" and future["flow_times"] is None and future["cr_bounce"] is None
    started.as_role(monkeypatch, "dev")
    assert started.run("metrics", "--json")[0] == 0  # 只读：agent 也能运行
    started.as_role(monkeypatch, None)
    ok(started, "dev", "aipm metrics --json --since 2026-01-01")


def test_eval_results_on_this_machine_are_read(ws):
    folder = ws.root / ".aipm" / "evals"
    folder.mkdir(parents=True)
    result = {"at": t(3), "smoke": False, "pass_rate": 1.0, "min_pass_rate": 0.8, "passed": True, "regressions": [], "tasks": {"a": {}}}
    (folder / "2026-01-03T000000Z.json").write_text(json.dumps(result), encoding="utf-8")
    (folder / "latest.json").write_text(json.dumps(result), encoding="utf-8")
    data = metrics.gather(Project(ws.root))
    assert [r["at"] for r in data["ai_config_evals"]] == [t(3)]  # latest.json 是同一份，不重复算


def test_bad_time_ranges_are_refused(ws):
    code, out = ws.run("metrics", "--since", "上个月")
    assert code == 2 and "2026-01-31T00:00:00Z" in out
    code, out = ws.run("metrics", "--since", "2026-02-01", "--until", "2026-01-01")
    assert code == 2 and "要早于" in out
