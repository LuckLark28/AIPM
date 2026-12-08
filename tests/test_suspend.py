"""人主动暂缓和恢复（03-workbench.md 9.1，02-engine.md 19.7）：只在上线之前、只能由人做；复用交给人的机制，
暂停的原因是“暂缓”；不关工作区，什么计数都不清；恢复回到暂缓之前的状态，各角色新开会话。"""
from __future__ import annotations

import json
import subprocess
import sys
import time

import yaml

from aipm import agents, guard, handoff, history, review
from aipm.repo import Project
from conftest import SPEC_BODY, signing_key
from test_bash_guard import who
from test_cr import new_cr
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_dispatch import calls, dispatch, use_agents
from test_escalate import escalate
from test_maintain import live  # noqa: F401

REASON = "先上更重要的需求，下个月再做"


def suspend(ws, reason: str = REASON, *extra) -> tuple[int, str]:
    return ws.run("suspend", "--reason", reason, "--by", "alice", *extra)


def resume(ws, reason: str = "可以接着做了", *extra) -> tuple[int, str]:
    return ws.run("resume", "--reason", reason, "--by", "alice", *extra)


def status_json(ws) -> dict:
    code, out = ws.run("status", "--json", "--change", ws.change)
    assert code == 0, out
    return json.loads(out)["changes"][0]


def events(ws, type_: str) -> list[dict]:
    return [e for e in history.read(Project(ws.root)) if e.get("type") == type_ and e.get("change") == ws.change]


def set_counters(ws) -> None:
    """测试的修复次数、返工次数、熔断计数、无进展次数、会话、费用：都设成非零，经过引擎保存状态的途径。"""
    project = Project(ws.root)
    with project.change(ws.change).locked_status() as s:
        s["tests"]["TS-01"].update(status="failing", fix_attempts=2, reset_used=True)
        s["rework"] = {"dev": {"attempts": 1, "kind": "tests", "reasons": ["TS-01 没过"], "reset_used": True}}
        s["change_requests"]["l2_plus_count"] = 2
    state = agents.load_state(project)
    state[f"{ws.change}:dev:tasks"] = {"runs": 3, "no_progress": 1, "session": "old-session", "ended_at": "2026-01-01T00:00:00Z",
                                       "last": {"exit": 0, "timed_out": False, "progressed": False, "log": "", "started_at": "2026-01-01T00:00:00Z"}}
    state.setdefault("_cost", {})[ws.change] = 1.25
    agents.save_state(project, state)


# ---------- 各种原状态：暂缓再恢复，回到原状态 ----------

def test_suspending_work_in_progress_and_resuming_keeps_every_counter(started):
    set_counters(started)
    change = Project(started.root).change(CHG)
    reviews = review.load(change, "plan")
    before = started.status()
    assert before["state"] == "in_progress"

    code, out = suspend(started)
    assert code == 0 and "暂缓了这个变更" in out and "没有会话在运行" in out and "工作区和分支都留着" in out
    s = started.status()
    assert (s["stage"], s["state"]) == ("develop", "blocked")
    p = s["paused"]
    assert (p["gate"], p["key"], p["from"], p["by"], p["signal"]) == (handoff.SUSPENDED, handoff.SUSPENDED_KEY, "in_progress", "alice", None)
    assert p["quote"] == REASON and "held" not in p
    assert not list(started.state.glob("signals/SIG-*.yaml"))  # 暂缓不发提醒
    assert started.wt("dev").is_dir() and git(started.root, "rev-parse", "--verify", f"chg/{CHG}")  # 工作区和分支都在
    shown = status_json(started)
    assert shown["suspended"] is True and shown["running_sessions"] == [] and shown["paused"]["gate"] == "暂缓"
    assert "已暂缓：alice" in started.run("status")[1]

    code, out = resume(started)
    assert code == 0 and "回到 in_progress" in out and "计数都没有清" in out
    s = started.status()
    assert s["state"] == "in_progress" and "paused" not in s and s["blocked_reason"] is None
    # 什么计数都不清
    assert s["tests"]["TS-01"] == {"status": "failing", "fix_attempts": 2, "disputes": 0, "reset_used": True}
    assert s["rework"]["dev"]["attempts"] == 1 and s["rework"]["dev"]["reset_used"] is True
    assert s["change_requests"]["l2_plus_count"] == 2
    assert review.load(change, "plan") == reviews  # 审查轮数没有从头计（没有调 review.reset_rounds）
    state = agents.load_state(Project(started.root))
    entry = state[f"{CHG}:dev:tasks"]
    assert entry["no_progress"] == 1 and entry["runs"] == 3  # 无进展次数还在
    assert "session" not in entry and "ended_at" not in entry  # 会话编号清了：各角色新开会话
    assert state["_cost"][CHG] == 1.25  # 累计费用还在
    assert state["_fresh"][CHG]["why"] == "suspended"
    assert status_json(started)["suspended"] is False
    # 流转记录：暂缓、恢复各一条，人的动作两条，状态变化可以重放
    assert [e["before"] for e in events(started, "suspend")] == ["in_progress"]
    assert [e["before"] for e in events(started, "unsuspend")] == ["in_progress"]
    acts = [(e["action"], e.get("operation")) for e in events(started, "human")][-2:]
    assert acts == [("suspend", None), ("resume", "unsuspend")]
    assert "pause" not in [e["type"] for e in history.read(Project(started.root))]  # 不算引擎交给人
    assert started.run("verify")[0] == 0


def test_resume_after_a_handoff_still_clears_the_counters(started):
    """原来的 resume（引擎交给人、人处理了原因之后继续）照旧清零：只有暂缓之后的恢复不清。"""
    set_counters(started)
    handoff.pause(Project(started.root), CHG, "测试：合并冲突", gate=handoff.MERGE, quote="冲突")
    assert resume(started)[0] == 0
    s = started.status()
    assert s["tests"]["TS-01"]["fix_attempts"] == 0 and s["rework"]["dev"]["attempts"] == 0
    state = agents.load_state(Project(started.root))
    assert "no_progress" not in state[f"{CHG}:dev:tasks"] and CHG not in state["_cost"]
    assert state["_fresh"][CHG]["why"] == "resume"


def test_waiting_for_approval_comes_back_to_waiting_for_approval(deploying):
    assert deploying.run("submit")[0] == 0 and deploying.status()["state"] == "awaiting_approval"
    assert suspend(deploying)[0] == 0
    # 暂缓期间只能在特定状态下做的命令都拒绝，并说清楚先 aipm resume
    for argv in (("approve", "--by", "alice"), ("reject", "--reason", "x", "--by", "alice"), ("submit",)):
        code, out = deploying.run(*argv)
        assert code == 2 and "已暂缓" in out and "aipm resume" in out, (argv, out)
    code, out = resume(deploying)
    assert code == 0 and "回到等审批" in out
    assert deploying.status()["state"] == "awaiting_approval"
    assert deploying.run("approve", "--by", "alice")[0] == 0 and deploying.status()["state"] == "awaiting_release"


def test_waiting_for_the_release_job_comes_back_when_the_confirmation_still_holds(deploying):
    assert deploying.run("submit")[0] == 0 and deploying.run("approve", "--by", "alice")[0] == 0
    assert suspend(deploying)[0] == 0
    assert deploying.status()["paused"]["from"] == "awaiting_release"
    code, out = deploying.run("deploy", "run", "--by", "alice")
    assert code == 2 and "已暂缓" in out and "aipm resume" in out
    assert dispatch(deploying, "--dry-run")[0]["jobs"] == []  # 按策略确认的也不会被调度器发布
    code, out = resume(deploying)
    assert code == 0 and "发布确认仍然有效，回到等待发布" in out
    assert deploying.status()["state"] == "awaiting_release"


def test_a_confirmation_that_no_longer_holds_is_voided_on_resume(deploying):
    assert deploying.run("submit")[0] == 0 and deploying.run("approve", "--by", "alice")[0] == 0
    assert suspend(deploying)[0] == 0
    commit_file(deploying.work, "src/onboarding/impl.txt", "暂缓期间又改了实现", "changed\n")
    code, out = resume(deploying)
    assert code == 0 and "之前的发布确认已经作废" in out
    s = deploying.status()
    assert (s["stage"], s["state"]) == ("deploy", "in_progress")


def test_a_review_made_stale_while_suspended_is_caught_when_approving(ws):
    """等审批时暂缓，期间文档被改过：恢复回到等审批；批准时照常在现在的内容上重新运行闸门，审查作废就不直接批准：
    签名先记下，等重新审查通过才生效（03-workbench.md 9.4）。暂缓期间待定问题也不能回答。"""
    ws.to_design_filled()
    ws.write_body("spec.md", SPEC_BODY.replace("- [ ]", "- [ ] 引导要不要支持跳过？"))
    ws.review_pass("spec")
    assert ws.run("submit")[0] == 0 and ws.status()["state"] == "awaiting_approval"
    assert suspend(ws)[0] == 0
    listed = json.loads(ws.run("open-question", "list", "--json")[1])
    assert listed["can_resolve"] is False and "已暂缓" in listed["why_not"]
    qid = listed["questions"][0]["id"]
    code, out = ws.run("open-question", "resolve", qid, "--text", "要", "--by", "alice")
    assert code == 2 and "已暂缓" in out and "aipm resume" in out
    ws.write_body("spec.md", SPEC_BODY.replace("- [ ]", "- [x] 引导要不要支持跳过？要").replace("共三步", "共五步"))
    assert resume(ws)[0] == 0 and ws.status()["state"] == "awaiting_approval"
    # 9.4 之前这里批准被拒绝（退出码 1、D4）。现在审查作废照样被发现，但批准不再被拒：签名先记下（rereview 是 waiting），
    # 状态和阶段都不变，引擎请审查者重新审查
    code, out = ws.run("approve", "--by", "alice")
    s = ws.status()
    assert code == 0 and (s["stage"], s["state"], s["rereview"]["state"]) == ("design", "awaiting_approval", "waiting"), out
    assert review.load(Project(ws.root).change(CHG), "spec")["status"] == "待审查"


def test_a_change_already_waiting_for_a_human_keeps_its_pause(started, monkeypatch):
    """已经停下来等人的也可以暂缓：原来的暂停记录整个存起来，恢复后原样放回去；暂缓期间上报的问题不能回答，
    恢复后照旧等人回答（原来的 resume 规则：有没回答的问题时拒绝）。"""
    handoff.pause(Project(started.root), CHG, "测试：合并冲突", gate=handoff.MERGE, quote="冲突的文件 a.txt")
    assert escalate(started, monkeypatch, "dev")[0] == 0
    original = started.status()
    assert suspend(started)[0] == 0
    s = started.status()
    assert s["paused"]["gate"] == "暂缓" and s["paused"]["from"] == "blocked"
    assert s["paused"]["held"] == {"paused": original["paused"], "blocked_reason": original["blocked_reason"]}
    assert "暂缓之前的暂停（恢复后照旧等人处理）：合并" in started.run("status")[1]
    code, out = started.run("answer", "Q-1", "--change", CHG, "--text", "x", "--by", "alice")
    assert code == 2 and "已暂缓" in out
    code, out = resume(started)
    assert code == 0 and "原来的暂停原因照旧" in out
    s = started.status()
    assert (s["state"], s["paused"], s["blocked_reason"]) == ("blocked", original["paused"], original["blocked_reason"])
    assert [q["id"] for q in agents.open_questions(s)] == ["Q-1"]
    assert "有上报的问题还没回答" in resume(started)[1]
    assert started.run("answer", "Q-1", "--change", CHG, "--text", "x", "--by", "alice")[0] == 0
    assert resume(started)[0] == 0 and started.status()["state"] == "in_progress"


def test_a_change_request_waiting_for_a_human_waits_again_after_resume(started, monkeypatch):
    code, out = new_cr(started, monkeypatch, target="spec", touches=(f"changes/{CHG}/spec.md",))
    assert code == 0 and started.status()["blocked_reason"] == "CR-001"
    assert suspend(started)[0] == 0
    code, out = started.run("cr", "resolve", "CR-001", "--reject", "--reason", "x", "--by", "alice")
    assert code == 2 and "已暂缓" in out and "恢复之后处理" in out
    assert resume(started)[0] == 0
    s = started.status()
    assert (s["state"], s["paused"]["key"], s["blocked_reason"]) == ("blocked", "CR-001", "CR-001")
    assert started.run("cr", "resolve", "CR-001", "--reject", "--reason", "按原 spec 做", "--by", "alice")[0] == 0
    assert started.status()["state"] == "in_progress"


# ---------- 什么时候不能暂缓、谁不能暂缓 ----------

def test_suspending_after_go_live_or_twice_is_refused(live):
    assert live.status()["stage"] == "maintain"
    code, out = suspend(live)
    assert code == 2 and "已经上线" in out and "plan 到 deploy" in out
    assert live.run("cancel", "--reason", "不做了", "--by", "alice")[0] == 0
    code, out = suspend(live, REASON, "--change", CHG)
    assert code == 2 and "已经是 cancelled" in out


def test_suspending_twice_is_refused_and_resuming_twice_is_refused(started):
    assert suspend(started)[0] == 0
    code, out = suspend(started)
    assert code == 2 and "已经暂缓了" in out
    assert resume(started)[0] == 0
    code, out = resume(started)
    assert code == 2 and "没有被暂停" in out


def test_agents_cannot_suspend(started, monkeypatch):
    for role in ("dev", "architect", "releaser", "planner"):
        assert guard.decide_bash(who(started, role), f"aipm suspend --change {CHG} --reason x") is not None
        assert guard.decide_bash(who(started, role), "aipm suspend --reason x") is not None
    started.as_role(monkeypatch, "dev")
    code, out = started.run("suspend", "--reason", "x")
    started.as_role(monkeypatch, None)
    assert code == 2 and "只能由人执行" in out and started.status()["state"] == "in_progress"


def test_an_approver_without_suspend_in_can_cannot_suspend(started):
    config = started.root / "aipm.yaml"
    _, pub = signing_key()
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("  approvers:", f'  approvers:\n    - name: pm\n      key: "{pub}"\n      can: [approve, resume]', 1),
                      encoding="utf-8")
    code, out = started.run("suspend", "--reason", "x", "--by", "pm")
    assert code == 2 and "没有被授权执行 suspend" in out and started.status()["state"] == "in_progress"


def test_a_suspended_change_refuses_escalations_and_change_requests(started, monkeypatch):
    assert suspend(started)[0] == 0
    code, out = escalate(started, monkeypatch, "dev")
    assert code == 2 and "已被人暂缓" in out and "questions" not in started.status()
    code, out = new_cr(started, monkeypatch)
    assert code == 2 and "已暂缓" in out


def test_a_suspended_change_can_only_be_resumed_or_cancelled(ws):
    """暂缓期间不能退回、不能改通道（都可能让角色重新开工）；恢复之后可以。废弃随时可以。"""
    ws.to_design()
    assert suspend(ws)[0] == 0
    code, out = ws.run("regress", "--to", "plan", "--reason", "需求要重写", "--by", "alice")
    assert code == 2 and "已暂缓" in out and "恢复之后再退回" in out
    code, out = ws.run("lane", "set", "critical", "--reason", "涉及支付", "--by", "alice")
    assert code == 2 and "已暂缓" in out and "恢复之后再改" in out
    s = ws.status()
    assert (s["stage"], s["state"], s["lane"]) == ("design", "blocked", "feature") and s["paused"]["key"] == "suspended"
    assert ws.run("resume", "--reason", "继续", "--by", "alice")[0] == 0
    assert ws.run("regress", "--to", "plan", "--reason", "需求要重写", "--by", "alice")[0] == 0
    s = ws.status()
    assert (s["stage"], s["state"]) == ("plan", "in_progress") and "paused" not in s
    assert suspend(ws)[0] == 0
    assert ws.run("cancel", "--reason", "不做了", "--by", "alice")[0] == 0
    assert ws.status()["state"] == "cancelled"


# ---------- 调度器和收尾中 ----------

def test_the_scheduler_starts_nothing_for_a_suspended_change(started):
    use_agents(started, {"dev": "echo x >> note.txt", "test": "echo x >> note.txt"})
    assert suspend(started)[0] == 0
    rounds = dispatch(started)
    # 暂缓的变更不在等待列表里（03-workbench.md 9.2：它名下的一切都不列，恢复之后重新列出）
    assert rounds[0]["jobs"] == [] and not any(w.get("change_id") == CHG for w in rounds[0]["waiting"])
    assert calls(started) == []
    assert resume(started)[0] == 0
    dispatch(started)
    assert sorted(c[0] for c in calls(started)) == ["dev", "test"]


def test_status_shows_the_sessions_still_winding_down(started):
    """暂缓之后正在运行的会话跑完当前这一次：状态里读得出还有哪些会话在运行（launch 在运行期间锁着这件事的锁文件）。"""
    lock = started.root / ".aipm" / "agents" / "locks" / f"{CHG}_dev_tasks.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    info = json.dumps({"key": f"{CHG}:dev:tasks", "role": "dev", "unit": "dev", "started_at": "2026-12-07T10:00:00Z", "pid": 1})
    holder = subprocess.Popen([sys.executable, "-c",
                               "import fcntl, sys, time\n"
                               f"f = open({str(lock)!r}, 'a+'); fcntl.flock(f, fcntl.LOCK_EX); f.seek(0); f.truncate(); f.write({info!r}); f.flush()\n"
                               "print('locked', flush=True); time.sleep(60)"], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        code, out = suspend(started)
        assert code == 0 and "还有 1 个会话在运行（dev）" in out
        shown = status_json(started)
        assert shown["suspended"] is True
        assert shown["running_sessions"] == [{"key": f"{CHG}:dev:tasks", "role": "dev", "unit": "dev",
                                              "started_at": "2026-12-07T10:00:00Z", "pid": 1}]
        assert "收尾中：还有 1 个会话在运行（dev，2026-12-07T10:00:00Z 开始）" in started.run("status")[1]
    finally:
        holder.kill()
        holder.wait()
    deadline = time.time() + 5
    while status_json(started)["running_sessions"] and time.time() < deadline:
        time.sleep(0.05)
    assert status_json(started)["running_sessions"] == []
    assert "没有会话在运行" in started.run("status")[1]


def test_the_session_lock_file_says_which_session_is_running(started):
    copy = 'cat "$AIPM_STATE_ROOT/.aipm/agents/locks/' + CHG + '_dev_tasks.lock" > "$AIPM_STATE_ROOT/.aipm/fake/lock.json"'
    use_agents(started, {"dev": copy, "test": "true"})
    dispatch(started, "--role", "dev")
    seen = json.loads((started.root / ".aipm" / "fake" / "lock.json").read_text(encoding="utf-8"))
    assert (seen["key"], seen["role"], seen["unit"]) == (f"{CHG}:dev:tasks", "dev", "dev") and seen["started_at"]


def test_a_session_that_was_still_running_when_suspended_is_not_continued(started):
    """暂缓时还在收尾的会话在恢复之后才结束：不留下它的会话编号，之后新开。"""
    project = Project(started.root)
    job = agents.Job(f"{CHG}:architect:apply-CR-001", "agent", "architect", CHG, started.work, "落实")
    result = {"ok": True, "progressed": True, "exit": 0, "timed_out": False, "log": "", "started_at": "2026-01-01T00:00:00Z",
              "ended_at": "2026-12-31T00:00:00Z", "session": "still-running"}
    assert suspend(started)[0] == 0 and resume(started)[0] == 0
    agents.record(project, job, result)
    assert "session" not in agents.load_state(project)[job.key]
    agents.record(project, job, {**result, "started_at": "2099-01-01T00:00:00Z"})  # 恢复之后开始的会话照常留下
    assert agents.load_state(project)[job.key]["session"] == "still-running"


def test_unknown_lock_contents_still_count_as_running(started):
    lock = started.root / ".aipm" / "agents" / "locks" / f"{CHG}_dev_tasks.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen([sys.executable, "-c",
                               f"import fcntl, time\nf = open({str(lock)!r}, 'w'); fcntl.flock(f, fcntl.LOCK_EX)\n"
                               "print('locked', flush=True); time.sleep(60)"], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        assert agents.running_sessions(Project(started.root), CHG) == [
            {"key": f"{CHG}_dev_tasks", "role": None, "unit": None, "started_at": None, "pid": None}]
        assert agents.running_sessions(Project(started.root), "CHG-0002") == []
    finally:
        holder.kill()
        holder.wait()


def test_the_config_template_lists_suspend_for_approvers():
    from aipm.repo import resource_root
    text = (resource_root() / "templates" / "config" / "aipm.yaml").read_text(encoding="utf-8")
    can = text[text.index("  # can："):text.index("  # forge：")]
    assert "suspend" in can
    assert yaml.safe_load(text)["agents"]["resume_within_minutes"] == 5
