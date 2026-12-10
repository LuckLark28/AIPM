"""登记的测试在整个项目的历史里唯一地指出来（审查报告 G3，02-engine.md 23.4）。

测试编号在每个变更里都从 TS-01 开始。只按编号认用例时，同一个文件里两个变更的 TS-01 会混在一起：
新变更删掉了旧的用例、自己的用例顶上，V8 照样通过；新测试拿旧的用例当证据，V7、变异检查照样通过。
这里每一种都试一遍，并核对旧写法（只有编号、文件里没有歧义）照样认得。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from aipm import evidence, flaky
from aipm.evidence import Matcher, Registered
from aipm.repo import Project
from conftest import TRACE_REST
from test_deploy import set_config
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_dispatch import done
from test_evidence import REPORT, TS_FILE, checked, v7, v8  # noqa: F401
from test_mutation import MUTATION

IMPL = "src/onboarding/impl.txt"
OLD_CASE = "test_ts01_old_behaviour -\n"            # 以前的变更 CHG-0000 的 TS-01，就在这次变更的 TS-01 的文件里
NEW_TAGGED = f"test_chg0001_ts01_redirect {IMPL}\n"  # 这次变更的 TS-01，用例名带唯一编号
NEW_BARE = f"test_ts01_redirect {IMPL}\n"            # 这次变更的 TS-01，只有编号


def earlier_in_same_file(ws) -> None:
    """已经交付的 CHG-0000 在 TS_FILE 里登记过 TS-01（用例只有编号，旧写法）。这次的变更在它之后进入 develop。"""
    trace = {"change_id": "CHG-0000", "tests": [{"id": "TS-01", "kind": "unit", "verifies": ["AC-1"], "task": "T-02", "path": TS_FILE}]}
    commit_file(ws.root, "changes/CHG-0000/trace.yaml", "CHG-0000 的追溯链", yaml.safe_dump(trace))
    commit_file(ws.root, TS_FILE, "CHG-0000 的测试", OLD_CASE)
    (ws.state / "changes" / "CHG-0000").mkdir(parents=True)
    (ws.state / "changes" / "CHG-0000" / "status.yaml").write_text(yaml.safe_dump(
        {"change_id": "CHG-0000", "branch": "chg/CHG-0000", "stage": "deploy", "state": "done",
         "tests": {"TS-01": {"status": "passing"}}}), encoding="utf-8")
    git(ws.work, "merge", "-q", "main")
    base = git(ws.work, "rev-parse", "HEAD")
    for role in ("dev", "test"):
        git(ws.wt(role), "reset", "-q", "--hard", base)
    with Project(ws.root).change(CHG).locked_status() as status:
        status["baseline_commit"] = status["origin_commit"] = base  # 这一轮的基准和起点（02-engine.md 第 6 节）都在它发布之后


def finish_with(ws, monkeypatch, content: str) -> None:
    commit_file(ws.wt("dev"), IMPL, "T-01 实现引导页")
    commit_file(ws.wt("test"), "tests/unit/onboarding/case.txt", "T-02 跳转逻辑单测")
    commit_file(ws.wt("test"), TS_FILE, "T-02 跳转逻辑单测", content)
    done(ws, monkeypatch, "dev", "T-01")
    done(ws, monkeypatch, "test", "T-02")
    assert ws.run("develop", "merge")[0] == 0


# ---------- 匹配的规则 ----------

OLD = Registered("CHG-0000", "TS-01", "tests/a.py")
NEW = Registered("CHG-0007", "TS-01", "tests/a.py")
LISTED = Registered("CHG-0007", "TS-02", "tests/b.py", ("test_header_is_echoed",))


def owners_of(keys, key, registered=(OLD, NEW, LISTED), run_paths=("tests/a.py", "tests/b.py")):
    owned, contested = Matcher(list(registered), keys, {}, run_paths).owners(key)
    return [r.qid for r in owned], [r.qid for r in contested]


def test_a_unique_tag_names_exactly_one_test():
    keys = ["tests.a::test_chg0007_ts01_x", "tests.a::test_ts01_old"]
    assert owners_of(keys, "tests.a::test_chg0007_ts01_x") == (["CHG-0007:TS-01"], [])
    assert owners_of(keys, "suite::CHG-0007:TS-01 echoes the header") == (["CHG-0007:TS-01"], [])
    assert owners_of(keys, "tests.a::test_chg7_ts1_short") == (["CHG-0007:TS-01"], [])
    # 用了唯一编号的测试不再按只有编号的写法认：只有编号的用例归同一个文件里另一个 TS-01
    assert owners_of(keys, "tests.a::test_ts01_old") == (["CHG-0000:TS-01"], [])
    assert owners_of(keys, "tests.a::test_chg0009_ts01_y") == ([], [])  # 别的变更的编号：不是这里任何一个登记的测试


def test_a_bare_number_shared_by_two_tests_in_one_file_is_ambiguous():
    assert owners_of(["tests.a::test_ts01_x"], "tests.a::test_ts01_x") == ([], ["CHG-0000:TS-01", "CHG-0007:TS-01"])
    # 文件里只有一个 TS-01（旧写法的常态）：照旧认得
    assert owners_of(["tests.a::test_ts01_x"], "tests.a::test_ts01_x", registered=(OLD,)) == (["CHG-0000:TS-01"], [])


def test_cases_listed_in_the_trace_are_matched_by_name_and_file():
    keys = ["tests.b::test_header_is_echoed", "tests.a::test_header_is_echoed"]
    assert owners_of(keys, "tests.b::test_header_is_echoed") == (["CHG-0007:TS-02"], [])
    assert owners_of(keys, "tests.a::test_header_is_echoed") == ([], [])  # 同名的用例在别的文件里：不算
    # 认不出文件、这次又运行了几个文件时，写全 classname::name 才算
    full = Registered("CHG-0007", "TS-02", "tests/b.py", ("pkg.Suite::test_header_is_echoed",))
    assert owners_of(["pkg.Suite::test_header_is_echoed"], "pkg.Suite::test_header_is_echoed", registered=(full,)) == (["CHG-0007:TS-02"], [])


def test_the_file_comes_from_the_report_when_it_says_so():
    m = Matcher([OLD, Registered("CHG-0007", "TS-01", "tests/c.py")], ["x::test_ts01_x"], {"x::test_ts01_x": "./tests/c.py"},
                ["tests/a.py", "tests/c.py"])
    assert [r.qid for r in m.owners("x::test_ts01_x")[0]] == ["CHG-0007:TS-01"]


# ---------- 逐用例结果的格式：JUnit XML，或约定的 JSON ----------

def test_a_framework_without_junit_can_report_cases_as_json():
    cases = evidence.parse_report(json.dumps({"format": "aipm-cases/1", "cases": [
        {"file": "pkg/x_test.go", "classname": "pkg", "name": "TestA", "status": "pass"},
        {"file": "pkg/x_test.go", "name": "TestB", "status": "error"},
        {"file": "pkg/x_test.go", "name": "TestC", "status": "skipped"}]}))
    assert dict(cases) == {"pkg::TestA": "passed", "pkg/x_test.go::TestB": "failed", "pkg/x_test.go::TestC": "skipped"}
    assert cases.files["pkg::TestA"] == "pkg/x_test.go"
    # 写错了的不认（不当成“没有这个用例”）：格式名不对、状态认不出、少了名字
    assert evidence.parse_report(json.dumps({"format": "other", "cases": []})) is None
    assert evidence.parse_report(json.dumps({"format": "aipm-cases/1", "cases": [{"name": "A", "status": "green"}]})) is None
    assert evidence.parse_report(json.dumps({"format": "aipm-cases/1", "cases": [{"status": "passed"}]})) is None
    assert evidence.parse_report("退出码 0") is None


JSON_REPORT = r'''
import json, sys
from pathlib import Path
report, *tests = sys.argv[1:]
cases = []
for test in tests:
    for line in (Path(test).read_text().splitlines() if Path(test).is_file() else []):
        if line.split():
            name, needs = line.split()[:2]
            ok = needs == "-" or Path(needs).exists()
            cases.append({"file": test, "name": name, "status": "passed" if ok else "failed"})
Path(report).write_text(json.dumps({"format": "aipm-cases/1", "cases": cases}))
sys.exit(0 if all(c["status"] == "passed" for c in cases) else 1)
'''


def test_v7_judges_cases_from_the_json_report_not_the_exit_code(checked, monkeypatch):
    script = checked.root / ".aipm" / "json_report.py"
    script.parent.mkdir(exist_ok=True)
    script.write_text(JSON_REPORT, encoding="utf-8")
    set_config(checked, f"  test_report: '{REPORT}'", f"  test_report: '\"{sys.executable}\" \"{script}\" {{report}} {{tests}}'")
    finish_with(checked, monkeypatch, "test_chg0001_ts01_redirect src/onboarding/impl.txt\n")
    assert v7(checked)[0] == "pass"
    (checked.work / TS_FILE).write_text("test_placeholder -\n", encoding="utf-8")  # 退出码 0，可是没有它的用例
    status, said = v7(checked)
    assert status == "fail" and said.startswith("TS-01：")


# ---------- 同一个文件里两个变更的 TS-01 ----------

@pytest.mark.legacy_record  # CHG-0000 是直接写进状态目录的旧变更，没有流转记录
def test_an_earlier_test_replaced_by_a_new_case_with_the_same_number_is_caught(checked, monkeypatch):
    """新变更把以前交付的 TS-01 的用例删了、换上自己的 TS-01：只按编号认时 V8 以为旧测试还在。"""
    earlier_in_same_file(checked)
    finish_with(checked, monkeypatch, NEW_TAGGED)  # 旧的用例没了
    status, said = v8(checked)
    assert status == "fail" and "CHG-0000 的 TS-01 的用例不见了" in said
    assert v7(checked)[0] == "pass"  # 这次的 TS-01 有自己的用例，核对得上


@pytest.mark.legacy_record
def test_both_tests_in_one_file_pass_when_the_new_one_uses_the_unique_tag(checked, monkeypatch):
    earlier_in_same_file(checked)
    finish_with(checked, monkeypatch, OLD_CASE + NEW_TAGGED)
    assert v7(checked)[0] == "pass" and v8(checked)[0] == "pass"


@pytest.mark.legacy_record
def test_a_bare_number_next_to_an_earlier_test_with_the_same_number_is_sent_back(checked, monkeypatch):
    """两边都只写编号：认不出谁是谁，两个闸门都不放过，归写这个文件的 test（让它改用唯一编号）。"""
    earlier_in_same_file(checked)
    finish_with(checked, monkeypatch, OLD_CASE + NEW_BARE)
    status, said = v7(checked)
    assert status == "fail" and said.startswith("TS-01：") and "CHG-0000:TS-01" in said and "test_chg0001_ts01" in said
    status, said = v8(checked)
    assert status == "fail" and said.startswith(TS_FILE) and "认不出哪些用例是 CHG-0000:TS-01" in said


@pytest.mark.legacy_record
def test_the_new_test_cannot_borrow_the_earlier_case_as_its_evidence(checked, monkeypatch):
    """新的 TS-01 没写用例，文件里只有以前的 TS-01：只按编号认时它会拿旧用例当自己的证据。"""
    earlier_in_same_file(checked)
    finish_with(checked, monkeypatch, OLD_CASE + "test_placeholder -\n")
    status, said = v7(checked)
    assert status == "fail" and said.startswith("TS-01：")


@pytest.mark.legacy_record
def test_mutation_kills_by_an_earlier_test_do_not_count_for_the_new_one(checked, monkeypatch):
    """变异检查：发现变异体的是以前那个 TS-01 的用例，这次的 TS-01（断言恒真）不能沾光。"""
    set_config(checked, '  mutation: ""', f"  mutation: '{MUTATION}'")
    earlier_in_same_file(checked)
    finish_with(checked, monkeypatch, f"test_ts01_old_behaviour {IMPL}=x\nimport {IMPL}\ntest_chg0001_ts01_redirect -\n")
    status, said = v7(checked)
    assert status == "fail" and "TS-01：没有检验到行为" in said


# ---------- 偶发失败的记录 ----------

def test_flaky_records_use_the_unique_id(checked, monkeypatch):
    assert checked.run("new", "--title", "第二个变更", "--by", "alice")[0] == 0
    project = Project(checked.root)
    one, two = project.change(CHG), project.change("CHG-0002")
    finding = {"gate": "V7", "test": "CHG-0001:TS-01", "file": TS_FILE, "commit": None, "failed": 1, "passed": 1, "own": True,
               "verdict": "sent_back", "where": "变更的工作区"}
    flaky.record_findings(one, [finding])
    assert flaky.seen_before(project, "CHG-0001:TS-01") == 1
    assert flaky.seen_before(project, "CHG-0002:TS-01") == 0  # 编号相同、变更不同：不是同一个测试
    flaky.record_findings(two, [{**finding, "test": "x::test_ts01_a", "own": False, "verdict": "handed_over"}])  # 旧的记录只有用例
    assert flaky.seen_before(project, "CHG-0000:TS-01", case="x::test_ts01_a") == 1


# ---------- 旧写法照旧 ----------

def test_legacy_names_still_match_when_unambiguous(checked, monkeypatch):
    finish_with(checked, monkeypatch, NEW_BARE)
    assert v7(checked)[0] == "pass"
    assert evidence.case_pattern("TS-01").search("tests.x::test_ts01_a")
