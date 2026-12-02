"""测试的偶发失败（审查报告 C6）：失败时在同一个提交上重跑，区分稳定失败和偶发失败；偶发的按归属处理、每次都记下来。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from aipm import agents, gates, history
from aipm.repo import Project
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, TEST_COMMAND, commit_file, dev, started  # noqa: F401
from test_dispatch import dispatch, done, merge_round, use_agents
from test_evidence import REPORT, TS_FILE, checked, finish  # noqa: F401
from test_incident import FIX, GOOD_REPRO, followup, incident_and_rollback, merge, outage, scope_and_work, status_of  # noqa: F401

SUITE = Path(__file__).with_name("fake_suite.py")
OLD = "tests/unit/legacy/test_old.py::test_old_behaviour"         # 以前就有的测试：这次变更没有动过它的文件
MINE = f"{TS_FILE}::test_ts01_redirect"                          # 这次变更登记的 TS-01（T-02，test 写的）


def script(ws, *runs: dict) -> Path:
    """把测试命令换成按剧本给结果的假命令。每一项是一次运行：{用例: passed | failed}，report=False 时不写逐用例结果。"""
    plan = ws.root / ".aipm" / "suite.json"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(json.dumps([r if "cases" in r else {"cases": r} for r in runs]), encoding="utf-8")
    plan.with_suffix(".count").unlink(missing_ok=True)
    set_config(ws, f"test: {json.dumps(TEST_COMMAND)}", f"test: '\"{sys.executable}\" \"{SUITE}\" \"{plan}\"'")
    return plan


def runs_so_far(plan: Path) -> int:
    counter = plan.with_suffix(".count")
    return int(counter.read_text()) if counter.is_file() else 0


def work_done(ws, monkeypatch) -> None:
    ws.finish_all_work(monkeypatch)


ALL_PASS = {OLD: "passed", MINE: "passed"}


# ---------- 不变量 11：稳定失败永远不会被判成偶发；重跑次数和时间有上限 ----------

def test_a_test_that_always_fails_is_a_failure_after_bounded_reruns(started, monkeypatch):
    plan = script(started, {OLD: "passed", MINE: "failed"})
    work_done(started, monkeypatch)
    result = merge_round(started)
    assert result["handed_off"] and "已退回 dev 返工" in result["note"]  # 稳定失败照旧归 dev
    assert runs_so_far(plan) == 3  # 第一次 + flaky_tests.reruns（默认 2）
    s = started.status()
    assert "又重跑了 2 次，都失败，按稳定失败处理" in s["rework"]["dev"]["reasons"][0]
    assert "test_ts01_redirect" in s["rework"]["dev"]["reasons"][0] and "flaky" not in s  # 不算偶发，也没有偶发的记录


def test_reruns_stop_at_the_time_limit(started, monkeypatch):
    plan = script(started, {OLD: "passed", MINE: "failed"}, ALL_PASS)
    set_config(started, "  max_seconds: 900", "  max_seconds: 0")
    work_done(started, monkeypatch)
    merge_round(started)
    assert runs_so_far(plan) == 1  # 时间用完了：不重跑，按第一次的结果判定（失败）
    assert started.status()["rework"]["dev"]["kind"] == "tests"


def test_without_reruns_one_run_decides(started, monkeypatch):
    plan = script(started, {OLD: "failed", MINE: "passed"}, ALL_PASS)
    set_config(started, "  reruns: 2 ", "  reruns: 0 ")
    work_done(started, monkeypatch)
    merge_round(started)
    assert runs_so_far(plan) == 1 and started.status()["rework"]["dev"]["kind"] == "tests"


# ---------- 不变量 12、13(b)：以前就有的测试偶发：不退回，记下来，发提醒，变更照常走 ----------

def test_an_old_flaky_test_is_recorded_and_let_through(started, monkeypatch):
    plan = script(started, {OLD: "failed", MINE: "passed"}, ALL_PASS)
    work_done(started, monkeypatch)
    result = merge_round(started)
    assert result["ok"] is True, result["note"]
    # 第一次合并的闸门运行：失败一次、重跑通过（偶发，放过）；独立的代码审查之后再过一次闸门（新的进程，不复用）：通过
    assert runs_so_far(plan) == 3
    s = started.status()
    assert s["stage"] == "deploy" and "rework" not in s  # 不退回 dev，变更照常继续
    [f] = s["flaky"]
    assert (f["gate"], f["test"], f["file"], f["failed"], f["passed"], f["own"], f["verdict"]) == \
        ("V2", "tests.unit.legacy.test_old::test_old_behaviour", "tests/unit/legacy/test_old.py", 1, 1, False, "let_through")
    assert f["commit"] and f["signal"]
    signal = yaml.safe_load((started.state / "signals" / f"{f['signal']}.yaml").read_text(encoding="utf-8"))
    assert signal["type"] == "reminder" and signal["summary"].startswith("[偶发] tests.unit.legacy.test_old::test_old_behaviour ")
    rows = [e for e in history.read(Project(started.root)) if e["type"] == "flaky"]
    assert [(e["test"], e["verdict"], e["failed"], e["passed"]) for e in rows] == [(f["test"], "let_through", 1, 1)]
    assert "偶发失败：" in started.run("status")[1] and "放过（以前就有的测试）" in started.run("status")[1]
    data = agents.stats(Project(started.root))
    assert data["flaky"] == 1 and any("偶发失败" in a for a in data["attention"])
    assert "偶发失败的判定 1 次" in started.run("stats")[1]


def test_looking_at_the_gates_does_not_record_anything(started, monkeypatch):
    script(started, {OLD: "failed", MINE: "passed"}, ALL_PASS)
    work_done(started, monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    assert started.check()["V2"]["status"] == "pass"  # aipm check 只看不记
    assert "flaky" not in started.status() and not list((started.state / "signals").glob("SIG-*.yaml"))


# ---------- 13(c)：同一个测试偶发的次数超过上限，不再放过 ----------

def test_an_old_test_that_keeps_flaking_is_no_longer_let_through(started, monkeypatch):
    set_config(started, "  max_per_test: 2", "  max_per_test: 1")
    plan = script(started, {OLD: "failed", MINE: "passed"}, ALL_PASS)
    work_done(started, monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    change = Project(started.root).change(CHG)
    with history.gate_purpose("submit"):  # 引擎据以行动的一次运行：第一次偶发，放过
        first = next(r for r in gates.run(change, "develop") if r.id == "V2")
    assert first.status == "pass"
    plan.with_suffix(".count").unlink()
    result = merge_round(started)  # 第二次偶发：超过上限，交给人，不退回 dev
    assert result["paused"] is True and "rework" not in started.status()
    s = started.status()
    assert s["state"] == "blocked" and s["paused"]["gate"] == "V2" and "超过 flaky_tests.max_per_test" in s["paused"]["quote"]
    assert [f["verdict"] for f in s["flaky"]] == ["let_through", "handed_over"]
    # 只发了一条偶发的提醒（同一个测试已有没处理的提醒时不再另发）和一条暂停的提醒
    kinds = [yaml.safe_load(p.read_text(encoding="utf-8"))["summary"][:4] for p in sorted((started.state / "signals").glob("SIG-*.yaml"))]
    assert kinds.count("[偶发]") == 1 and len(kinds) == 2


# ---------- 13(a)：这次变更自己的测试偶发：回到写它的角色，不放过 ----------

def test_a_flaky_test_written_by_this_change_goes_back_to_its_writer(started, monkeypatch):
    script(started, {OLD: "passed", MINE: "failed"}, ALL_PASS)
    work_done(started, monkeypatch)
    result = merge_round(started)
    assert result["handed_off"] is True and "已退回 test 返工" in result["note"]
    s = started.status()
    assert s["stage"] == "develop" and list(s["rework"]) == ["test"]  # 不是 dev 的事
    assert s["rework"]["test"]["kind"] == "flaky" and "这是这次变更自己新写或改过的测试" in s["rework"]["test"]["reasons"][0]
    # 记录用登记的测试的唯一编号（审查报告 G3），用例另记
    assert [(f["test"], f["case"], f["own"], f["verdict"]) for f in s["flaky"]] == [
        ("CHG-0001:TS-01", "tests.unit.onboarding.redirect.test::test_ts01_redirect", True, "sent_back")]
    [job] = dispatch(started, "--dry-run")[0]["jobs"]
    assert job["role"] == "test" and any("找出不稳定的原因" in d for d in job["details"])


def test_a_flaky_failure_nobody_can_name_goes_to_a_human(started, monkeypatch):
    """测试命令没有写出逐用例的结果：分不清是哪个测试，不能悄悄放过，也不能退回谁。"""
    script(started, {"cases": {OLD: "failed"}, "report": False}, {"cases": ALL_PASS, "report": False})
    work_done(started, monkeypatch)
    result = merge_round(started)
    assert result["paused"] is True
    s = started.status()
    assert s["paused"]["gate"] == "V2" and "分不清是哪个测试" in s["paused"]["quote"]
    assert [(f["test"], f["own"], f["verdict"]) for f in s["flaky"]] == [("*", None, "handed_over")]


def test_at_deploy_a_flaky_old_test_is_let_through_and_anything_else_goes_to_a_human(started, monkeypatch):
    plan = script(started, ALL_PASS)
    work_done(started, monkeypatch)
    assert merge_round(started)["ok"] is True and started.status()["stage"] == "deploy"
    from test_deploy import write_release_plan
    write_release_plan(started)
    started.commit_all("发布方案")
    plan.write_text(json.dumps([{"cases": {OLD: "passed", MINE: "failed"}}, {"cases": ALL_PASS}]), encoding="utf-8")
    plan.with_suffix(".count").unlink()
    use_agents(started, {})
    [job] = dispatch(started, "--change", CHG)[0]["jobs"]
    assert job["action"] == "hand_over"  # deploy 阶段没有写测试的角色：这次的测试偶发也交给人，不启动 releaser
    s = started.status()
    assert s["state"] == "blocked" and s["paused"]["gate"] == "R1" and s["flaky"][-1]["verdict"] == "handed_over"


# ---------- 不变量 14：重跑不影响“必须失败”的判定 ----------

def test_a_test_that_flickers_on_the_old_code_is_not_evidence(checked, monkeypatch):
    """改动之前应当失败：每次都失败才算。时过时不过的不算证据，也不说成“没验证到”，退回写它的角色。"""
    finish(checked, monkeypatch, "test_ts01_redirect seq=PFPF\n")  # 当前代码上通过；改动之前的三次：失败、通过、失败
    result = merge_round(checked)
    assert result["handed_off"] is True and "已退回 test 返工" in result["note"]
    s = checked.status()
    reason = s["rework"]["test"]["reasons"][0]
    assert reason.startswith("TS-01：在没有这次改动的代码上时过时不过") and "失败 2 次、通过 1 次" in reason
    assert "也全部通过" not in reason and s["rework"]["test"]["kind"] == "flaky"
    assert [(f["gate"], f["where"], f["verdict"]) for f in s["flaky"]] == [("V7", "改动之前的代码", "sent_back")]


def test_a_test_that_fails_every_time_on_the_old_code_is_evidence(checked, monkeypatch):
    # 两次合并的闸门运行（独立的代码审查之前一次、之后一次，审查报告 C1）：每次都是当前代码上通过、改动之前三次都失败
    finish(checked, monkeypatch, "test_ts01_redirect seq=PFFFPFFF\n")
    assert merge_round(checked)["ok"] is True and checked.status()["stage"] == "deploy"


def test_a_test_that_passes_every_time_on_the_old_code_verifies_nothing(checked, monkeypatch):
    finish(checked, monkeypatch, "test_ts01_redirect seq=P\n")
    merge_round(checked)
    reason = checked.status()["rework"]["test"]["reasons"][0]
    assert "也全部通过" in reason and "运行了 3 次" in reason and "时过时不过" not in reason


def test_a_registered_test_that_flickers_on_the_current_code_is_not_let_through(checked, monkeypatch):
    """测试命令（V2）通过了，登记的测试单独运行时却时过时不过：这次变更自己的测试，退回写它的角色。"""
    finish(checked, monkeypatch, "test_ts01_redirect seq=FP\n")
    merge_round(checked)
    s = checked.status()
    assert s["stage"] == "develop" and s["rework"]["test"]["kind"] == "flaky"
    assert "在当前代码上时过时不过" in s["rework"]["test"]["reasons"][0]


def test_a_reproduction_that_flickers_on_the_bad_commit_is_neither_reproduced_nor_not(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    # V7：当前代码上通过一次、改动之前失败三次；V9：修复之后通过一次，出问题的提交上失败、通过、失败
    scope_and_work(ws, monkeypatch, repro="test_ts01_repro seq=PFFFPFPF\n")
    result = merge(ws)
    assert result["handed_off"] is True and "已退回 test 返工" in result["note"]
    s = status_of(ws, FIX)
    reason = s["rework"]["test"]["reasons"][0]
    assert "在出问题的提交" in reason and "时过时不过" in reason and "没有复现故障" not in reason
    assert s["rework"]["test"]["kind"] == "reproduce"  # 按复现记次数
    assert [(f["gate"], f["where"]) for f in s["flaky"]] == [("V9", "出问题的提交")]
    assert followup(ws)["outcome"] == "pending"  # 还没用完次数：不是“复现不了”


def test_release_checks_are_not_rerun(deploying):
    """发布后检查有自己的阈值，失败照旧：执行一次，失败立即回滚，不按偶发重跑。"""
    from test_release import fail, log, release
    release(deploying)
    fail(deploying, "health")
    assert deploying.run("deploy", "run", "--by", "alice")[0] == 1
    assert log(deploying) == ["deployed", "rolled-back"]
    assert [r["action"] for r in deploying.status()["releases"]] == ["deploy", "verify", "rollback"]


def test_health_probes_are_not_rerun(outage):
    """健康探测有自己的阈值（连续失败几次才算事故）：每次 aipm health check 只探测一次，不按偶发重跑。"""
    ws = outage
    from aipm import health
    (ws.root / ".aipm" / "still-broken").write_text("x", encoding="utf-8")
    before = len(health.probes(Project(ws.root)))
    assert ws.run("health", "check")[0] == 1
    assert len(health.probes(Project(ws.root))) == before + 1
