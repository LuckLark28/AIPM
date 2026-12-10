"""失败的归属（审查报告 C4）：每个闸门都声明了归属；调度器按归属处理，不分阶段；归角色的有上限；交给人只有一个途径。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from aipm import gates, handoff, owners
from conftest import SPEC_BODY, TRACE_AC
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, TEST_COMMAND, commit_file, dev, git, started  # noqa: F401
from test_dispatch import calls, dispatch, fail_the_tests, use_agents

SRC = Path(__file__).resolve().parents[1] / "src" / "aipm"
# 角色的脚本：记下这一次的任务说明，往变更的文档里加一行（算有进展），什么都不修
SAVE_PROMPT = ('cp "$AIPM_PROMPT_FILE" "$AIPM_STATE_ROOT/.aipm/fake/$AIPM_ROLE.prompt"\n'
               'cat "$AIPM_PROMPT_FILE" >> "$AIPM_STATE_ROOT/.aipm/fake/$AIPM_ROLE.prompts"\n')
IDLE = {role: SAVE_PROMPT for role in ("planner", "designer", "architect", "reviewer", "releaser", "dev", "test")}


def prompt(ws, role: str) -> str:
    path = ws.root / ".aipm" / "fake" / f"{role}.prompt"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def signals(ws) -> list[dict]:
    return [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted((ws.state / "signals").glob("SIG-*.yaml"))]


def assert_handed_over(ws, gate: str) -> dict:
    """交给人的样子（不变量 4）：暂停，状态里记着哪个闸门、原话、人能运行的命令，并且发了提醒。"""
    s = ws.status()
    assert s["state"] == "blocked", s
    p = s["paused"]
    assert gate in p["gate"] and p["quote"] and p["commands"] and all(c.startswith("aipm ") or c.startswith("看") for c in p["commands"])
    reminder = next(x for x in signals(ws) if x["id"] == p["signal"])
    assert reminder["type"] in ("reminder", "incident") and reminder["status"] == "new"
    return s


# ---------- 不变量 1：每个闸门都声明了归属，没有默认值 ----------

def undeclared(owners_table: dict) -> list[str]:
    return [g for g in gates.all_gate_ids() if g not in owners_table]


def test_every_gate_declares_an_owner():
    assert undeclared(gates.OWNERS) == []
    # 也没有声明了却不存在的闸门。Q*：可配置的检查（Q 加数字）共用的一条声明，每一项的归属写在 aipm.yaml 里（第 22 节）
    assert set(gates.OWNERS) == set(gates.all_gate_ids()) | {"Q*"}
    bad = {g: spec for g, spec in gates.OWNERS.items() if not owners.valid(spec)}
    assert bad == {}
    assert {"G0", "G1", "G2", "G3"} <= set(gates.OWNERS)


def test_a_new_gate_without_an_owner_is_caught(monkeypatch):
    def x1_something(c):
        return gates.Result("X1", "新加的检查")
    monkeypatch.setitem(gates.STAGE_CHECKS, "design", [*gates.STAGE_CHECKS["design"], x1_something])
    assert undeclared(gates.OWNERS) == ["X1"]


# ---------- 不变量 2：一轮之内只有三种结果，不分阶段 ----------

def _plan_from_feedback(ws, request):
    use_agents(ws, IDLE)
    assert ws.run("new", "--title", "来自反馈", "--origin", "feedback", "--by", "alice")[0] == 0
    ws.change, ws.state_dir = "CHG-0002", ws.state / "changes" / "CHG-0002"
    return ws


def _design_template(ws, request):
    use_agents(ws, IDLE)
    ws.to_design()
    return ws


def _design_open_question(ws, request):
    use_agents(ws, IDLE)
    ws.to_design()
    ws.write_body("spec.md", SPEC_BODY.replace("- [ ]\n", "- [ ] 引导要不要支持跳过？\n"))
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")  # 只差待定问题：独立审查已经做过（审查报告 C2；只差审查时引擎请 reviewer，见 test_quality_review.py）
    return ws


def _design_bad_trace(ws, request):
    use_agents(ws, IDLE)
    ws.to_design()
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=[{"id": "AC-1", "satisfies": ["SC-1"]}])  # 少了 statement：trace.yaml 不符合 schema
    return ws


def _architect_broken_trace(ws, request):
    use_agents(ws, IDLE)
    ws.to_architect_filled()
    ws.write_trace(tests=[])
    return ws


def _architect_forged_approval(ws, request):
    use_agents(ws, IDLE)
    ws.to_architect_filled()
    path = ws.state_dir / "status.yaml"
    s = yaml.safe_load(path.read_text(encoding="utf-8"))
    s["approvals"].append({**s["approvals"][-1], "by": "mallory"})  # 没有有效签名的审批：G3 不过，只有人能处理
    s["approvals"][-1].pop("signed", None)
    path.write_text(yaml.safe_dump(s, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return ws


def _deploy_broken_plan(ws, request):
    ws = request.getfixturevalue("deploying")
    use_agents(ws, IDLE)
    (ws.work / "changes" / CHG / "deploy-plan.yaml").write_text(f"change_id: {CHG}\nsummary: 还没写\n", encoding="utf-8")
    return ws


def _deploy_failing_regression(ws, request):
    ws = request.getfixturevalue("deploying")
    use_agents(ws, IDLE)
    set_config(ws, f"test: {json.dumps(TEST_COMMAND)}", 'test: "false"')
    return ws


CASES = [
    # （名字，准备，归属，闸门）。归属：role:<角色> 启动它并带着原话；engine:<动作> 引擎自己做；human 暂停交给人
    ("plan-G0-trace", _plan_from_feedback, "role:planner", "G0"),  # 还没有成功标准：trace.yaml 不合格，归写它的 planner
    ("design-D2", _design_template, "role:designer", "D2"),
    ("design-D3", _design_open_question, "engine:submit", "D3"),
    ("design-G0-trace", _design_bad_trace, "role:designer", "G0"),
    ("architect-A1", _architect_broken_trace, "role:architect", "A1"),
    pytest.param("architect-G3", _architect_forged_approval, "human", "G3", marks=pytest.mark.tampers_state),
    ("deploy-R5", _deploy_broken_plan, "role:releaser", "R5"),
    ("deploy-R1", _deploy_failing_regression, "human", "R1"),
]


@pytest.mark.parametrize("name, prepare, owner, gate", CASES)
def test_each_failure_goes_where_it_belongs_within_one_round(ws, request, name, prepare, owner, gate):
    ws = prepare(ws, request)
    before = ws.status()
    rounds = dispatch(ws, "--change", ws.change)
    jobs, results = rounds[0]["jobs"], rounds[0]["results"]
    launched = [c[0] for c in calls(ws)]
    if owner.startswith("role:"):
        role = owner.split(":", 1)[1]
        assert launched == [role], (launched, results)
        said = prompt(ws, role)
        assert f"{gate} " in said  # 任务说明里带着这条失败的原话
        quote = next(m for c in json.loads(ws.run("check", "--json", "--change", ws.change)[1])["checks"]
                     if c["id"] == gate for m in c["messages"])
        assert quote[:40] in said
        assert ws.status()["state"] == before["state"]
    elif owner.startswith("engine:"):
        assert launched == [] and [j["action"] for j in jobs] == [owner.split(":", 1)[1]]
        s = ws.status()
        assert s["state"] == "awaiting_approval" and any(gate in r or "待定问题" in r for r in s["approval_reasons"])
    else:
        assert launched == [], launched  # 不启动任何角色去空转
        assert [j["action"] for j in jobs] == ["hand_over"]
        assert_handed_over(ws, gate)


def test_develop_failure_reaches_its_owner_with_the_quote_in_the_next_round(started, monkeypatch):
    """develop 的出口：引擎把失败退回该负责的角色（这一轮），下一轮启动它时任务说明里带着原话。"""
    use_agents(started, IDLE)
    result = fail_the_tests(started, monkeypatch)
    assert result["handed_off"] is True and "已退回 dev 返工" in result["note"]
    dispatch(started)
    assert [c[0] for c in calls(started)] == ["dev"] and "测试命令失败" in prompt(started, "dev")


# ---------- 不变量 3：归角色的失败被退回的次数有上限，用完交给人 ----------

def test_a_stage_role_that_keeps_failing_its_gates_is_bounded(ws):
    use_agents(ws, {"designer": SAVE_PROMPT + 'echo "- 又写了一行" >> "$PWD/changes/CHG-0001/spec.md"'}, max_no_progress=10)
    set_config(ws, "max_rework_rounds: 3", "max_rework_rounds: 2")
    ws.to_design()
    code, out = ws.run("dispatch", "--rounds", "8")
    assert code == 0, out
    launches = [c[0] for c in calls(ws)]
    assert launches == ["designer"] * 3  # 第一次是起草，之后退回 2 次
    s = assert_handed_over(ws, "D")
    assert "designer 已被退回返工 2 次，它该修的闸门仍然没有通过" == s["blocked_reason"]
    assert s["rework"]["designer"]["attempts"] == 2
    every = (ws.root / ".aipm" / "fake" / "designer.prompts").read_text(encoding="utf-8")
    assert "还可以再被退回 1 次" in every and "还可以再被退回 0 次" in every
    assert "变更暂停，交给人处理" in out

    # 人看过之后恢复：次数清零，再给它机会
    assert ws.run("resume", "--reason", "补了说明", "--by", "alice")[0] == 0
    assert ws.status()["rework"]["designer"]["attempts"] == 0
    dispatch(ws)
    assert [c[0] for c in calls(ws)] == ["designer"] * 4


def test_review_rounds_are_not_counted_as_rework(ws):
    """architect 按审查意见修改是审查的来回，由审查轮数限制，不算返工。"""
    ws.to_architect_filled(reviewed=False)
    use_agents(ws, {"architect": SAVE_PROMPT + 'echo "- 回应" >> "$PWD/changes/CHG-0001/tech-plan.md"'}, max_no_progress=10)
    for _ in range(2):
        restore = ws.as_role_env("architect")
        assert ws.run("review", "request")[0] == 0
        restore = (restore(), ws.as_role_env("reviewer"))[1]
        ws.run("review", "comment", "--level", "阻断", "再想想")
        assert ws.run("review", "verdict", "AC-1", "pass", "--evidence", "tech-plan.md")[0] == 0  # 逐条给结论（审查报告 C2）
        assert ws.run("review", "done")[0] == 0
        restore()
        dispatch(ws)
    assert ws.status()["rework"]["architect"]["attempts"] == 0 and ws.status()["state"] == "in_progress"


# ---------- 不变量 4：交给人只有一个途径 ----------

BLOCKING = [re.compile(r'\[\s*["\']state["\']\s*\](?:\s*,[^=\n]*)?\s*=(?!=)[^\n]*["\']blocked["\']'),  # status["state"] = "blocked"，含元组赋值
            re.compile(r'\bstate\s*=(?!=)\s*["\']blocked["\']')]                                    # update(state="blocked") 这类


def test_only_handoff_pause_sets_a_change_to_blocked():
    found = []
    # 项目初始化的 blocked 是它自己的状态（.aipm/onboard/state.json，03-workbench.md 9.15），不是变更的：它不能碰变更
    own = (SRC / "onboard.py").read_text(encoding="utf-8")
    assert not re.search(r"\.change\(|change_ids|locked_status|status\.yaml", own)
    for path in sorted(SRC.glob("*.py")):
        if path.name in ("handoff.py", "onboard.py"):
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if any(p.search(code) for p in BLOCKING):
                found.append(f"{path.name}:{n}: {line.strip()}")
    assert found == [], "只有 handoff.pause 能把变更改成暂停：\n" + "\n".join(found)
    # 检查本身认得出这种写法
    assert all(p.search(x) for p, x in zip(BLOCKING, ['status["state"], status["blocked_reason"] = "blocked", why', 'x.update(state="blocked")']))
    assert not any(p.search('if status["state"] != "blocked":') for p in BLOCKING)


def test_change_request_pauses_go_through_the_same_door(started, monkeypatch):
    from test_cr import new_cr

    code, out = new_cr(started, monkeypatch, target="spec", touches=(f"changes/{CHG}/spec.md",))
    assert code == 0
    s = assert_handed_over(started, handoff.CHANGE_REQUEST)
    assert s["paused"]["key"] == "CR-001" and any("aipm cr resolve CR-001" in c for c in s["paused"]["commands"])
    assert started.run("cr", "resolve", "CR-001", "--reject", "--reason", "不改", "--by", "alice")[0] == 0
    assert started.status()["state"] == "in_progress" and "paused" not in started.status()

    for _ in range(3):  # CR-001（L3）已经算了一个：再提三个契约的变更请求就超过上限 3
        assert new_cr(started, monkeypatch, target="contract", touches=("contracts/schema.sql",))[0] == 0
    s = assert_handed_over(started, handoff.BREAKER)
    assert s["paused"]["key"] == "circuit_breaker" and s["blocked_reason"] == "circuit_breaker"


def test_rework_limit_and_no_progress_hand_over_with_the_quote(started, monkeypatch):
    set_config(started, "max_rework_rounds: 3", "max_rework_rounds: 1")
    use_agents(started, {})
    fail_the_tests(started, monkeypatch)
    from test_dispatch import done, merge_round
    done(started, monkeypatch, "dev", "T-01")
    merge_round(started)
    s = assert_handed_over(started, "V2")
    assert "测试命令失败" in s["paused"]["quote"]
