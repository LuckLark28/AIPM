"""调度器：该启动谁、怎么启动、什么时候停下来交给人。agent 用 shell 脚本模拟。"""
from __future__ import annotations

import fcntl
import json
import sys
from pathlib import Path

import pytest
import yaml

from conftest import PLAN_BODY, SPEC_BODY, TRACE_AC, TRACE_REST
from test_cr import EVIDENCE, new_cr  # noqa: F401
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_maintain import ingest, live, new_candidate  # noqa: F401
from test_release import fail  # noqa: F401

SRC = str(Path(__file__).resolve().parents[1] / "src")
AIPM = f'PYTHONPATH="{SRC}" "{sys.executable}" -m aipm'
RECORD = 'echo "$AIPM_ROLE|$AIPM_CHANGE|$PWD|$AIPM_STATE_ROOT" >> "$AIPM_STATE_ROOT/.aipm/fake/calls.log"\n'


def use_agents(ws, scripts: dict[str, str], **settings) -> None:
    """每个角色用一个 shell 脚本冒充。没有脚本的角色启动即失败。"""
    fake = ws.root / ".aipm" / "fake"
    fake.mkdir(parents=True, exist_ok=True)
    for role, body in scripts.items():
        (fake / f"{role}.sh").write_text(RECORD + body + "\n", encoding="utf-8")
    set_config(ws, 'command: ""\n  max_minutes: 30', 'command: "sh \\"$AIPM_STATE_ROOT/.aipm/fake/$AIPM_ROLE.sh\\""\n  max_minutes: 30')
    for key, value in settings.items():
        text = (ws.root / "aipm.yaml").read_text(encoding="utf-8")
        line = next(l for l in text.splitlines() if l.strip().startswith(f"{key}:"))
        (ws.root / "aipm.yaml").write_text(text.replace(line, f"  {key}: {value}"), encoding="utf-8")


def dispatch(ws, *extra) -> dict:
    code, out = ws.run("dispatch", "--json", *extra)
    assert code == 0, out
    return json.loads(out)["rounds"]


def planned(ws, *extra) -> list[tuple]:
    return [(j["change_id"], j["role"], j["reason"]) for j in dispatch(ws, "--dry-run", *extra)[0]["jobs"]]


def waiting(ws) -> str:
    return "\n".join(w["reason"] for w in dispatch(ws, "--dry-run")[0]["waiting"])


def calls(ws) -> list[list[str]]:
    log = ws.root / ".aipm" / "fake" / "calls.log"
    return [line.split("|") for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []


# ---------- 该启动谁 ----------

def test_plan_through_architect(ws):
    assert planned(ws) == [] and "需要和提需求的人对话" in waiting(ws)

    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    assert planned(ws) == [] and "等人审批 plan 阶段" in waiting(ws)
    assert ws.run("approve", "--by", "alice")[0] == 0

    job = dispatch(ws, "--dry-run")[0]["jobs"][0]
    assert (job["role"], job["reason"]) == ("designer", "根据 intent 编写 spec")
    assert any("D2" in d for d in job["details"])  # 没通过的闸门写进了任务说明

    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    assert planned(ws) == [(CHG, "architect", "编写技术方案、契约和追溯链")]

    ws.write_trace(**TRACE_REST)
    ws.write_body("tech-plan.md", PLAN_BODY.replace("审查状态：已完成", "审查状态：待审查"))
    assert planned(ws) == [(CHG, "reviewer", "审查技术方案")]
    ws.write_body("tech-plan.md", PLAN_BODY.replace("| 1 | 建议 |", "| 1 | 阻断 |"))
    job = dispatch(ws, "--dry-run")[0]["jobs"][0]
    assert (job["role"], job["reason"]) == ("architect", "根据审查意见和闸门结果修改技术方案")
    assert "未解决的阻断意见：可以补充埋点说明" in job["details"]


def test_change_started_from_a_candidate_gets_a_planner(ws):
    new_candidate(ws, ingest(ws, "引导太长", type="metrics"))
    assert ws.run("candidate", "approve", "CAND-0001", "--by", "alice", "--no-branch")[0] == 0
    assert ("CHG-0002", "planner", "根据来源信号和候选起草 intent") in planned(ws)
    assert planned(ws, "--change", "CHG-0002", "--role", "planner") == [("CHG-0002", "planner", "根据来源信号和候选起草 intent")]


def test_signals_go_to_the_triager_and_incidents_to_humans(ws):
    ingest(ws, "引导太长")
    sid = ingest(ws, "接口 500", type="incident", severity="high")
    jobs = dispatch(ws, "--dry-run")[0]
    assert [(j["role"], j["details"]) for j in jobs["jobs"]] == [("triager", ["SIG-0001（feedback）：引导太长"])]
    assert f"事故信号 {sid} 未处理" in waiting(ws)


def test_develop_stage_jobs(dev, monkeypatch):
    dev.commit_all("上游文档")
    assert dev.run("submit")[0] == 0
    assert planned(dev) == [(CHG, None, "为各角色创建工作区")]
    assert dev.run("develop", "start")[0] == 0

    jobs = dispatch(dev, "--dry-run")[0]["jobs"]
    assert [(j["role"], j["reason"], j["cwd"]) for j in jobs] == [
        ("dev", "完成任务 T-01", str(dev.wt("dev"))), ("test", "完成任务 T-02", str(dev.wt("test")))]
    assert jobs[0]["details"] == ["T-01：允许修改 src/onboarding/**"]

    # 变更请求：待裁决 → reviewer；已采纳 → architect；被阻塞的任务不再分派
    new_cr(dev, monkeypatch)
    assert planned(dev) == [(CHG, "reviewer", "裁决变更请求 CR-001"), (CHG, "test", "完成任务 T-02")]
    assert dev.run("cr", "resolve", "CR-001", "--accept", "--reason", "合理", "--by", "alice")[0] == 0
    assert planned(dev)[0] == (CHG, "architect", "落实已采纳的变更请求 CR-001")
    # 需要人裁决的不交给 agent
    new_cr(dev, monkeypatch, target="spec", touches=(f"changes/{CHG}/spec.md",))
    assert planned(dev) == [] and "已暂停，等人处理：CR-002" in waiting(dev)


def test_dispute_goes_to_an_arbiter_in_an_isolated_directory(started, monkeypatch):
    commit_file(started.wt("test"), "tests/unit/onboarding/redirect.test.ts", "T-02 单测", "expect(step).toBe(2)\n")
    started.as_role(monkeypatch, "dev")
    assert started.run("cr", "new", "--target", "test", "--test", "TS-01", "--task", "T-01", "--claim", "断言不符",
                       "--evidence", EVIDENCE, "--proposed", "改断言")[0] == 0
    started.as_role(monkeypatch, None)
    bundle = started.root / ".aipm" / "arbitration" / CHG / "CR-001"
    assert (CHG, "arbiter", "仲裁测试争议 CR-001") in planned(started)

    verdict = f'{AIPM} cr arbitrate CR-001 --verdict code_wrong --cite "spec.md#AC-1" --reasoning "断言与 AC-1 一致"'
    use_agents(started, {"arbiter": verdict, "test": "true", "dev": "true"})
    dispatch(started, "--role", "arbiter")
    assert ["arbiter", CHG, str(bundle.resolve()), str(started.root)] in [[c[0], c[1], str(Path(c[2]).resolve()), c[3]] for c in calls(started)]
    assert sorted(p.name for p in bundle.iterdir()) == ["CR-001.yaml", "README.md", "contracts", "disputed-test", "spec.md"]
    cr = yaml.safe_load((started.dir / "change-requests" / "CR-001.yaml").read_text(encoding="utf-8"))
    assert cr["status"] == "rejected" and cr["arbitration"]["verdict"] == "code_wrong"


def test_deploy_and_urgent_hotfix_jobs(live):
    assert planned(live) == [] and "线上观察中" in waiting(live)
    fail(live, "rollback")
    assert live.run("rollback", "run", "--reason", "故障", "--by", "alice")[0] == 1
    job = next(j for j in dispatch(live, "--dry-run")[0]["jobs"] if j["change_id"] == "CHG-0002")
    assert job["role"] == "architect" and "aipm hotfix scope" in job["reason"] and job["details"] == ["来源：SIG-0001"]


def test_releaser_gets_the_failing_release_gates(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert planned(started) == [(CHG, None, "全部任务完成：合并各角色的产出并提交出阶段")]
    assert started.run("develop", "merge")[0] == 0 and started.run("submit")[0] == 0
    job = dispatch(started, "--dry-run")[0]["jobs"][0]
    assert job["role"] == "releaser" and any(d.startswith("R5") for d in job["details"])


# ---------- 启动会话 ----------

def worker(task: str, rel: str) -> str:
    """一个守规矩的开发角色：写文件、带任务 ID 提交、标记完成。"""
    return (f'mkdir -p "$(dirname {rel})" && echo x > {rel} && git add -A && '
            f'git -c user.name=agent -c user.email=a@example.com commit -q -m "{task} 完成" && {AIPM} task done {task}')


def test_parallel_sessions_then_engine_merges_and_advances(started):
    use_agents(started, {"dev": worker("T-01", "src/onboarding/impl.txt"), "test": worker("T-02", "tests/unit/onboarding/case.txt")})
    rounds = dispatch(started, "--rounds", "2")

    first = {r["role"]: r for r in rounds[0]["results"]}
    assert set(first) == {"dev", "test"} and all(r["ok"] and r["progressed"] for r in first.values())
    seen = {c[0]: c for c in calls(started)}
    assert seen["dev"][1:] == [CHG, str(started.wt("dev")), str(started.root)]  # 在各自的工作区里，带着角色和主检出路径
    assert seen["test"][2] == str(started.wt("test"))
    prompt = (started.root / ".aipm" / "agents" / "prompts" / f"{CHG}_dev_tasks.md").read_text(encoding="utf-8")
    assert prompt.startswith("# dev：按技术方案实现") and "要做的事：完成任务 T-01。" in prompt and "T-01：允许修改 src/onboarding/**" in prompt
    assert Path(first["dev"]["log"]).is_file()

    # 第二轮不需要 agent：引擎自己合并并提交出阶段
    assert [(j["kind"], j["action"]) for j in rounds[1]["jobs"]] == [("engine", "merge_submit")]
    assert rounds[1]["results"][0]["ok"] is True
    s = started.status()
    assert (s["stage"], s["state"]) == ("deploy", "in_progress")
    assert (started.root / "src/onboarding/impl.txt").is_file() and (started.root / "tests/unit/onboarding/case.txt").is_file()


def test_engine_merge_failure_is_reported_not_hidden(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    commit_file(started.wt("dev"), "src/billing/x.txt", "T-01 越界了")
    result = dispatch(started)[0]["results"][0]
    assert result["ok"] is False and "改了任务范围之外的文件" in result["note"]
    assert started.status()["stage"] == "develop"


def test_stalled_agent_pauses_the_change_and_alerts_a_human(started):
    use_agents(started, {"dev": "true", "test": "true"})  # 两个角色都什么也不做
    first = dispatch(started)[0]["results"]
    assert all(r["ok"] and not r["progressed"] for r in first)
    assert started.status()["state"] == "in_progress"  # 一次不算

    code, out = started.run("dispatch")
    assert "连续 2 次没有进展：已暂停并提醒人处理" in out
    s = started.status()
    assert s["state"] == "blocked" and "连续 2 次没有进展" in s["blocked_reason"]
    reminder = yaml.safe_load((started.root / "signals" / "SIG-0001.yaml").read_text(encoding="utf-8"))
    assert reminder["type"] == "reminder" and "aipm resume" in reminder["summary"]
    # 暂停之后不再启动任何会话
    before = len(calls(started))
    assert planned(started) == [] and "已暂停，等人处理" in waiting(started)
    assert "提醒 SIG-0001" in waiting(started)  # 提醒给人看，不交给 triager 整理成候选
    started.run("dispatch")
    assert len(calls(started)) == before

    # 人看过之后恢复：计数清零，调度器重新尝试
    assert started.run("resume", "--reason", "补充了说明", "--by", "alice")[0] == 0
    assert len(planned(started)) == 2
    dispatch(started)
    assert started.status()["state"] == "in_progress"


def test_failed_session_counts_even_if_it_changed_something(started):
    use_agents(started, {"dev": "echo x > src-note.txt; exit 3", "test": "true"})
    results = {r["role"]: r for r in dispatch(started, "--role", "dev")[0]["results"]}
    assert results["dev"]["exit"] == 3 and results["dev"]["ok"] is False and results["dev"]["progressed"] is True
    state = json.loads((started.root / ".aipm" / "agents" / "state.json").read_text(encoding="utf-8"))
    assert state[f"{CHG}:dev:tasks"]["no_progress"] == 1
    assert "exit" in state[f"{CHG}:dev:tasks"]["last"]


def test_session_time_limit(started):
    use_agents(started, {"dev": "sleep 5", "test": "true"}, max_minutes=0.01)
    result = dispatch(started, "--role", "dev")[0]["results"][0]
    assert result["timed_out"] is True and result["ok"] is False
    assert "已终止" in Path(result["log"]).read_text(encoding="utf-8")


def test_same_job_is_not_started_twice(started):
    use_agents(started, {"dev": "true", "test": "true"})
    locks = started.root / ".aipm" / "agents" / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    with (locks / f"{CHG}_dev_tasks.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # 模拟另一个调度进程正在跑 dev
        results = {r.get("role", "dev"): r for r in dispatch(started)[0]["results"]}
    assert results["dev"] == {"key": f"{CHG}:dev:tasks", "skipped": "已有会话在处理这件事"}
    assert [c[0] for c in calls(started)] == ["test"]


def test_stalled_project_job_stops_until_retried(ws):
    ingest(ws, "引导太长")
    use_agents(ws, {"triager": "true"})
    ws.run("dispatch")
    assert "已暂停并提醒人处理" in ws.run("dispatch")[1]
    out = ws.run("dispatch", "--dry-run")[1]
    assert "不再自动重试（aipm dispatch --retry project:triager:signals）" in out
    assert ws.run("dispatch", "--retry", "nope")[0] == 2
    rounds = dispatch(ws, "--retry", "project:triager:signals", "--dry-run")
    assert [j["role"] for j in rounds[0]["jobs"]] == ["triager"]


def test_triager_session_can_curate_through_commands(ws):
    sid = ingest(ws, "引导太长")
    use_agents(ws, {"triager": f'{AIPM} candidate new --title "缩短引导" --signal {sid} --problem "反馈引导太长" --proposal "减到两步"'})
    result = dispatch(ws)[0]["results"][0]
    assert result["ok"] and result["progressed"]
    cand = yaml.safe_load((ws.root / "candidates" / "CAND-0001.yaml").read_text(encoding="utf-8"))
    assert cand["created_by"] == "triager" and cand["sources"][0]["signal"] == sid
    assert planned(ws) == []  # 信号整理完，没事可做了


# ---------- 配置和边界 ----------

def test_dispatch_needs_a_command_but_dry_run_does_not(ws, monkeypatch):
    ingest(ws, "引导太长")
    assert ws.run("dispatch", "--dry-run")[0] == 0
    code, out = ws.run("dispatch")
    assert code == 2 and "agents.command" in out
    monkeypatch.setenv("AIPM_ROLE", "dev")
    assert "不能在 agent 会话里运行" in ws.run("dispatch", "--dry-run")[1]


def test_missing_role_script_is_a_failure(ws):
    ingest(ws, "引导太长")
    use_agents(ws, {})
    result = dispatch(ws)[0]["results"][0]
    assert result["ok"] is False and result["exit"] != 0


def test_prompts_are_copied_on_init_and_project_copy_wins(ws):
    prompts = sorted(p.name for p in (ws.root / "prompts").glob("*.md"))
    assert prompts == ["arbiter.md", "architect.md", "designer.md", "dev.md", "e2e.md", "planner.md", "releaser.md",
                       "reviewer.md", "test.md", "triager.md"]
    ingest(ws, "引导太长")
    (ws.root / "prompts" / "triager.md").write_text("# 项目自己的 triager 提示词\n", encoding="utf-8")
    use_agents(ws, {"triager": "true"})
    dispatch(ws)
    prompt = (ws.root / ".aipm" / "agents" / "prompts" / "project_triager_signals.md").read_text(encoding="utf-8")
    assert prompt.startswith("# 项目自己的 triager 提示词") and "SIG-0001（feedback）：引导太长" in prompt
    # 提示词属于 AI 配置，agent 不能改
    import os
    os.environ["AIPM_ROLE"] = "triager"
    try:
        assert ws.run("guard", "write", "--path", str(ws.root / "prompts" / "triager.md"))[0] == 2
    finally:
        del os.environ["AIPM_ROLE"]


def test_every_role_prompt_has_the_section_the_common_rules_point_to():
    """真实会话指出过：通用规则让它“按‘被卡住时’处理”，但有的角色提示词里没有这一节。"""
    from aipm.repo import resource_root

    for path in sorted((resource_root() / "templates" / "prompts").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        assert "## 被卡住时" in text and "## 通用规则" in text, path.name
