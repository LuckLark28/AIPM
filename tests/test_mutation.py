"""测试检验了行为（审查报告 C3，docs/design/02-engine.md 第 22 节，不变量 6）。

“改动之前失败”不能证明测试检验了行为：导入不到新增的函数也会失败，断言被换成恒真时也是这样。配置了项目的变异检查
（commands.mutation）时，验证新行为的每个测试都要在“这次改动过的实现被改坏”之后失败至少一次。引擎这边是确定性的、和语言无关的：
只核对结果文件里每个测试有没有发现变异体；怎么变异、什么算“发现”由项目的命令决定。

两层：引擎的核对用一个冒充的变异检查（tests/fake_mutation.py）；示例库和演练用的项目级脚本（scripts/project_mutate.py）
对几种恒真断言的写法单独核对。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from aipm import evidence
from aipm.repo import Project
from test_deploy import set_config
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_dispatch import merge_round
from test_evidence import TS_FILE, checked, finish, v7  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
MUTATION = f'"{sys.executable}" "{Path(__file__).with_name("fake_mutation.py")}" {{report}} --sources {{sources}} --tests {{tests}} --lines {{lines}}'
IMPL = "src/onboarding/impl.txt"            # dev 写的实现（commit_file 写进去的内容是 "x"）
HONEST = f"test_ts01_redirect {IMPL}=x\n"   # 检验了实现的内容
NEW_FUNCTION = f"import {IMPL}\n{HONEST}"  # 新增的东西：改动之前导入不到（结果里没有用例），检验了内容
VACUOUS_NEW = f"import {IMPL}\ntest_ts01_redirect -\n"   # 改动之前导入不到，断言恒真：原来的 V7 拦不住
EXISTS_ONLY = f"test_ts01_redirect {IMPL}\n"             # 只检验“存在、能导入、不报错”，改动之前也失败


@pytest.fixture
def mutating(checked):
    set_config(checked, '  mutation: ""', f"  mutation: '{MUTATION}'")
    return checked


def call(ws) -> dict:
    return json.loads((ws.root / ".aipm" / "mutation-call.json").read_text(encoding="utf-8"))


def test_a_test_for_a_new_function_that_checks_behaviour_still_passes(mutating, monkeypatch):
    """新增函数的正常测试：改动之前导入不到（跑不起来），不能一刀切地判无效。它在变异体上失败，证据成立，走完 develop。"""
    finish(mutating, monkeypatch, NEW_FUNCTION)
    assert mutating.run("develop", "merge")[0] == 0
    assert v7(mutating)[0] == "pass"
    assert merge_round(mutating)["ok"] is True and mutating.status()["stage"] == "deploy"


@pytest.mark.parametrize("test_file", [VACUOUS_NEW, EXISTS_ONLY], ids=["恒真断言，改动之前导入不到", "只检验存在"])
def test_a_test_that_checks_nothing_is_caught_even_though_it_failed_before_the_change(mutating, monkeypatch, test_file):
    """原来的漏洞：改动之前失败了（导入不到、不存在），断言却什么都不检验。变异检查拦住，退回写它的角色（test）。"""
    finish(mutating, monkeypatch, test_file)
    result = merge_round(mutating, review=False)
    assert result["handed_off"] and "已退回 test 返工" in result["note"]
    s = mutating.status()
    assert s["stage"] == "develop" and s["rework"]["test"]["kind"] == "evidence"
    assert s["rework"]["test"]["reasons"][0].startswith("TS-01：没有检验到行为") and "dev" not in s["rework"]


def test_the_check_is_scoped_to_the_change_and_runs_through_the_single_entry(mutating, monkeypatch):
    """范围：只变异这次改动过的实现、只运行登记的测试；在导出的干净副本里运行（不动工作区）；经过 checks.run（白名单环境变量）。"""
    commit_file(mutating.wt("dev"), "src/onboarding/second.txt", "T-01 另一个实现文件", "a\nb\nc\n")
    finish(mutating, monkeypatch, HONEST)
    assert mutating.run("develop", "merge")[0] == 0
    monkeypatch.setenv("DEPLOY_TOKEN", "secret")
    assert v7(mutating)[0] == "pass"
    got = call(mutating)
    assert sorted(got["sources"]) == [IMPL, "src/onboarding/second.txt"] and got["tests"] == [TS_FILE]
    assert got["lines"] == {IMPL: [1], "src/onboarding/second.txt": [1, 2, 3]}
    assert Path(got["cwd"]).resolve() != mutating.work.resolve()
    assert "AIPM_SIGNING_KEY" not in got["env"] and "DEPLOY_TOKEN" not in got["env"] and "AIPM_ROLE" not in got["env"]
    assert git(mutating.work, "status", "--porcelain") == ""
    rows = [json.loads(l) for l in (mutating.root / ".aipm" / "timings.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(r.get("check") == "mutation" and r.get("where") == "变异检查" and r["reused"] is False for r in rows)


@pytest.mark.parametrize("mode, said", [
    ("sleep", "超过 2 秒没有结束，按失败处理"),
    ("noreport", "没有生成可读的结果文件"),
    ("nomutants", "没有产生任何变异体"),
])
def test_when_the_check_itself_cannot_tell_it_is_a_failure_for_a_human(mutating, monkeypatch, mode, said):
    """超时、没有结果、没有变异体：判定不了，不算通过；不是写测试的角色能修的，交给人。"""
    set_config(mutating, "  mutation_timeout_seconds: 900", "  mutation_timeout_seconds: 2")
    set_config(mutating, "  env: []\n  # 复用", '  env: ["FAKE_MUTATION"]\n  # 复用')
    monkeypatch.setenv("FAKE_MUTATION", mode)
    finish(mutating, monkeypatch, HONEST)
    assert mutating.run("develop", "merge")[0] == 0
    status, messages = v7(mutating)
    assert status == "fail" and said in messages and messages.startswith("变异检查")
    result = merge_round(mutating, review=False)
    assert result.get("paused") and mutating.status()["state"] == "blocked" and "V7" in mutating.status()["paused"]["gate"]


def test_without_a_mutation_command_a_test_that_could_not_run_before_is_not_evidence(checked, monkeypatch):
    """没有配置变异检查：改动之前跑不起来的测试不能当作证据（恒真的也是这样），V7 失败并说明怎么办；改动之前是断言失败的照旧算证据。"""
    finish(checked, monkeypatch, VACUOUS_NEW)
    assert checked.run("develop", "merge")[0] == 0
    status, said = v7(checked)
    assert status == "fail" and "在改动之前的代码上跑不起来" in said and "commands.mutation" in said and said.startswith("TS-01：")
    # 改动之前有用例、断言失败的（原来就认的证据）照旧通过：没有一刀切
    commit_file(checked.wt("test"), TS_FILE, "T-02 改成检验内容", HONEST)
    assert checked.run("develop", "merge")[0] == 0
    assert v7(checked)[0] == "pass"


def test_the_project_can_explicitly_waive_it(checked, monkeypatch):
    """明确放弃（test_evidence.mutation: off）：回到原来的核对，恒真断言在新增函数的变更里拦不住（写在第 22 节）。"""
    set_config(checked, "  mutation: required", "  mutation: off")
    finish(checked, monkeypatch, VACUOUS_NEW)
    assert checked.run("develop", "merge")[0] == 0
    assert v7(checked)[0] == "pass"


def test_tests_that_protect_existing_behaviour_are_not_mutation_checked(mutating, monkeypatch):
    """登记为 baseline: pass 的测试保护的是已有行为，改动前后都该通过：不要求它发现这次改动的变异体，变异检查不运行。
    （所以保护已有行为的测试是恒真的，这里拦不住，写在第 22 节。）"""
    finish(mutating, monkeypatch, "test_ts01_redirect -\n")
    assert mutating.run("develop", "merge")[0] == 0
    trace = mutating.trace()
    trace["tests"][0]["baseline"] = "pass"
    mutating.write_trace(tests=trace["tests"])
    assert v7(mutating)[0] == "pass" and not (mutating.root / ".aipm" / "mutation-call.json").exists()
    assert evidence.behaviour(Project(mutating.root).change(CHG), [], []) == []


# ---------- 项目级的变异检查脚本：几种恒真断言的写法 ----------

IMPL_PY = '''def truncate(text, limit):
    if limit <= 0:
        raise ValueError("limit")
    words = text.split()
    if len(words) <= limit:
        return text
    return " ".join(words[:limit]) + "..."
'''
VARIANTS = {
    "honest": 'from pkg import truncate\n\n\ndef test_ts01_x():\n    assert truncate("a b c", 2) == "a b..."\n',
    "honest_raises": 'import pytest\nfrom pkg import truncate\n\n\ndef test_ts01_x():\n    with pytest.raises(ValueError):\n        truncate("a", 0)\n',
    "assert_true": 'from pkg import truncate\n\n\ndef test_ts01_x():\n    assert True\n',
    "self_compare": 'from pkg import truncate\n\n\ndef test_ts01_x():\n    assert truncate("a b c", 2) == truncate("a b c", 2)\n',
    "dead_branch": 'from pkg import truncate\n\n\ndef test_ts01_x():\n    if False:\n        assert truncate("a b c", 2) == "a b..."\n',
    "swallowed": 'from pkg import truncate\n\n\ndef test_ts01_x():\n    try:\n        assert truncate("a b c", 2) == "nope"\n    except AssertionError:\n        pass\n',
}


@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_the_project_script_catches_the_usual_ways_of_asserting_nothing(tmp_path, variant):
    """scripts/project_mutate.py（示例库和 waitress 演练的项目级脚本）：只有真正检验了结果的写法发现变异体。
    assert True、和自己比较、放在不会执行的分支里、吞掉断言失败，在每个变异体上都照样通过。"""
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text(IMPL_PY, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(VARIANTS[variant], encoding="utf-8")
    (tmp_path / "lines.json").write_text(json.dumps({"src/pkg/__init__.py": list(range(1, 8))}), encoding="utf-8")
    r = subprocess.run([sys.executable, str(REPO / "scripts" / "project_mutate.py"), "--sources", "src/pkg/__init__.py",
                        "--tests", "tests/test_x.py", "--lines", "lines.json", "--report", "report.json",
                        "--pytest-args", "-o pythonpath=src"], cwd=tmp_path, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    mutants = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))["mutants"]
    assert len(mutants) >= 5
    killed = [m for m in mutants if any("test_ts01_x" in k for k in m["killed_by"])]
    assert bool(killed) is variant.startswith("honest"), (variant, mutants)
