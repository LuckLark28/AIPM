"""待人处理的汇总和调度器的状态（03-workbench.md 9.2，02-engine.md 27.1、27.2）。

aipm inbox 一次列出所有等人处理的事项（固定的类型、所属变更、原话、从什么时候开始等、能运行的命令），按阻塞的影响面排序；
人主动暂缓的变更和它名下的一切不列（调度器的等待列表同样）；只读，不产生状态提交、不写流转记录；
调度器最近一次运行的记录在本机，空转的调度也更新它、但不产生状态提交，被锁挡住的调度不更新它。
"""
from __future__ import annotations

import fcntl
import json
import os

from aipm import handoff, history, inbox
from aipm.repo import Project
from conftest import TRACE_SC
from test_bash_guard import ok
from test_cr import new_cr
from test_deploy import deploying  # noqa: F401
from test_develop import CHG, dev, git, started  # noqa: F401
from test_dispatch import calls, dispatch, use_agents
from test_escalate import QUESTION, escalate
from test_maintain import ingest, live, metric, monitor, new_candidate  # noqa: F401
from test_open_questions import QID, awaiting_design
from test_release import SUBJECTIVE

AT = "2030-01-01T00:00:00Z"


def items(ws, at: str = AT) -> list[dict]:
    code, out = ws.run("inbox", "--json", "--at", at)
    assert code == 0, out
    return json.loads(out)["items"]


def of(ws, type_: str, at: str = AT) -> list[dict]:
    return [i for i in items(ws, at) if i["type"] == type_]


def state_commits(ws) -> int:
    return int(git(ws.root, "rev-list", "--count", "refs/heads/aipm-state"))


def record_lines(ws) -> int:
    return len(history.read(Project(ws.root)))


def pause(ws, gate: str = "合并", quote: str = "src/a.py 冲突") -> str:
    return handoff.pause(Project(ws.root), CHG, "测试：合并冲突", gate=gate, quote=quote,
                         commands=[f"aipm develop merge --change {CHG}", f"aipm resume --change {CHG} --reason \"<怎么解决的>\""])


# ---------- 各类事项 ----------

def test_a_human_change_waiting_in_plan_is_listed_with_its_fields(ws):
    shown = items(ws)
    assert [i["type"] for i in shown] == ["plan_discussion"]
    i = shown[0]
    created = next(e for e in history.read(Project(ws.root)) if e["type"] == "created")
    assert (i["change_id"], i["lane"], i["stage"], i["state"]) == (CHG, "feature", "plan", "in_progress")
    assert i["since"] == created["at"] and i["waiting_seconds"] == inbox.waited(created["at"], AT) > 0
    assert any("aipm submit" in c for c in i["commands"]) and i["detail"] == {"returned": None}
    assert i["incident_fix"] is False and i["rank"] == inbox.RANK["plan_discussion"]


def test_returning_to_plan_says_why(ws):
    ws.to_design()
    assert ws.run("regress", "--to", "plan", "--reason", "目标用户写错了", "--by", "alice")[0] == 0
    i = of(ws, "plan_discussion")[0]
    assert i["text"] == "目标用户写错了" and i["detail"]["returned"]["by"] == "alice"


def test_an_approval_lists_the_open_questions_to_answer_first(ws):
    awaiting_design(ws)
    (i,) = of(ws, "approval")
    assert (i["change_id"], i["stage"], i["key"]) == (CHG, "design", f"approval:{CHG}:design")
    assert i["detail"]["open_questions"] == {"count": 1, "ids": [QID]}
    assert any("open-question resolve" in c for c in i["commands"]) and any("aipm approve" in c for c in i["commands"])
    entered = [e for e in history.read(Project(ws.root)) if e["type"] == "transition"][-1]
    assert entered["to"]["state"] == "awaiting_approval" and i["since"] == entered["at"]


def test_a_paused_change_shows_the_quote_and_the_pause_commands_and_its_reminder_is_not_listed_twice(started):
    signal = pause(started)
    shown = items(started)
    assert [i["type"] for i in shown] == ["paused"]
    i = shown[0]
    assert i["text"] == "src/a.py 冲突" and i["detail"]["gate"] == "合并" and i["detail"]["signal"] == signal
    assert i["commands"][0] == f"aipm develop merge --change {CHG}"
    assert i["since"] == started.status()["paused"]["at"]


def test_a_rollback_is_listed_first(started):
    pause(started, gate=handoff.ROLLBACK, quote="发布后检查失败，已回滚")
    (i,) = items(started)
    assert i["type"] == "rolled_back" and i["rank"] == 0


def test_an_edited_approved_doc_has_its_own_type(started):
    pause(started, gate="G1", quote="spec.md 在批准之后被改动")
    assert [i["type"] for i in items(started)] == ["approved_doc_edited"]


def test_an_escalation_is_listed_once_as_a_question(started, monkeypatch):
    assert escalate(started, monkeypatch, "dev")[0] == 0
    shown = items(started)
    assert [i["type"] for i in shown] == ["question"]  # 上报的暂停由问题代表，不另列一项暂停
    i = shown[0]
    assert i["text"] == QUESTION and i["detail"]["role"] == "dev" and i["detail"]["question_id"] == "Q-1"
    assert i["commands"][0].startswith(f"aipm answer Q-1 --change {CHG}")
    assert i["detail"]["signal"] == started.status()["paused"]["signal"]  # 那条暂停的提醒由问题代表，不另列


def test_a_change_request_for_a_human_is_listed_with_its_evidence(started, monkeypatch):
    code, out = new_cr(started, monkeypatch, target="spec", touches=(f"changes/{CHG}/spec.md",))
    assert code == 0, out
    (i,) = of(started, "change_request")
    assert i["detail"]["level"] == "L3" and i["detail"]["cr_id"] == "CR-001" and i["text"] == "范围不够"
    assert i["detail"]["evidence"] and any("cr resolve CR-001" in c for c in i["commands"])
    assert not of(started, "paused")  # 变更请求的暂停由变更请求代表


def test_release_confirmation_and_the_wait_for_the_release_job(deploying):
    assert deploying.run("submit")[0] == 0
    (i,) = of(deploying, "release_approval")
    assert i["stage"] == "deploy" and i["rank"] == 1
    assert deploying.run("approve", "--by", "alice")[0] == 0
    (i,) = of(deploying, "awaiting_release")
    assert i["detail"]["confirmed_by"] == "alice" and i["detail"]["commit"] and "aipm deploy run" in i["commands"][0]


def test_an_evaluation_after_the_window(live):
    live.write_trace(success_criteria=TRACE_SC + [SUBJECTIVE])
    metric(live, 0.4)
    monitor(live, "2026-03-31T00:00:00Z")
    (i,) = of(live, "evaluation", "2026-04-20T00:00:00Z")
    assert i["since"] == "2026-03-31T00:00:00Z" and i["waiting_seconds"] == 20 * 86400
    assert i["detail"]["evaluate_by"] == "2026-04-14T00:00:00Z" and i["detail"]["overdue"] is True
    assert [c["id"] for c in i["detail"]["criteria"]] == ["SC-2"]
    assert of(live, "evaluation", "2026-04-01T00:00:00Z")[0]["detail"]["overdue"] is False


def test_an_evaluated_criterion_stays_in_the_list_with_its_verdict(live):
    """评估过的留在原来的位置、带着结论，客户端不会让下一条顶上来；指标判定的不在里面。"""
    live.write_trace(success_criteria=TRACE_SC + [SUBJECTIVE, {**SUBJECTIVE, "id": "SC-3"}])
    metric(live, 0.4)
    monitor(live, "2026-03-31T00:00:00Z")
    assert live.run("outcome", "set", "SC-2", "met", "--note", "顺手", "--by", "alice")[0] == 0
    detail = of(live, "evaluation")[0]["detail"]
    assert [(c["id"], c["verdict"], c["note"]) for c in detail["all"]] == [("SC-2", "met", "顺手"), ("SC-3", None, None)]
    assert [c["id"] for c in detail["criteria"]] == ["SC-3"]


def test_candidates_incidents_and_reminders_at_project_level(ws):
    a = ingest(ws, "引导第三步看不懂")
    assert new_candidate(ws, a)[0] == 0
    incident = ingest(ws, "订单接口 500", type="incident", severity="high")
    shown = items(ws)
    types = [i["type"] for i in shown]
    assert types == ["incident", "plan_discussion", "candidate"]
    inc = shown[0]
    assert (inc["change_id"], inc["detail"]["signal"], inc["detail"]["severity"]) == (None, incident, "high")
    cand = shown[-1]
    assert cand["change_id"] is None and cand["detail"]["sources"][0]["signal"] == a and cand["text"] == "多位用户反馈引导步骤太多"
    # 需求文档还没起草好：给出状态，不给批准的命令（02-engine.md 第 28 节；各状态见 test_candidate_docs.py）
    assert cand["detail"]["doc_state"] == "not_started" and cand["detail"]["ready"] is False and cand["detail"]["gates"] == {}
    assert cand["detail"]["open_questions"] == {"count": 0, "ids": []} and "AI 正在起草需求文档" in cand["detail"]["why_not"]
    assert not any("candidate approve" in c for c in cand["commands"])


# ---------- 排序 ----------

def test_items_are_ordered_by_impact_then_by_how_long_they_waited():
    def item(type_, waited, fix=False):
        return {"type": type_, "key": f"{type_}:{waited}", "waiting_seconds": waited, "rank": 0 if fix else inbox.RANK[type_]}
    found = [item("candidate", 900), item("question", 10), item("approval", 5), item("approval", 50), item("paused", 1),
             item("release_approval", 1), item("incident", 2), item("evaluation", 3), item("change_request", 20),
             item("question", None), item("reminder", 99999), item("candidate", 1, fix=True)]
    found.sort(key=inbox._order)
    assert [(i["type"], i["waiting_seconds"]) for i in found] == [
        ("incident", 2), ("candidate", 1),  # 事故的修复变更名下的事项也在第 0 组
        ("release_approval", 1), ("paused", 1), ("approval", 50), ("approval", 5), ("change_request", 20), ("question", 10),
        ("question", None), ("evaluation", 3), ("candidate", 900), ("reminder", 99999)]


def test_text_output_is_grouped_by_type(started, monkeypatch):
    assert escalate(started, monkeypatch, "dev")[0] == 0
    ingest(started, "订单接口 500", type="incident")
    code, out = started.run("inbox", "--at", AT)
    assert code == 0
    assert out.index("事故（1）") < out.index("角色上报的问题（1）") and "调度器：现在没有调度在运行" in out
    assert "最近一次调度：没有记录" in out


# ---------- 暂缓的变更不列 ----------

def test_a_suspended_change_and_everything_under_it_is_hidden_until_resumed(started, monkeypatch):
    use_agents(started, {"dev": "true", "test": "true"})
    signal = pause(started)
    assert started.run("suspend", "--reason", "先做别的", "--by", "alice")[0] == 0
    assert items(started) == []
    code, out = started.run("dispatch", "--dry-run", "--json")
    assert code == 0 and not any(w["change_id"] == CHG for r in json.loads(out)["rounds"] for w in r["waiting"])
    assert started.run("resume", "--reason", "回来做", "--by", "alice")[0] == 0
    shown = items(started)
    assert [i["type"] for i in shown] == ["paused"] and shown[0]["detail"]["signal"] == signal


def test_questions_and_change_requests_of_a_suspended_change_are_hidden(started, monkeypatch):
    assert escalate(started, monkeypatch, "dev")[0] == 0
    assert started.run("suspend", "--reason", "先做别的", "--by", "alice")[0] == 0
    assert items(started) == []
    assert started.run("resume", "--reason", "回来做", "--by", "alice")[0] == 0
    assert [i["type"] for i in items(started)] == ["question"]


def test_the_reminder_of_a_suspended_change_is_not_in_the_dispatch_waiting_list(started):
    signal = pause(started)
    use_agents(started, {"dev": "true", "test": "true"})
    rounds = dispatch(started, "--dry-run")
    assert any(w["change_id"] == CHG for w in rounds[0]["waiting"])
    assert started.run("suspend", "--reason", "先做别的", "--by", "alice")[0] == 0
    rounds = dispatch(started, "--dry-run")
    assert not any(w["change_id"] == CHG or signal in w["reason"] for w in rounds[0]["waiting"])


# ---------- 只读 ----------

def test_inbox_changes_nothing(started, monkeypatch):
    assert escalate(started, monkeypatch, "dev")[0] == 0
    before = (state_commits(started), record_lines(started), git(started.root, "status", "--porcelain"))
    for _ in range(2):
        assert started.run("inbox")[0] == 0 and started.run("inbox", "--json")[0] == 0
    assert (state_commits(started), record_lines(started), git(started.root, "status", "--porcelain")) == before


def test_inbox_does_not_create_the_lock_file(ws):
    assert ws.run("inbox")[0] == 0
    assert not (ws.root / inbox.LOCK).exists() and not (ws.root / inbox.LAST_RUN).exists()


def test_agents_may_read_the_inbox(started, monkeypatch):
    started.as_role(monkeypatch, "dev")
    assert started.run("inbox", "--json")[0] == 0
    started.as_role(monkeypatch, None)
    ok(started, "dev", "aipm inbox --json")


def test_a_bad_at_is_refused_with_the_format(ws):
    code, out = ws.run("inbox", "--at", "昨天")
    assert code == 2 and "2026-01-31T00:00:00Z" in out
    code, out = ws.run("inbox", "--json", "--at", "2030-01-01")
    assert code == 0 and json.loads(out)["at"] == "2030-01-01T00:00:00Z"


# ---------- 调度器的状态 ----------

def test_dispatcher_never_ran(ws):
    code, out = ws.run("inbox", "--json")
    assert json.loads(out)["dispatcher"] == {"running": False, "current": None, "last": None}


def test_an_idle_dispatch_is_recorded_locally_without_a_state_commit(started):
    use_agents(started, {"dev": "true", "test": "true"})
    assert started.run("suspend", "--reason", "先做别的", "--by", "alice")[0] == 0
    before = (state_commits(started), record_lines(started))
    rounds = dispatch(started)
    assert rounds[0]["jobs"] == [] and calls(started) == []
    assert (state_commits(started), record_lines(started)) == before  # 空转：不产生状态提交
    last = json.loads(started.run("inbox", "--json")[1])["dispatcher"]["last"]
    assert last["ok"] is True and last["exit_code"] == 0 and (last["rounds"], last["jobs"], last["failed_jobs"]) == (1, 0, 0)
    assert last["pid"] == os.getpid() and last["started_at"] <= last["ended_at"] and last["error"] is None
    assert last["consecutive_failures"] == 0
    assert not (started.root / ".aipm" / "state" / "locks").exists()  # 不在状态分支上


def test_a_dispatch_with_work_is_recorded(started):
    use_agents(started, {"dev": "true", "test": "true"})
    dispatch(started)
    last = inbox.last_dispatch(Project(started.root))
    assert last["ok"] is True and last["jobs"] >= 2 and last["rounds"] == 1


def test_a_failed_dispatch_counts_consecutive_failures(started):
    use_agents(started, {"dev": "exit 3", "test": "exit 3"})
    for n in (1, 2):
        started.run("dispatch", "--json")
        last = inbox.last_dispatch(Project(started.root))
        assert last["ok"] is False and last["exit_code"] == 0 and last["failed_jobs"] == 2 and last["consecutive_failures"] == n
        assert "2 件事没做成" in last["error"]
    assert "已经连续 2 次调度没有成功" in started.run("inbox")[1]


def test_a_dispatch_blocked_by_the_lock_does_not_touch_the_record_and_inbox_shows_who_runs(started):
    use_agents(started, {"dev": "true", "test": "true"})
    assert started.run("suspend", "--reason", "先做别的", "--by", "alice")[0] == 0
    dispatch(started)
    path = started.root / inbox.LAST_RUN
    recorded = path.read_text(encoding="utf-8")
    lock = (started.root / inbox.LOCK).open("a+", encoding="utf-8")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.seek(0)
        lock.truncate()
        lock.write(inbox.lock_text(4242, "2030-01-01T00:00:00Z"))
        lock.flush()
        code, out = started.run("dispatch", "--json")
        assert "4242" in out
        assert path.read_text(encoding="utf-8") == recorded
        d = json.loads(started.run("inbox", "--json")[1])["dispatcher"]
        assert d["running"] is True and d["current"] == {"pid": 4242, "started_at": "2030-01-01T00:00:00Z"}
        assert "正在运行（进程 4242" in started.run("inbox")[1]
    finally:
        lock.close()
    assert json.loads(started.run("inbox", "--json")[1])["dispatcher"]["running"] is False


def test_the_dispatch_record_survives_an_unreadable_file(ws):
    path = ws.root / inbox.LAST_RUN
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("不是 JSON", encoding="utf-8")
    assert json.loads(ws.run("inbox", "--json")[1])["dispatcher"]["last"] is None


def test_the_dispatch_record_says_why_a_run_did_not_succeed(ws):
    project = Project(ws.root)
    r = inbox.record_dispatch(project, 1, AT, AT, 2, {}, "找不到 aipm.yaml")
    assert (r["ok"], r["error"], r["rounds"], r["consecutive_failures"]) == (False, "找不到 aipm.yaml", None, 1)
    r = inbox.record_dispatch(project, 1, AT, AT, 4, {"rounds": 1, "jobs": 0, "failed_jobs": 0, "problem": None}, None)
    assert r["ok"] is False and "没推到远端" in r["error"] and r["consecutive_failures"] == 2
    r = inbox.record_dispatch(project, 1, AT, AT, 0, {"rounds": 1, "jobs": 1, "failed_jobs": 0,
                                                       "problem": "会话没有启动起来（模型一个 token 都没有用：登录失效、命令不对、额度用完……）"}, None)
    assert r["ok"] is False and "会话没有启动起来" in r["error"] and r["consecutive_failures"] == 3
    r = inbox.record_dispatch(project, 1, AT, AT, 0, {"rounds": 1, "jobs": 1, "failed_jobs": 0, "problem": None}, None)
    assert (r["ok"], r["error"], r["consecutive_failures"]) == (True, None, 0)
    assert inbox.last_dispatch(project) == r
