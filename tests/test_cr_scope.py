"""L3、L4 修改请求被同意时作废的范围（03-workbench.md 9.13，01-protocol.md 8.2，02-engine.md 第 6 节“L3、L4 被同意时作废的范围”）。

同意时按追溯链算：修改请求改到的验收标准和它们关联的任务、测试；重新批准之后回到 develop 时再对比验收标准的前后，
变了的另外作废；算不清楚的全部作废。--redo-task、--redo-test 以人为准，但不能少于修改请求明确涉及的。
在临时目录的真实 git 仓库里跑，变更有两条互不相关的验收标准。
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest
import yaml

from aipm import cr as crs, history
from aipm.repo import Project
from conftest import PLAN_BODY, SPEC_BODY, TRACE_AC, TRACE_REST, cached_state
from test_cr import as_agent, cr
from test_develop import CHG, ENV_VARS, DevWorkspace, git
from test_lanes import repo

SPEC_2 = SPEC_BODY.replace("## 7. AI 做的假设", """### AC-2 引导结束后进入首页

- 对应成功标准：SC-1
- 前置条件：用户走完三步引导
- 操作：点击“完成”
- 预期结果：进入首页

## 7. AI 做的假设""")
AC_2 = TRACE_AC + [{"id": "AC-2", "satisfies": ["SC-1"], "statement": "引导结束后进入首页"}]
PLAN_2 = PLAN_BODY.replace("## 5. 测试设计", """### T-03 结束跳转实现

- 执行角色：dev

### T-04 结束跳转单测

- 执行角色：test

## 5. 测试设计""").replace("## 6. 监控", """### TS-02 结束后进入首页

- 类型：unit

## 6. 监控""")
REST_2 = copy.deepcopy(TRACE_REST)
REST_2["tasks"] += [
    {"id": "T-03", "role": "dev", "covers": ["AC-2"], "scope": ["src/finish/**"], "depends_on": []},
    {"id": "T-04", "role": "test", "covers": ["AC-2"], "scope": ["tests/unit/finish/**"], "depends_on": []},
]
REST_2["tests"] += [{"id": "TS-02", "kind": "unit", "verifies": ["AC-2"], "task": "T-04", "path": "tests/unit/finish/end.test.ts"}]
AC1_EVIDENCE = "spec.md#AC-1::注册后进入引导第一步"


@pytest.fixture
def two(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    """进入了 develop 的变更：AC-1（T-01、T-02、TS-01）和 AC-2（T-03、T-04、TS-02）互不相关。"""
    monkeypatch.chdir(tmp_path)
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    ws = DevWorkspace(tmp_path, capsys)

    def build():
        repo(tmp_path, monkeypatch)
        assert ws.run("new", "--title", "新手引导", "--by", "alice")[0] == 0
        ws.to_design()
        ws.write_body("spec.md", SPEC_2)
        ws.write_trace(acceptance_criteria=AC_2)
        ws.review_pass("spec")
        assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
        ws.write_body("tech-plan.md", PLAN_2)
        ws.write_trace(**REST_2)
        ws.review_clean()
        ws.commit_all("上游文档")
        code, out = ws.run("submit")
        assert code == 0 and ws.status()["stage"] == "develop", out
        code, out = ws.run("develop", "start")
        assert code == 0, out

    cached_state("cr-scope-two", tmp_path, build)
    return ws


def mark(ws, **tasks) -> None:
    """引擎记下任务、测试的状态（模拟已经做完的工作）。"""
    change = Project(ws.root).change(CHG)
    with change.locked_status() as s:
        for k, v in tasks.items():
            (s["tests"] if k.startswith("TS") else s["tasks"])[k.replace("_", "-")]["status"] = v


def raise_l3(ws, monkeypatch, evidence: str = AC1_EVIDENCE, tasks=("T-01",), claim: str = "引导第一步的条件没写清楚") -> None:
    ws.as_role(monkeypatch, "dev")
    argv = ["cr", "new", "--target", "spec", "--claim", claim, "--evidence", evidence,
            "--proposed", "补上已完成引导的用户的情况", "--touches", f"changes/{CHG}/spec.md"]
    for t in tasks:
        argv += ["--task", t]
    code, out = ws.run(*argv)
    ws.as_role(monkeypatch, None)
    assert code == 0, out


def accept(ws, *extra) -> tuple[int, str]:
    return ws.run("cr", "resolve", "CR-001", "--accept", "--reason", "同意", "--by", "alice", *extra)


def back_to_develop(ws, spec: str) -> str:
    """design 改好 spec、重新审查和批准，architect 重新审查方案，回到 develop。返回进入 develop 时的输出。"""
    ws.write_body("spec.md", spec)
    ws.review_pass("spec")
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.commit_all("修改后的 spec")
    ws.review_clean()
    code, out = ws.run("submit")
    assert code == 0 and ws.status()["stage"] == "develop", out
    return out


# ---------- 同意时按追溯链算 ----------

def test_accept_invalidates_only_what_the_request_touches(two, monkeypatch):
    ws = two
    mark(ws, T_03="done", T_04="done", TS_02="passing")
    raise_l3(ws, monkeypatch)
    code, out = ws.run("cr", "resolve", "CR-001", "--accept", "--reason", "同意", "--by", "alice", "--json")
    assert code == 0, out
    res = json.loads(out)["cr"]["resolution"]
    assert res["invalidated"] == {"tasks": ["T-01", "T-02"], "tests": ["TS-01"]}
    scope = res["scope"]
    assert (scope["basis"], scope["acs"]) == ("computed", ["AC-1"])
    assert scope["by_ac"]["AC-1"]["tasks"] == ["T-01", "T-02"] and scope["by_ac"]["AC-1"]["tests"] == ["TS-01"]
    assert "修改请求里写到了它" in scope["by_ac"]["AC-1"]["why"] and "被阻塞的任务 T-01 覆盖它" in scope["by_ac"]["AC-1"]["why"]
    assert scope["kept"] == {"tasks": ["T-03", "T-04"], "tests": ["TS-02"]}
    s = ws.status()
    assert (s["stage"], s["tasks"]["T-01"]["status"], s["tasks"]["T-03"]["status"], s["tests"]["TS-02"]["status"]) == \
        ("design", "pending", "done", "passing")
    # 文字输出同样列出作废了什么、因为哪条验收标准、保留了什么
    text = "\n".join(crs.scope_lines(res))
    assert "任务 T-01、T-02" in text and "AC-1（" in text and "保留：任务 T-03、T-04；测试 TS-02" in text
    # 流转记录里记下了
    [e] = [e for e in history.read(Project(ws.root)) if e["type"] == "cr" and not e.get("created")
           and "resolution" in (e.get("fields") or {})]
    recorded = e["fields"]["resolution"]["to"]
    assert recorded["invalidated"]["tasks"] == ["T-01", "T-02"] and recorded["scope"]["kept"]["tests"] == ["TS-02"]


def test_text_output_lists_the_scope(two, monkeypatch):
    raise_l3(two, monkeypatch)
    code, out = accept(two)
    assert code == 0 and "作废的范围（按追溯链算出" in out and "AC-1（修改请求里写到了它" in out and "保留：任务 T-03、T-04" in out


def test_an_unchanged_criterion_keeps_its_work_after_reapproval(two, monkeypatch):
    ws = two
    mark(ws, T_03="done", T_04="done", TS_02="passing")
    raise_l3(ws, monkeypatch)
    assert accept(ws)[0] == 0
    out = back_to_develop(ws, SPEC_2.replace("进入引导第一步", "进入引导第一步；已完成引导的用户不再进入"))
    assert "重新批准前后对比，内容变了 AC-1" in out
    s = ws.status()
    assert (s["tasks"]["T-03"]["status"], s["tasks"]["T-04"]["status"], s["tests"]["TS-02"]["status"]) == ("done", "done", "passing")
    assert s["tasks"]["T-01"]["status"] == "pending"
    re_ = cr(ws)["resolution"]["scope"]["reapproval"]
    assert re_["acs"] == {"added": [], "removed": [], "changed": ["AC-1"]} and re_["kept"] == {"tasks": ["T-03", "T-04"], "tests": ["TS-02"]}
    assert cr(ws)["status"] == "applied"


def test_a_criterion_changed_during_reapproval_is_invalidated_too(two, monkeypatch):
    """同意时只知道 AC-1；重新批准时 designer 顺带改了 AC-2：AC-2 关联的任务和测试也作废。"""
    ws = two
    mark(ws, T_03="done", T_04="done", TS_02="passing")
    raise_l3(ws, monkeypatch)
    assert accept(ws)[0] == 0
    out = back_to_develop(ws, SPEC_2.replace("预期结果：进入首页", "预期结果：进入首页并显示欢迎提示"))
    assert "内容变了 AC-2" in out and "另外作废 T-03、T-04、TS-02" in out
    s = ws.status()
    assert (s["tasks"]["T-03"]["status"], s["tasks"]["T-04"]["status"], s["tests"]["TS-02"]["status"]) == ("pending", "pending", "pending")
    re_ = cr(ws)["resolution"]["scope"]["reapproval"]
    assert re_["acs"]["changed"] == ["AC-2"] and re_["tasks"] == ["T-03", "T-04"] and re_["tests"] == ["TS-02"]
    # 流转记录里同样有这次对比
    recorded = [e["fields"]["resolution"]["scope"]["to"] for e in history.read(Project(ws.root))
                if e["type"] == "cr" and "scope" in ((e.get("fields") or {}).get("resolution") or {})]
    assert recorded and recorded[-1]["reapproval"]["tasks"] == ["T-03", "T-04"]


def test_a_removed_criterion_invalidates_its_old_work(two, monkeypatch):
    ws = two
    change = Project(ws.root).change(CHG)
    status = ws.status()
    for t in ("T-03", "T-04"):
        status["tasks"][t]["status"] = "done"
    record = {"id": "CR-009", "level": "L3", "resolution": {"invalidated": {"tasks": [], "tests": []},
                                                           "scope": {"baseline": crs.criteria_baseline(change, change.trace)}}}
    # AC-2 被删了，它的任务和测试也从方案里拿掉了；状态里还在的照样退回待办
    trace = change.trace
    trace["acceptance_criteria"] = [a for a in trace["acceptance_criteria"] if a["id"] != "AC-2"]
    (ws.dir / "trace.yaml").write_text(yaml.safe_dump(trace, allow_unicode=True, sort_keys=False), encoding="utf-8")
    notes = crs._reapproval_invalidation(change, status, record)
    assert "删掉 AC-2" in notes[0]
    assert status["tasks"]["T-03"]["status"] == "pending" and status["tests"]["TS-02"]["status"] == "pending"
    git(ws.work, "checkout", "--", f"changes/{CHG}/trace.yaml")


# ---------- 算不清楚：全部作废 ----------

@pytest.mark.parametrize("evidence,tasks,claim,why", [
    ("spec.md#AC-9::没有这一条", ("T-01",), "x", "不在追溯链里"),
    ("spec.md::注册后的流程", (), "流程不对", "没有写出改到哪条验收标准"),
])
def test_unclear_requests_invalidate_everything(two, monkeypatch, evidence, tasks, claim, why):
    ws = two
    raise_l3(ws, monkeypatch, evidence=evidence, tasks=tasks, claim=claim)
    code, out = ws.run("cr", "resolve", "CR-001", "--accept", "--reason", "同意", "--by", "alice", "--json")
    assert code == 0, out
    res = json.loads(out)["cr"]["resolution"]
    assert res["scope"]["basis"] == "all" and why in res["scope"]["why"]
    assert res["invalidated"] == {"tasks": ["T-01", "T-02", "T-03", "T-04"], "tests": ["TS-01", "TS-02"]}


def test_l4_with_changed_success_criteria_invalidates_everything(two):
    ws = two
    change = Project(ws.root).change(CHG)
    status = ws.status()
    for t in status["tasks"].values():
        t["status"] = "done"
    record = {"id": "CR-009", "level": "L4", "resolution": {"invalidated": {"tasks": ["T-01"], "tests": []},
                                                           "scope": {"baseline": crs.criteria_baseline(change, change.trace)}}}
    trace = change.trace
    trace["success_criteria"][0]["statement"] = "新用户首周留存提升到四成"
    (ws.dir / "trace.yaml").write_text(yaml.safe_dump(trace, allow_unicode=True, sort_keys=False), encoding="utf-8")
    notes = crs._reapproval_invalidation(change, status, record)
    assert "成功标准变了" in notes[0] and all(t["status"] == "pending" for t in status["tasks"].values())
    assert record["resolution"]["scope"]["reapproval"]["basis"] == "all"
    git(ws.work, "checkout", "--", f"changes/{CHG}/trace.yaml")


def test_a_request_accepted_by_an_older_engine_invalidates_everything_on_return(two):
    ws = two
    change = Project(ws.root).change(CHG)
    status = ws.status()
    record = {"id": "CR-009", "level": "L3", "resolution": {"invalidated": {"tasks": ["T-01"], "tests": []}}}
    notes = crs._reapproval_invalidation(change, status, record)
    assert "没有记下对比的基准" in notes[0] and record["resolution"]["scope"]["basis"] == "all"
    assert all(t["status"] == "pending" for t in status["tasks"].values())


# ---------- 人指定的范围 ----------

def test_redo_flags_take_precedence_and_may_cover_more(two, monkeypatch):
    ws = two
    raise_l3(ws, monkeypatch)
    code, out = ws.run("cr", "resolve", "CR-001", "--accept", "--reason", "同意", "--by", "alice", "--json",
                       "--redo-task", "T-01", "--redo-task", "T-02", "--redo-task", "T-03")
    assert code == 0, out
    res = json.loads(out)["cr"]["resolution"]
    # 任务按人指定的（比算出来的多一个），测试没指定，仍按算出来的
    assert res["invalidated"] == {"tasks": ["T-01", "T-02", "T-03"], "tests": ["TS-01"]}
    assert res["scope"]["basis"] == "human" and res["scope"]["kept"] == {"tasks": ["T-04"], "tests": ["TS-02"]}


def test_redo_flags_cannot_cover_less_than_the_request_touches(two, monkeypatch):
    ws = two
    raise_l3(ws, monkeypatch)
    lines = len(history.read(Project(ws.root)))
    code, out = accept(ws, "--redo-task", "T-03")
    assert code == 2 and "少于修改请求明确涉及的范围" in out and "T-01" in out and "T-02" in out
    assert cr(ws)["status"] == "open" and ws.status()["stage"] == "develop"  # 没有裁决
    code, out = accept(ws, "--redo-test", "TS-09")
    assert code == 2 and "没有的任务或测试：TS-09" in out
    assert not [e for e in history.read(Project(ws.root))[lines:] if e["type"] == "cr"]


def test_reason_is_required_with_a_clear_message(two, monkeypatch):
    ws = two
    raise_l3(ws, monkeypatch)
    for decision in ("--accept", "--reject"):
        code, out = ws.run("cr", "resolve", "CR-001", decision, "--by", "alice")
        assert code == 2 and "要写理由（--reason" in out and decision in out, out
        code, out = ws.run("cr", "resolve", "CR-001", decision, "--reason", "   ", "--by", "alice")
        assert code == 2 and "要写理由" in out
    assert cr(ws)["status"] == "open"
    # agent（reviewer 裁决 L1、L2）同样要写
    code, out = as_agent(ws, monkeypatch, "reviewer", "cr", "resolve", "CR-001", "--accept")
    assert code == 2 and "要写理由" in out


# ---------- 保留的测试不会带着旧的通过混过去 ----------

def test_a_passing_status_is_never_used_to_skip_checks_within_the_change():
    """保留了状态的测试（passing）不会因为旧的结果放行：离开 develop 时 V2（全部测试）、V7（逐个登记的测试）、
    V10（代码审查逐条验收标准）都在现在的内容上重新运行，不读 status.yaml 里测试的状态。
    “passing” 只在两处被读：V8 读别的变更交付的测试（evidence.delivered_tests），按策略发布时核对这次的测试都已核对过
    （policy.py，只能更严）。这里扫一遍源码，核对没有别处用它放行。"""
    src = Path(__file__).resolve().parents[1] / "src" / "aipm"
    readers = set()
    for path in sorted(src.glob("*.py")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"""(==|!=)\s*["']passing["']|["']passing["']\s*(==|!=)""", line):
                readers.add(path.name)
    assert readers == {"evidence.py", "policy.py"}, readers
