"""闸门 V7：登记的测试是不是真的存在、通过了、并且验证到了这次改动。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from aipm import evidence
from aipm.repo import Project
from conftest import PLAN_BODY, TRACE_AC, TRACE_REST  # noqa: F401
from test_deploy import set_config
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_dispatch import dispatch, done, merge_round

TS_FILE = "tests/unit/onboarding/redirect.test.ts"  # TS-01 登记的文件
REAL = "test_ts01_redirect src/onboarding/impl.txt\n"  # 依赖这次的实现：改动之前会失败
REPORT = f'"{sys.executable}" "{Path(__file__).with_name("fake_report.py")}" {{report}} {{tests}}'


@pytest.fixture
def checked(started):
    """打开 V7：配置了能输出逐用例结果的测试命令。"""
    set_config(started, '  test_report: ""', f"  test_report: '{REPORT}'")
    set_config(started, "  skip: true", "  skip: false")
    return started


def finish(ws, monkeypatch, test_file: str) -> None:
    """dev 和 test 各自完成任务。test_file 是 TS-01 那个测试文件的内容。"""
    commit_file(ws.wt("dev"), "src/onboarding/impl.txt", "T-01 实现引导页")
    commit_file(ws.wt("test"), "tests/unit/onboarding/case.txt", "T-02 跳转逻辑单测")
    commit_file(ws.wt("test"), TS_FILE, "T-02 跳转逻辑单测", test_file)
    done(ws, monkeypatch, "dev", "T-01")
    done(ws, monkeypatch, "test", "T-02")


def v7(ws) -> tuple[str, str]:
    status, messages = evidence.check(Project(ws.root).change(CHG))
    return status, "\n".join(messages)


def test_a_test_that_exercises_the_change_passes_and_is_recorded(checked, monkeypatch):
    finish(checked, monkeypatch, REAL)
    assert merge_round(checked)["ok"] is True
    s = checked.status()
    assert s["stage"] == "deploy" and s["tests"]["TS-01"]["status"] == "passing"


@pytest.mark.parametrize("test_file, expected", [
    ("test_placeholder -\n", "没有名字带 TS-01 的用例"),                        # 整个文件被换成占位
    ("test_ts01_redirect -\n", "在没有这次改动的代码上也全部通过"),             # 名字还在，断言恒真
    ("skip test_ts01_redirect src/onboarding/impl.txt\n", "用例被跳过了"),
    (None, "没有名字带 TS-01 的用例"),                                         # 登记了，文件根本没写
])
def test_tests_that_verify_nothing_are_caught(checked, monkeypatch, test_file, expected):
    finish(checked, monkeypatch, test_file or REAL)
    if test_file is None:
        commit_file(checked.wt("test"), "tests/unit/onboarding/other.txt", "T-02 改了主意")
        (checked.wt("test") / TS_FILE).unlink()
        commit_file(checked.wt("test"), "tests/unit/onboarding/other.txt", "T-02 删掉登记的测试文件", "y\n")
    assert checked.run("develop", "merge")[0] == 0
    assert checked.check()["V2"]["status"] == "pass"  # 测试命令的退出码看不出问题
    status, said = v7(checked)
    assert status == "fail" and expected in said and said.startswith("TS-01：")


def test_hollow_test_is_sent_back_to_whoever_wrote_it(checked, monkeypatch):
    finish(checked, monkeypatch, "test_placeholder -\n")
    result = merge_round(checked)
    assert result["ok"] is False and result["handed_off"] is True and "已退回 test 返工" in result["note"]
    s = checked.status()
    assert (s["stage"], s["tasks"]["T-01"]["status"], s["tasks"]["T-02"]["status"]) == ("develop", "done", "pending")
    assert s["rework"]["test"]["kind"] == "evidence" and "dev" not in s["rework"]
    assert not (checked.wt("test") / "src/onboarding/impl.txt").exists()  # test 的工作区里仍然没有实现
    [job] = dispatch(checked, "--dry-run")[0]["jobs"]
    assert job["role"] == "test" and any("没有名字带 TS-01 的用例" in d for d in job["details"])
    assert any("断言要能区分改动前后" in d for d in job["details"])

    commit_file(checked.wt("test"), TS_FILE, "T-02 写出真正的断言", REAL)
    done(checked, monkeypatch, "test", "T-02")
    assert merge_round(checked)["ok"] is True and checked.status()["tests"]["TS-01"]["status"] == "passing"


def test_removing_a_merged_commit_is_sent_back_with_the_way_to_recover(checked, monkeypatch):
    finish(checked, monkeypatch, "test_ts01_redirect -\n")  # 断言恒真
    assert merge_round(checked)["handed_off"] is True  # V7 退回 test。这时它的提交已经合并进变更分支
    [job] = dispatch(checked, "--dry-run")[0]["jobs"]
    assert any(f"核对的是变更分支 {checked.status()['branch']} 上合并后的测试文件" in d for d in job["details"])
    assert any("不要 reset、rebase 或 amend 已有的提交" in d for d in job["details"])

    # test 没有补一个新提交，而是把已经合并的那个提交从历史里拿掉，重写了一个
    wt = checked.wt("test")
    merged = git(wt, "rev-parse", "HEAD")
    git(wt, "reset", "-q", "--hard", "HEAD~1")
    commit_file(wt, TS_FILE, "T-02 写出真正的断言", REAL)
    done(checked, monkeypatch, "test", "T-02")
    before = git(checked.work, "rev-parse", "HEAD")
    result = merge_round(checked)
    assert result["ok"] is False and result["handed_off"] is True and "已退回 test 返工" in result["note"]
    assert f"不再包含已经合并进变更分支的提交 {merged[:10]}" in result["note"]
    assert git(checked.work, "rev-parse", "HEAD") == before  # 没有去合并：不会冲突，也不会悄悄留下旧内容
    s = checked.status()
    assert (s["rework"]["test"]["kind"], s["tasks"]["T-02"]["status"]) == ("merge", "pending")
    [job] = dispatch(checked, "--dry-run")[0]["jobs"]
    assert job["role"] == "test" and any(f"git reset --hard {merged[:10]}" in d for d in job["details"])

    # 照说明恢复：分支回到已合并的提交上，修改作为一个新的提交
    mine = git(wt, "rev-parse", "HEAD")
    git(wt, "reset", "-q", "--hard", merged)
    git(wt, "checkout", mine, "--", TS_FILE)
    git(wt, "commit", "-q", "-m", "T-02 写出真正的断言")
    done(checked, monkeypatch, "test", "T-02")
    assert merge_round(checked)["ok"] is True and checked.status()["tests"]["TS-01"]["status"] == "passing"
    assert (checked.work / TS_FILE).read_text(encoding="utf-8") == REAL


def test_guard_tests_are_expected_to_pass_before_the_change(checked, monkeypatch):
    finish(checked, monkeypatch, "test_ts01_redirect -\n")
    assert checked.run("develop", "merge")[0] == 0
    rest = {**TRACE_REST, "tests": [{**TRACE_REST["tests"][0], "baseline": "pass"}]}
    checked.write_trace(**rest)  # 登记为保护已有行为：改动前后都该通过
    assert v7(checked)[0] == "pass"

    # 反过来：登记为保护已有行为，却只有在这次改动之后才通过
    commit_file(checked.work, TS_FILE, "T-02 改断言", REAL)
    status, said = v7(checked)
    assert status == "fail" and "登记为保护已有行为（baseline: pass），但在改动之前的代码上没有通过" in said

    # 没有登记时，只验证不变约束的测试默认就是保护已有行为
    checked.write_trace(**TRACE_REST, acceptance_criteria=[{**TRACE_AC[0], "invariant": True}])
    assert "登记为保护已有行为" in v7(checked)[1]


def test_failing_and_unconfigured_cases(checked, monkeypatch):
    finish(checked, monkeypatch, REAL + "test_ts01_extra src/onboarding/missing.txt\n")
    assert checked.run("develop", "merge")[0] == 0
    assert v7(checked) == ("skip", "有用例没有通过（见 V2）。通过之后再核对")  # 失败的用例归 V2 管

    set_config(checked, f"  test_report: '{REPORT}'", '  test_report: ""')
    status, said = v7(checked)
    assert status == "fail" and "commands.test_report" in said and "test_evidence.skip" in said
    set_config(checked, "  skip: false", "  skip: true")
    assert v7(checked)[0] == "skip"


def test_new_behaviour_needs_a_test_that_fails_before_the_change(ws):
    ws.to_architect_filled()
    assert ws.check()["A1"]["status"] == "pass"
    ws.write_trace(tests=[{**TRACE_REST["tests"][0], "baseline": "pass"}])
    assert "只被保护已有行为的测试（baseline: pass）验证的验收标准：AC-1" in "\n".join(ws.check()["A1"]["messages"])
    ws.write_trace(acceptance_criteria=[{**TRACE_AC[0], "invariant": True}])  # 不变约束不要求
    assert ws.check()["A1"]["status"] == "pass"


@pytest.mark.parametrize("name, matches", [
    ("tests.unit.test_slugify::test_ts01_basic_rules", True), ("suite::TS-01 基本规则", True), ("pkg::TestTS01Basic", True),
    ("suite::ts_1 rules", True), ("tests.unit.test_x::test_ts010_other", False), ("tests.unit.test_x::test_results1", False),
    ("tests.unit.test_x::test_ts02_other", False),
])
def test_case_names_carry_the_test_id(name, matches):
    assert bool(evidence.case_pattern("TS-01").search(name)) is matches


# ---------- V8：以前的变更交付的测试 ----------

OLD_FILE = "tests/unit/onboarding/old.test.ts"  # 以前的变更 CHG-0000 登记的测试所在的文件，在这次变更的任务范围里
OLD = "test_ts01_old_behaviour -\n"


def earlier_change(ws, state: str = "done") -> None:
    """一个已经交付的变更 CHG-0000：登记过 TS-01，离开 develop 时核对通过，随发布进了主干，工作区早已清理。

    这次的变更在它发布之后才进入 develop：基线里有它的文档和测试文件，各角色的工作区也从这个基线开始。"""
    trace = {"change_id": "CHG-0000", "tests": [{"id": "TS-01", "kind": "unit", "verifies": ["AC-1"], "task": "T-02", "path": OLD_FILE}]}
    commit_file(ws.root, "changes/CHG-0000/trace.yaml", "CHG-0000 的追溯链", yaml.safe_dump(trace))  # 主检出停在主干上
    commit_file(ws.root, OLD_FILE, "CHG-0000 的测试", OLD)
    (ws.state / "changes" / "CHG-0000").mkdir(parents=True)
    (ws.state / "changes" / "CHG-0000" / "status.yaml").write_text(yaml.safe_dump(
        {"change_id": "CHG-0000", "branch": "chg/CHG-0000", "stage": "deploy", "state": state,
         "tests": {"TS-01": {"status": "passing"}}}), encoding="utf-8")
    git(ws.work, "merge", "-q", "main")
    base = git(ws.work, "rev-parse", "HEAD")
    for role in ("dev", "test"):
        git(ws.wt(role), "reset", "-q", "--hard", base)
    with Project(ws.root).change(CHG).locked_status() as status:
        status["baseline_commit"] = status["origin_commit"] = base  # 这一轮的基准和起点（02-engine.md 第 6 节）都在它发布之后
    assert not (ws.root / ".aipm" / "worktrees" / "CHG-0000").exists()  # 它的文档只能从主干上读


def v8(ws) -> tuple[str, str]:
    status, messages = evidence.check_delivered(Project(ws.root).change(CHG))
    return status, "\n".join(messages)


@pytest.mark.legacy_record  # CHG-0000 是直接写进状态目录的旧变更，没有流转记录
def test_hollowed_earlier_test_is_sent_back_to_the_role_that_owns_the_file(checked, monkeypatch):
    earlier_change(checked)
    commit_file(checked.wt("test"), OLD_FILE, "T-02 顺手整理旧测试", "test_placeholder -\n")  # 旧测试被掏空
    finish(checked, monkeypatch, REAL)
    result = merge_round(checked)
    assert result["ok"] is False and result["handed_off"] is True and "已退回 test 返工" in result["note"]
    assert "V8" in result["note"] and "CHG-0000 的 TS-01 的用例不见了" in result["note"]
    s = checked.status()
    assert (s["state"], s["rework"]["test"]["kind"], s["tasks"]["T-01"]["status"]) == ("in_progress", "evidence", "done")
    [job] = dispatch(checked, "--dry-run")[0]["jobs"]
    assert job["role"] == "test" and any(d.startswith(OLD_FILE) and "旧测试不能丢" in d for d in job["details"])

    commit_file(checked.wt("test"), OLD_FILE, "T-02 把旧测试放回去", OLD)
    done(checked, monkeypatch, "test", "T-02")
    assert merge_round(checked)["ok"] is True
    assert "已逐个核对" in v8(checked)[1]


@pytest.mark.legacy_record  # CHG-0000 是直接写进状态目录的旧变更，没有流转记录
def test_earlier_tests_may_change_or_be_replaced_but_not_vanish(checked, monkeypatch):
    earlier_change(checked)
    finish(checked, monkeypatch, REAL)
    assert checked.run("develop", "merge")[0] == 0
    assert v8(checked)[0] == "pass"  # 读到了已关闭的 CHG-0000 登记的测试，文件还在
    (checked.work / OLD_FILE).unlink()
    status, said = v8(checked)
    assert status == "fail" and said.startswith(OLD_FILE) and "文件不存在了" in said  # 整个文件没了

    # 这次变更没动过的旧测试文件不用重跑：丢不了
    (checked.work / OLD_FILE).write_text("test_placeholder -\n", encoding="utf-8")
    assert v8(checked)[0] == "pass" and "动过其中 0 个" in v8(checked)[1]

    # 新测试声明取代了旧测试：之后不再要求旧的存在
    (checked.work / OLD_FILE).unlink()
    tests = [{**TRACE_REST["tests"][0], "replaces": ["CHG-0000:TS-01"]}]
    checked.write_trace(**{**TRACE_REST, "tests": tests})
    assert v8(checked)[0] == "pass" and checked.check()["G0"]["status"] == "pass"


@pytest.mark.legacy_record  # CHG-0000 是直接写进状态目录的旧变更，没有流转记录
def test_cancelled_changes_and_unverified_tests_are_not_protected(checked, monkeypatch):
    earlier_change(checked, state="cancelled")
    finish(checked, monkeypatch, REAL)
    assert checked.run("develop", "merge")[0] == 0
    assert v8(checked) == ("pass", "以前的变更没有登记过测试")
