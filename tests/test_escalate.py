"""上报（审查报告 C5）：角色把需要人决定的事交给人。各阶段、各角色通用；变更立即暂停；人回答之后回到上报时的状态继续，
回答带给接着干活的角色；上报和回答都不是批准；事故的修复上报算交给过人；计入人工介入。"""
from __future__ import annotations

import json

import pytest
import yaml

from aipm import agents, guard, history
from aipm.repo import Project
from conftest import SPEC_BODY, TRACE_AC
from test_bash_guard import who
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, dev, started  # noqa: F401
from test_dispatch import calls, dispatch, use_agents
from test_incident import FIX, followup, incident_and_rollback, merge, outage, releaser, scope_and_work, status_of, urgent  # noqa: F401
from test_maintain import live  # noqa: F401

QUESTION = "引导要不要支持跳过？spec 没说，intent 的假设和最小场景互相矛盾。我倾向可以跳过"
ANSWER = "可以跳过，跳过后下次登录不再出现"


def as_role(ws, monkeypatch, role: str | None, change: str | None = CHG) -> None:
    for var in ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_TASK", "AIPM_STATE_ROOT"):
        monkeypatch.delenv(var, raising=False)
    if role:
        monkeypatch.setenv("AIPM_ROLE", role)
        monkeypatch.setenv("AIPM_STATE_ROOT", str(ws.root))
        if change:
            monkeypatch.setenv("AIPM_CHANGE", change)


def escalate(ws, monkeypatch, role: str, text: str = QUESTION, change: str | None = CHG) -> tuple[int, str]:
    as_role(ws, monkeypatch, role, change)
    try:
        return ws.run("escalate", text)
    finally:
        as_role(ws, monkeypatch, None)


def answer(ws, qid: str = "Q-1", text: str = ANSWER, change: str = CHG) -> tuple[int, str]:
    return ws.run("answer", qid, "--change", change, "--text", text, "--by", "alice")


def reminder(ws, sig: str) -> dict:
    return yaml.safe_load((ws.state / "signals" / f"{sig}.yaml").read_text(encoding="utf-8"))


# ---------- 不变量 5：每个角色在它会被启动的每个阶段都能用，只能对自己的变更，人不用 ----------

@pytest.mark.parametrize("role", ["planner", "designer", "architect", "reviewer", "dev", "test", "arbiter", "releaser", "triager"])
def test_the_bash_guard_lets_every_role_escalate_but_only_its_own_change(started, role):
    change = None if role == "triager" else CHG
    me = who(started, role, change=change)
    assert guard.decide_bash(me, f"aipm escalate '{QUESTION}'") is None
    assert guard.decide_bash(me, "aipm escalate --change CHG-0099 'x'") is not None
    assert guard.decide_bash(me, f"aipm answer Q-1 --text '{ANSWER}'") is not None  # 回答是人的事


def _plan(ws, request):
    assert ws.run("new", "--title", "来自反馈", "--origin", "feedback", "--by", "alice")[0] == 0
    ws.change, ws.state_dir = "CHG-0002", ws.state / "changes" / "CHG-0002"
    return ws


def _design(ws, request):
    ws.to_design()
    return ws


def _architect(ws, request):
    ws.to_architect_filled(reviewed=False)
    return ws


def _develop(ws, request):
    return request.getfixturevalue("started")


def _deploy(ws, request):
    return request.getfixturevalue("deploying")


STAGES = [("planner", "plan", _plan), ("designer", "design", _design), ("architect", "architect", _architect),
          ("reviewer", "architect", _architect), ("dev", "develop", _develop), ("test", "develop", _develop), ("e2e", "develop", _develop),
          ("arbiter", "develop", _develop), ("architect", "develop", _develop), ("releaser", "deploy", _deploy)]


@pytest.mark.parametrize("role, stage, prepare", STAGES)
def test_every_role_can_escalate_in_every_stage_it_works_in(ws, request, monkeypatch, role, stage, prepare):
    ws = prepare(ws, request)
    before = ws.status()
    assert before["stage"] == stage
    code, out = escalate(ws, monkeypatch, role, change=ws.change)
    assert code == 0 and "已上报 Q-1" in out and "结束这次会话" in out
    s = ws.status()
    assert (s["stage"], s["state"]) == (stage, "blocked")  # 立即暂停，不是退回、不是前进
    assert s["questions"] == [{"id": "Q-1", "stage": stage, "role": role, "at": s["questions"][0]["at"], "text": QUESTION, "answer": None}]
    assert (s["paused"]["gate"], s["paused"]["key"], s["paused"]["from"]) == ("上报", "Q-1", "in_progress")
    assert any(f"aipm answer Q-1 --change {ws.change}" in c for c in s["paused"]["commands"])
    r = reminder(ws, s["paused"]["signal"])
    assert r["type"] == "reminder" and QUESTION[:20] in r["summary"] and "aipm answer Q-1" in r["summary"]
    assert s["approvals"] == before["approvals"]
    # 调度器不再为它启动任何角色
    rounds = dispatch(ws, "--dry-run", "--change", ws.change)
    assert rounds[0]["jobs"] == [] and any("已暂停" in w["reason"] for w in rounds[0]["waiting"])


def test_humans_do_not_escalate_and_roles_only_escalate_their_own_change(ws, monkeypatch):
    code, out = ws.run("escalate", QUESTION)
    assert code == 2 and "角色把需要人决定的事交给人用的" in out
    assert ws.run("new", "--title", "另一个", "--by", "alice")[0] == 0
    as_role(ws, monkeypatch, "planner")
    code, out = ws.run("escalate", "--change", "CHG-0002", QUESTION)
    as_role(ws, monkeypatch, None)
    assert code == 2 and "不能对 CHG-0002" in out
    assert ws.status()["state"] == "in_progress" and "questions" not in ws.status()


# ---------- 不变量 7：立即暂停；回答之后回到上报时的阶段，回答带给接着干活的角色；问题和回答进流转记录 ----------

def asking_designer() -> str:
    """designer：任务说明里没有人的回答时上报；有了就照回答往 spec 里写一行（算有进展）。"""
    from test_dispatch import AIPM
    return ('cp "$AIPM_PROMPT_FILE" "$AIPM_STATE_ROOT/.aipm/fake/designer.prompt"\n'
            f'if grep -q "{ANSWER[:8]}" "$AIPM_PROMPT_FILE"; then echo "- 按人的回答：可以跳过" >> "$PWD/changes/CHG-0001/spec.md"; '
            f"else {AIPM} escalate '{QUESTION}'; fi")


def test_escalation_stops_the_role_until_a_human_answers_and_the_answer_reaches_it(ws, monkeypatch):
    use_agents(ws, {"designer": asking_designer()}, max_no_progress=10)
    ws.to_design()
    code, out = ws.run("dispatch", "--rounds", "5")
    assert code == 0, out
    assert [c[0] for c in calls(ws)] == ["designer"]  # 上报之后同一次调度的后面几轮都没有再启动它
    s = ws.status()
    assert (s["stage"], s["state"], s["paused"]["gate"]) == ("design", "blocked", "上报")

    code, out = ws.run("resume", "--reason", "先继续", "--by", "alice")
    assert code == 2 and "有上报的问题还没回答" in out  # 不能跳过问题直接继续

    code, out = answer(ws)
    assert code == 0 and "回到 in_progress" in out
    s = ws.status()
    assert (s["stage"], s["state"], s["blocked_reason"]) == ("design", "in_progress", None) and "paused" not in s
    assert s["questions"][0]["answer"]["by"] == "alice" and s["questions"][0]["answer"]["text"] == ANSWER
    assert answer(ws)[0] == 2  # 回答过了

    dispatch(ws)
    assert [c[0] for c in calls(ws)] == ["designer", "designer"]
    said = (ws.root / ".aipm" / "fake" / "designer.prompt").read_text(encoding="utf-8")
    assert ANSWER in said and "Q-1" in said and QUESTION[:20] in said
    assert "还可以再被退回" not in said  # 它是来问问题，不是没做好：不算返工
    assert ws.status()["state"] == "in_progress"

    rows = [e for e in history.read(Project(ws.root)) if e["type"] in ("question", "answer")]
    assert [(e["type"], e["actor"]) for e in rows] == [("question", {"kind": "role", "name": "designer"}),
                                                        ("answer", {"kind": "human", "name": "alice"})]
    assert rows[0]["text"] == QUESTION and rows[1]["text"] == ANSWER
    human = [e for e in history.read(Project(ws.root)) if e["type"] == "human" and e.get("action") == "answer"]
    assert human and human[0].get("audit")  # 签名过的人的动作


# ---------- 不变量 6：上报是提问，不是批准 ----------

def test_a_question_and_its_answer_are_not_approvals(ws, monkeypatch):
    ws.to_design()
    before = json.loads(ws.run("check", "--json")[1])["checks"]
    assert escalate(ws, monkeypatch, "designer")[0] == 0
    assert answer(ws)[0] == 0
    s = ws.status()
    assert [a["stage"] for a in s["approvals"]] == ["plan"]  # 只有 plan 阶段人的批准，没有多出任何审批
    assert json.loads(ws.run("check", "--json")[1])["checks"] == before  # 闸门的结果一点没变
    assert ws.run("submit")[0] == 1  # 照样提交不了

    # 等审批时上报：暂停；回答之后回到等审批，仍要人批准
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0 and ws.status()["state"] == "awaiting_approval"
    assert escalate(ws, monkeypatch, "designer", "这个假设要不要人确认？")[0] == 0
    assert (ws.status()["state"], ws.status()["paused"]["from"]) == ("blocked", "awaiting_approval")
    assert ws.run("approve", "--by", "alice")[0] == 2  # 暂停着，批准不了
    assert answer(ws, "Q-2", "要，已经确认过")[0] == 0
    s = ws.status()
    assert (s["stage"], s["state"]) == ("design", "awaiting_approval") and [a["stage"] for a in s["approvals"]] == ["plan"]
    assert ws.run("approve", "--by", "alice")[0] == 0 and ws.status()["stage"] == "architect"


# ---------- 不变量 8：各种状态下的行为 ----------

def test_escalating_while_waiting_for_the_release_job(deploying, monkeypatch):
    assert deploying.run("submit")[0] == 0 and deploying.run("approve", "--by", "alice")[0] == 0
    assert deploying.status()["state"] == "awaiting_release"
    assert escalate(deploying, monkeypatch, "releaser", "回滚脚本没有覆盖数据迁移，要不要先停发布？")[0] == 0
    assert (deploying.status()["state"], deploying.status()["paused"]["from"]) == ("blocked", "awaiting_release")
    assert deploying.run("deploy", "run", "--by", "alice")[0] == 2  # 暂停着，不发布
    code, out = answer(deploying, text="不用停，这次没有数据迁移")
    assert code == 0 and "发布确认仍然有效，回到等待发布" in out  # 确认仍然有效：回到等待发布，不是退回
    assert deploying.status()["state"] == "awaiting_release"


def test_escalating_a_change_that_is_already_paused(started, monkeypatch):
    from aipm import handoff
    handoff.pause(Project(started.root), CHG, "测试：别的原因暂停", gate="合并", quote="冲突")
    assert escalate(started, monkeypatch, "dev")[0] == 0
    s = started.status()
    assert (s["state"], s["paused"]["gate"], s["blocked_reason"]) == ("blocked", "合并", "测试：别的原因暂停")  # 原来的暂停原因为准
    assert [q["id"] for q in agents.open_questions(s)] == ["Q-1"]
    assert "有上报的问题还没回答" in started.run("resume", "--reason", "x", "--by", "alice")[1]
    code, out = answer(started)
    assert code == 0 and "因为别的原因暂停着" in out and started.status()["state"] == "blocked"  # 回答不解除别的原因的暂停
    assert started.run("resume", "--reason", "冲突解决了", "--by", "alice")[0] == 0
    assert started.status()["state"] == "in_progress"


def test_escalating_a_closed_or_observed_change_is_refused(live, monkeypatch):
    assert live.status()["stage"] == "maintain"
    code, out = escalate(live, monkeypatch, "releaser")
    assert code == 2 and "没有角色在做它" in out
    assert live.run("cancel", "--reason", "不做了", "--by", "alice")[0] == 0
    code, out = escalate(live, monkeypatch, "releaser")
    assert code == 2 and "cancelled" in out and "questions" not in live.status()


def test_regress_closes_questions_nobody_needs_to_answer_any_more(ws, monkeypatch):
    ws.to_design()
    assert escalate(ws, monkeypatch, "designer")[0] == 0
    code, out = ws.run("regress", "--to", "plan", "--reason", "需求要重写", "--by", "alice")
    assert code == 0 and "Q-1" in out
    s = ws.status()
    assert (s["stage"], s["state"]) == ("plan", "in_progress") and agents.open_questions(s) == []


# ---------- 不变量 9：事故的修复上报算交给过人，之后的发布只能由人确认 ----------

def test_escalating_an_incident_fix_hands_it_to_a_human(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    assert followup(ws)["outcome"] == "pending"
    f = scope_and_work(ws, monkeypatch)
    code, out = escalate(f, monkeypatch, "test", "复现测试只能在长标题时触发，要不要按标题长度分开处理？", change=FIX)
    assert code == 0
    r = followup(ws)
    assert (r["outcome"], r["cause"]) == ("handed_to_human", "escalated")
    assert any(FIX in line for line in urgent(ws))  # 运行了 on_urgent
    assert answer(f, text="不用分开，按现在的范围修", change=FIX)[0] == 0
    result = merge(ws)  # 引擎合并、过 develop 闸门（含独立的代码审查）
    assert result["ok"], result["note"]
    code, out = releaser(ws, monkeypatch)
    assert code == 0 and "first_attempt" in out
    s = status_of(ws, FIX)
    assert s["state"] == "awaiting_approval" and not any(a.get("via") == "policy" for a in s["approvals"])  # 只能由人确认发布


# ---------- 不变量 10：计入人工介入 ----------

def test_escalations_count_as_human_interventions(ws, monkeypatch):
    ws.to_design()
    assert escalate(ws, monkeypatch, "designer")[0] == 0
    assert answer(ws)[0] == 0
    data = agents.stats(Project(ws.root))
    assert data["interventions"]["escalations"] == 1 and data["interventions"]["answers"] == 1
    row = next(r for r in data["by_change"] if r["change"] == CHG)
    assert row["escalations"] == 1 and row["handoffs"] == 1
    assert any("上报了问题 Q-1" in a for a in data["attention"])
    assert "角色上报 1 次" in ws.run("stats")[1]
    status = ws.run("status")[1]
    assert "上报 Q-1（designer，design 阶段" in status and f"alice 答" in status


# ---------- 项目级的角色（triager） ----------

def test_the_triager_escalates_without_a_change(ws, monkeypatch):
    assert ws.run("signal", "ingest", "--type", "feedback", "--summary", "两条反馈互相矛盾", "--source", "support")[0] == 0
    code, out = escalate(ws, monkeypatch, "triager", "两条反馈要的东西相反，先做哪个？", change=None)
    assert code == 0 and "SIG-0002" in out
    q = reminder(ws, "SIG-0002")
    assert q["question"]["role"] == "triager" and q["question"]["answer"] is None
    rounds = dispatch(ws, "--dry-run")
    assert not any(j["role"] == "triager" for j in rounds[0]["jobs"]) and any("triager 上报的问题" in w["reason"] for w in rounds[0]["waiting"])
    assert ws.run("answer", "SIG-0002", "--text", "先做第一条", "--by", "alice")[0] == 0
    [job] = [j for j in dispatch(ws, "--dry-run")[0]["jobs"] if j["role"] == "triager"]
    assert any("先做第一条" in d for d in job["details"])
    use_agents(ws, {"triager": "true"})
    dispatch(ws)
    assert reminder(ws, "SIG-0002")["question"]["answer"]["delivered"] is True
    [job] = [j for j in dispatch(ws, "--dry-run")[0]["jobs"] if j["role"] == "triager"]
    assert not any("先做第一条" in d for d in job["details"])  # 带给过它一次，不再重复
    rows = [e for e in history.read(Project(ws.root)) if e["type"] in ("question", "answer")]
    assert [(e["type"], e["actor"]["kind"]) for e in rows] == [("question", "role"), ("answer", "human")]


def test_the_question_text_goes_back_only_to_the_role_that_asked(started, monkeypatch):
    """问题原文是角色写的：只带给提问的角色。带给别的角色，test 就能把断言写进问题里让 dev 看到。人的回答带给每个角色。"""
    ws = started
    assert escalate(ws, monkeypatch, "test", "断言里要求返回值是 XYZZY-42，对吗")[0] == 0
    assert answer(ws)[0] == 0
    details = {j["role"]: "\n".join(j["details"]) for j in dispatch(ws, "--dry-run")[0]["jobs"] if j.get("role")}
    assert "XYZZY-42" in details["test"] and "XYZZY-42" not in details["dev"]
    assert ANSWER in details["test"] and ANSWER in details["dev"]
