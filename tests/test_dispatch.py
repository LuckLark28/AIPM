"""调度器：该启动谁、怎么启动、什么时候停下来交给人。agent 用 shell 脚本模拟。"""
from __future__ import annotations

import fcntl
import json
import shlex
import sys
from pathlib import Path

import pytest
import yaml

from aipm import agents
from aipm.repo import Project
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


# architect 每次都回应说改好了并请求复审，reviewer 每次都说没有解决
ARGUING = {"architect": f"{AIPM} review respond R-1 '改好了'; {AIPM} review request",
           "reviewer": f"{AIPM} review reopen R-1 --reason '没改好' || {AIPM} review comment --level 阻断 '可以补充埋点说明'; "
                       f"{AIPM} review verdict AC-1 pass --evidence tech-plan.md; {AIPM} review done"}


# develop 出口的独立代码审查（审查报告 C1）：reviewer 逐条给“满足”
CODE_REVIEWER = f"{AIPM} review verdict AC-1 pass --kind code --evidence 'TS-01 trace.yaml'; {AIPM} review done --kind code"


def review_round(ws, blocker: str | None = None) -> None:
    """architect 提交审查，reviewer 审一轮（可以提一条阻断意见）。"""
    restore = ws.as_role_env("architect")
    assert ws.run("review", "request")[0] == 0
    restore = (restore(), ws.as_role_env("reviewer"))[1]
    if blocker:
        assert ws.run("review", "comment", "--level", "阻断", blocker)[0] == 0
    assert ws.run("review", "verdict", "AC-1", "pass", "--evidence", "tech-plan.md")[0] == 0  # 逐条给结论（审查报告 C2）
    assert ws.run("review", "done")[0] == 0
    restore()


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
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    assert planned(ws) == [(CHG, "architect", "编写技术方案、契约和追溯链")]

    ws.write_trace(**TRACE_REST)
    ws.write_body("tech-plan.md", PLAN_BODY)
    restore = ws.as_role_env("architect")
    assert ws.run("review", "request")[0] == 0
    restore()
    assert planned(ws) == [(CHG, "reviewer", "审查技术方案")]
    restore = ws.as_role_env("reviewer")
    assert ws.run("review", "comment", "--level", "阻断", "可以补充埋点说明")[0] == 0
    assert ws.run("review", "verdict", "AC-1", "pass", "--evidence", "tech-plan.md")[0] == 0  # 逐条给结论（审查报告 C2）
    assert ws.run("review", "done")[0] == 0
    restore()
    job = dispatch(ws, "--dry-run")[0]["jobs"][0]
    assert (job["role"], job["reason"]) == ("architect", "根据审查意见和闸门结果修改技术方案")
    assert any(d.startswith("未解决的阻断意见：R-1 可以补充埋点说明") for d in job["details"])


def test_edited_approved_doc_goes_straight_to_a_human(ws):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    use_agents(ws, {"architect": "echo x >> note.txt", "reviewer": "echo x >> note.txt"})
    spec = ws.root / "changes" / CHG / "spec.md"
    approved = spec.read_text(encoding="utf-8")
    spec.write_text(approved + "\n悄悄加的一句\n", encoding="utf-8")

    # 没有哪个角色能修这个：不启动 architect，直接暂停，原因里写明是哪份文档
    assert planned(ws) == [] and "已批准的文档被改动" in waiting(ws)
    code, out = ws.run("dispatch", "--rounds", "5")
    assert code == 0 and "已批准的文档被改动：已暂停，交给人处理" in out
    assert calls(ws) == []
    s = ws.status()
    assert s["state"] == "blocked" and s["blocked_reason"].startswith("G1 没有通过：spec.md 在")
    reminder = yaml.safe_load((ws.state / "signals" / "SIG-0001.yaml").read_text(encoding="utf-8"))
    assert reminder["type"] == "reminder" and "aipm regress" in reminder["summary"]

    # 没改回去就解除暂停：再停一次，仍然不启动会话
    assert ws.run("resume", "--reason", "试试", "--by", "alice")[0] == 0
    ws.run("dispatch")
    assert calls(ws) == [] and ws.status()["state"] == "blocked"

    spec.write_text(approved, encoding="utf-8")
    assert ws.run("resume", "--reason", "改回去了", "--by", "alice")[0] == 0
    assert planned(ws) == [(CHG, "architect", "编写技术方案、契约和追溯链")]


def test_tech_plan_under_an_accepted_change_request_is_not_treated_as_edited(started, monkeypatch):
    with Project(started.root).change(CHG).locked_status() as status:  # 这个通道的技术方案经过了人批准
        status["approvals"].append({"stage": "architect", "artifact": "tech-plan.md", "decision": "approved", "by": "alice",
                                    "at": "2026-01-01T00:00:00Z", "comment": "", "sha256": agents.gates.sha256(started.dir / "tech-plan.md")})
    assert new_cr(started, monkeypatch)[0] == 0
    started.as_role(monkeypatch, "reviewer")
    assert started.run("cr", "resolve", "CR-001", "--accept", "--reason", "合理")[0] == 0
    started.as_role(monkeypatch, None)
    plan = started.dir / "tech-plan.md"
    plan.write_text(plan.read_text(encoding="utf-8") + "\n按 CR-001 补充\n", encoding="utf-8")  # architect 改到一半，还没落实
    assert (CHG, "architect", "落实已采纳的变更请求 CR-001") in planned(started)

    spec = started.dir / "spec.md"  # L1 改不了 spec：这仍然交给人
    spec.write_text(spec.read_text(encoding="utf-8") + "\n悄悄加的一句\n", encoding="utf-8")
    assert planned(started) == [] and "spec.md" in waiting(started) and "tech-plan.md" not in waiting(started)


def test_change_started_from_a_candidate_starts_at_design_without_a_planner(ws):
    """候选的需求文档在批准之前就由 planner 起草好了：批准一次建变更并批准需求，之后不再启动 planner（第 28 节）。"""
    from test_candidate_docs import draft_candidate
    new_candidate(ws, ingest(ws, "引导太长", type="metrics"))
    assert planned(ws) == [(None, "planner", "起草候选 CAND-0001 的需求文档")]
    assert draft_candidate(ws, "CAND-0001")[0] == 0
    assert ws.run("candidate", "approve", "CAND-0001", "--by", "alice")[0] == 0
    assert ("CHG-0002", "designer", "根据 intent 编写 spec") in planned(ws)
    assert planned(ws, "--role", "planner") == []


def test_minor_plan_waits_for_the_human_who_asked_and_a_drafted_one_waits_for_approval(ws):
    """minor 在 plan 由人批准需求：人提的需求不启动 planner。从候选来的需求文档在批准之前由 planner 起草（第 28 节）；
    还停在需求阶段的、不是人提的 minor 变更（例如交给引擎时没做完）仍由 planner 补，闸门通过后引擎提交，转给人批准。"""
    from conftest import Workspace
    from test_lanes import LITE_BODY, LITE_SC
    assert ws.run("new", "--title", "修正引导页跳转", "--lane", "minor", "--by", "alice")[0] == 0
    assert planned(ws, "--change", "CHG-0002") == []
    assert "需要和提需求的人对话" in waiting(ws)

    assert ws.run("new", "--title", "修正注册后的跳转", "--lane", "minor", "--origin", "feedback", "--by", "alice")[0] == 0
    drafted = Workspace(ws.root, ws.capsys, "CHG-0003")
    assert drafted.status()["lane"] == "minor"
    assert planned(ws, "--change", "CHG-0003") == [("CHG-0003", "planner", "根据来源信号和候选起草 intent")]

    drafted.write_body("intent.md", LITE_BODY)  # planner 起草的结果
    drafted.write_trace(success_criteria=LITE_SC)
    assert planned(ws, "--change", "CHG-0003") == [("CHG-0003", None, "这个阶段的闸门都通过了，引擎提交出阶段")]
    dispatch(ws, "--change", "CHG-0003")
    s = drafted.status()
    assert (s["stage"], s["state"]) == ("plan", "awaiting_approval")
    assert planned(ws, "--change", "CHG-0003") == [] and "等人审批 plan 阶段" in waiting(ws)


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
    assert sorted(p.name for p in bundle.iterdir()) == ["CR-001.yaml", "README.md", "disputed-test", "spec.md"]  # 这个变更没有契约文件
    cr = yaml.safe_load((started.state_dir / "change-requests" / "CR-001.yaml").read_text(encoding="utf-8"))
    assert cr["status"] == "rejected" and cr["arbitration"]["verdict"] == "code_wrong"


def test_deploy_and_urgent_hotfix_jobs(live):
    assert planned(live) == [] and "线上观察中" in waiting(live)
    fail(live, "rollback")
    assert live.run("rollback", "run", "--reason", "故障", "--by", "alice")[0] == 1
    job = next(j for j in dispatch(live, "--dry-run")[0]["jobs"] if j["change_id"] == "CHG-0002")
    assert job["role"] == "architect" and "aipm hotfix scope" in job["reason"] and job["details"][0] == "来源：SIG-0001"


def test_releaser_gets_the_failing_release_gates(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert planned(started) == [(CHG, None, "全部任务完成：合并各角色的产出并提交出阶段")]
    assert started.run("develop", "merge")[0] == 0
    started.review_pass("code")  # develop 出口的独立代码审查（审查报告 C1）
    assert started.run("submit")[0] == 0
    job = dispatch(started, "--dry-run")[0]["jobs"][0]
    assert job["role"] == "releaser" and any(d.startswith("R5") for d in job["details"])


# ---------- 驳回之后 ----------

def rejection_lines(ws) -> list[str]:
    return [d for d in dispatch(ws, "--dry-run")[0]["jobs"][0]["details"] if "驳回" in d]


def test_rejection_reason_reaches_the_agent_until_the_stage_passes(ws):
    ws.to_design()
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    assert rejection_lines(ws) == []
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0
    assert ws.run("reject", "--by", "alice", "--reason", "缺少空输入的验收标准")[0] == 0
    [line] = rejection_lines(ws)
    assert "alice" in line and "缺少空输入的验收标准" in line

    # 再次被驳回：只带最新的理由
    assert ws.run("submit")[0] == 0
    assert ws.run("reject", "--by", "bob", "--reason", "示例和规则对不上")[0] == 0
    [line] = rejection_lines(ws)
    assert "示例和规则对不上" in line and "缺少空输入" not in line

    # 通过之后进入下一阶段，旧理由不再带给后面的角色
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    assert rejection_lines(ws) == []


def test_release_rejection_reaches_the_releaser_once(deploying):
    assert deploying.run("submit")[0] == 0
    assert deploying.run("reject", "--by", "alice", "--reason", "回滚演练没有覆盖重新发布")[0] == 0
    job = dispatch(deploying, "--dry-run")[0]["jobs"][0]
    assert job["role"] == "releaser"
    assert len([d for d in job["details"] if "回滚演练没有覆盖重新发布" in d]) == 1  # 方案和发布确认两条记录只说一次


# ---------- 启动会话 ----------

def worker(task: str, rel: str) -> str:
    """一个守规矩的开发角色：写文件、带任务 ID 提交、标记完成。"""
    return (f'mkdir -p "$(dirname {rel})" && echo x > {rel} && git add -A && '
            f'git -c user.name=agent -c user.email=a@example.com commit -q -m "{task} 完成" && {AIPM} task done {task}')


def test_parallel_sessions_then_engine_merges_and_advances(started):
    use_agents(started, {"dev": worker("T-01", "src/onboarding/impl.txt"), "test": worker("T-02", "tests/unit/onboarding/case.txt"),
                         "reviewer": CODE_REVIEWER})
    rounds = dispatch(started, "--rounds", "4")

    first = {r["role"]: r for r in rounds[0]["results"]}
    assert set(first) == {"dev", "test"} and all(r["ok"] and r["progressed"] for r in first.values())
    seen = {c[0]: c for c in calls(started)}
    assert seen["dev"][1:] == [CHG, str(started.wt("dev")), str(started.root)]  # 在各自的工作区里，带着角色和主检出路径
    assert seen["test"][2] == str(started.wt("test"))
    prompt = (started.root / ".aipm" / "agents" / "prompts" / f"{CHG}_dev_tasks.md").read_text(encoding="utf-8")
    assert prompt.startswith("# dev：按技术方案实现") and "要做的事：完成任务 T-01。" in prompt and "T-01：允许修改 src/onboarding/**" in prompt
    assert Path(first["dev"]["log"]).is_file()

    # 第二轮不需要 agent：引擎自己合并、过闸门；其余闸门都通过了，请独立的代码审查（审查报告 C1）
    assert [(j["kind"], j["action"]) for j in rounds[1]["jobs"]] == [("engine", "merge_submit")]
    assert rounds[1]["results"][0]["ok"] is False and "其余闸门都通过了" in rounds[1]["results"][0]["note"]
    # 第三轮 reviewer 在变更的工作区里逐条审，第四轮引擎重新过全部闸门、提交出阶段
    assert [(j["role"], j["cwd"]) for j in rounds[2]["jobs"]] == [("reviewer", str(started.work))]
    assert [(j["kind"], j["action"]) for j in rounds[3]["jobs"]] == [("engine", "merge_submit")]
    assert rounds[3]["results"][0]["ok"] is True
    s = started.status()
    assert (s["stage"], s["state"]) == ("deploy", "in_progress")
    assert (started.work / "src/onboarding/impl.txt").is_file() and (started.work / "tests/unit/onboarding/case.txt").is_file()
    assert not (started.root / "src/onboarding/impl.txt").exists()  # 合并在变更的工作区里，主检出不动


def test_engine_merge_failure_is_reported_not_hidden(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    commit_file(started.wt("dev"), "src/billing/x.txt", "T-01 越界了")
    result = dispatch(started)[0]["results"][0]
    assert result["ok"] is False and "改了任务范围之外的文件" in result["note"]
    assert started.status()["stage"] == "develop"


def test_failure_nobody_can_fix_goes_to_a_human_at_once_with_the_reason(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    commit_file(started.work, "src/billing/invoice.txt", "顺手改一下")  # 直接提交在变更分支上：不属于任何角色
    code, out = started.run("dispatch", "--rounds", "5")
    assert code == 0 and "引擎：已暂停，交给人" in out and out.count("第 ") == 2  # 第二轮已经没有事可做，不重试
    s = started.status()
    assert s["state"] == "blocked" and s["blocked_reason"].startswith("develop 阶段的闸门没有通过，而且不是哪个角色能修的：V4")
    assert "没有任务 ID" in s["blocked_reason"] and "rework" not in s
    reminder = yaml.safe_load((started.state / "signals" / "SIG-0001.yaml").read_text(encoding="utf-8"))
    assert reminder["type"] == "reminder" and "aipm resume" in reminder["summary"]


def test_merge_conflict_goes_to_a_human_at_once(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    commit_file(started.wt("dev"), "src/onboarding/impl.txt", "T-01 改实现", "dev 的版本\n")
    commit_file(started.work, "src/onboarding/impl.txt", "T-01 变更分支上的改动", "变更分支的版本\n")
    result = merge_round(started)
    assert result["ok"] is False and result["paused"] is True
    s = started.status()
    assert s["state"] == "blocked" and "合并 dev 时冲突" in s["blocked_reason"] and "src/onboarding/impl.txt" in s["blocked_reason"]


# ---------- 退回返工 ----------

def done(ws, monkeypatch, role: str, task: str) -> None:
    ws.as_role(monkeypatch, role)
    assert ws.run("task", "done", task)[0] == 0
    ws.as_role(monkeypatch, None)


def merge_round(ws, review: bool = True) -> dict:
    """各角色都做完之后的那一轮：引擎合并并提交出阶段。
    其余闸门都通过时引擎先请独立的代码审查（审查报告 C1）：review 为真时扮演 reviewer 逐条给“满足”，再调度一轮，返回那一轮的结果。"""
    [result] = dispatch(ws)[0]["results"]
    if review and not result["ok"] and "其余闸门都通过了" in result["note"]:
        ws.review_pass("code")
        [result] = dispatch(ws)[0]["results"]
    return result


def fail_the_tests(ws, monkeypatch) -> dict:
    """dev 少写了一个文件：合并没问题，测试不过。"""
    commit_file(ws.wt("dev"), "src/onboarding/half.txt", "T-01 实现了一半")
    commit_file(ws.wt("test"), "tests/unit/onboarding/case.txt", "T-02 跳转逻辑单测")
    done(ws, monkeypatch, "dev", "T-01")
    done(ws, monkeypatch, "test", "T-02")
    return merge_round(ws)


def test_out_of_scope_commit_is_sent_back_to_its_author(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    commit_file(started.wt("dev"), "src/billing/x.txt", "T-01 越界了")
    result = merge_round(started)
    assert result["ok"] is False and result["handed_off"] is True and "已退回 dev 返工（第 1 次" in result["note"]
    s = started.status()
    assert (s["state"], s["tasks"]["T-01"]["status"], s["tasks"]["T-02"]["status"]) == ("in_progress", "pending", "done")
    assert (s["rework"]["dev"]["attempts"], s["rework"]["dev"]["kind"]) == (1, "merge") and "test" not in s["rework"]

    # 只重新启动出问题的角色，原因和改法写进它的任务说明
    [job] = dispatch(started, "--dry-run")[0]["jobs"]
    assert job["role"] == "dev" and any("改了任务范围之外的文件：src/billing/x.txt" in d for d in job["details"])
    assert any("git rebase --onto" in d for d in job["details"])
    assert "dev 被退回返工 1 次" in started.run("status")[1]

    git(started.wt("dev"), "reset", "-q", "--hard", "HEAD~1")  # dev 把越界的提交拿掉
    done(started, monkeypatch, "dev", "T-01")
    assert merge_round(started)["ok"] is True
    s = started.status()
    assert s["stage"] == "deploy" and "rework" not in s


def test_failing_tests_send_the_work_back_to_dev_with_the_output(started, monkeypatch):
    result = fail_the_tests(started, monkeypatch)
    assert result["handed_off"] is True and "V2" in result["note"]
    s = started.status()
    assert (s["stage"], s["tasks"]["T-01"]["status"], s["tasks"]["T-02"]["status"]) == ("develop", "pending", "done")
    assert s["rework"]["dev"]["kind"] == "tests" and "测试命令失败" in s["rework"]["dev"]["reasons"][0]
    # dev 的工作区里现在有测试，可以自己跑；test 的工作区里仍然没有实现
    assert (started.wt("dev") / "tests/unit/onboarding/case.txt").is_file()
    assert not (started.wt("test") / "src/onboarding/half.txt").exists()
    [job] = dispatch(started, "--dry-run")[0]["jobs"]
    assert job["role"] == "dev" and any("测试命令失败" in d for d in job["details"]) and any("只改实现" in d for d in job["details"])

    commit_file(started.wt("dev"), "src/onboarding/impl.txt", "T-01 补上另一半")
    done(started, monkeypatch, "dev", "T-01")
    assert merge_round(started)["ok"] is True and started.status()["stage"] == "deploy"


def test_rework_is_bounded_then_handed_to_a_human(started, monkeypatch):
    set_config(started, "max_rework_rounds: 3", "max_rework_rounds: 1")
    assert fail_the_tests(started, monkeypatch)["handed_off"] is True
    done(started, monkeypatch, "dev", "T-01")  # dev 说改好了，其实没有

    result = merge_round(started)
    assert result["ok"] is False and not result["handed_off"] and "已被退回返工 1 次，测试仍不通过" in result["note"]
    s = started.status()
    assert s["state"] == "blocked" and "返工 1 次" in s["blocked_reason"] and s["tasks"]["T-01"]["status"] == "done"
    assert "aipm resume" in waiting(started)  # 提醒信号给人看

    # 人看过之后恢复：次数从头算
    assert started.run("resume", "--reason", "再试一次", "--by", "alice")[0] == 0
    assert started.status()["rework"]["dev"]["attempts"] == 0
    assert merge_round(started)["handed_off"] is True


def dispute(ws, monkeypatch) -> None:
    """dev 认为测试有错，对它提出争议。"""
    ws.as_role(monkeypatch, "dev")
    assert ws.run("cr", "new", "--target", "test", "--test", "TS-01", "--task", "T-01", "--claim", "断言不符合规格",
                  "--evidence", EVIDENCE, "--proposed", "改断言")[0] == 0
    ws.as_role(monkeypatch, None)


def arbitrate(ws, monkeypatch, verdict: str) -> None:
    ws.as_role(monkeypatch, "arbiter")
    assert ws.run("cr", "arbitrate", "CR-001", "--verdict", verdict, "--reasoning", "对照 AC-1")[0] == 0
    ws.as_role(monkeypatch, None)


def test_upheld_dispute_ends_the_rework_without_restarting_dev(started, monkeypatch):
    fail_the_tests(started, monkeypatch)
    dispute(started, monkeypatch)
    arbitrate(started, monkeypatch, "test_wrong")
    s = started.status()
    assert (s["tasks"]["T-01"]["status"], s["tasks"]["T-02"]["status"]) == ("blocked", "pending") and "rework" not in s
    assert [j["role"] for j in dispatch(started, "--dry-run")[0]["jobs"]] == ["test"]  # 只有写测试的角色要动

    started.as_role(monkeypatch, "test")
    assert started.run("cr", "apply", "CR-001")[0] == 0 and started.run("task", "done", "T-02")[0] == 0
    started.as_role(monkeypatch, None)
    s = started.status()
    assert (s["tasks"]["T-01"]["status"], s["tasks"]["T-02"]["status"]) == ("done", "done")  # dev 不用再启动一次
    assert planned(started) == [(CHG, None, "全部任务完成：合并各角色的产出并提交出阶段")]


def test_rejected_dispute_goes_back_to_dev_with_the_verdict(started, monkeypatch):
    fail_the_tests(started, monkeypatch)
    dispute(started, monkeypatch)
    arbitrate(started, monkeypatch, "code_wrong")
    s = started.status()
    assert s["tasks"]["T-01"]["status"] == "pending"
    assert (s["rework"]["dev"]["attempts"], s["rework"]["dev"]["reset_used"]) == (0, True)  # 次数重置一次
    [job] = dispatch(started, "--dry-run")[0]["jobs"]
    assert job["role"] == "dev" and any("CR-001（TS-01）被仲裁驳回" in d and "对照 AC-1" in d for d in job["details"])
    assert any("测试命令失败" in d for d in job["details"])  # 原来的失败输出还在


def test_rejected_change_request_goes_back_to_its_author_with_the_reason(started, monkeypatch):
    assert new_cr(started, monkeypatch)[0] == 0  # dev 对 T-01 提的 L1
    started.as_role(monkeypatch, "reviewer")
    assert started.run("cr", "resolve", "CR-001", "--reject", "--reason", "范围够用：src/shared 不在这次的需求里")[0] == 0
    started.as_role(monkeypatch, None)
    job = next(j for j in dispatch(started, "--dry-run")[0]["jobs"] if j["role"] == "dev")
    said = [d for d in job["details"] if "CR-001" in d]
    assert len(said) == 1 and "被 reviewer 驳回，理由：范围够用：src/shared 不在这次的需求里" in said[0]
    assert "不要拿同一个主张再提一次" in said[0]
    assert not any("CR-001" in d for j in dispatch(started, "--dry-run")[0]["jobs"] if j["role"] == "test" for d in j["details"])


def test_stalled_agent_pauses_the_change_and_alerts_a_human(started):
    use_agents(started, {"dev": "true", "test": "true"})  # 两个角色都什么也不做
    first = dispatch(started)[0]["results"]
    assert all(r["ok"] and not r["progressed"] for r in first)
    assert started.status()["state"] == "in_progress"  # 一次不算

    code, out = started.run("dispatch")
    assert "连续 2 次没有进展：已暂停并提醒人处理" in out
    s = started.status()
    assert s["state"] == "blocked" and "连续 2 次没有进展" in s["blocked_reason"]
    reminder = yaml.safe_load((started.state / "signals" / "SIG-0001.yaml").read_text(encoding="utf-8"))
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
    state = json.loads((started.state / "agents" / "state.json").read_text(encoding="utf-8"))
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
    cand = yaml.safe_load((ws.state / "candidates" / "CAND-0001.yaml").read_text(encoding="utf-8"))
    assert cand["created_by"] == "triager" and cand["sources"][0]["signal"] == sid
    # 信号整理完，triager 没事可做了；接着为新候选启动 planner 起草需求文档（02-engine.md 第 28 节）
    assert planned(ws) == [(None, "planner", "起草候选 CAND-0001 的需求文档")]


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
                       "reviewer.md", "surveyor.md", "test.md", "triager.md"]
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


# ---------- 会话写不了主检出时：待办箱 ----------

def sandboxed(body: str) -> str:
    """模拟会话的沙箱：会话期间主检出里的引擎状态不可写。"""
    locks = '"$AIPM_STATE_ROOT/.aipm/locks"'
    return f"mkdir -p {locks} && chmod -R a-w {locks}\n{body}\nchmod -R u+w {locks}"


def test_commands_from_a_sandboxed_session_are_queued_and_run_by_the_engine(started):
    """真实运行里发现的问题：工作区里的会话写不了主检出，任务做完了状态却更新不了。"""
    use_agents(started, {"dev": sandboxed(worker("T-01", "src/onboarding/impl.txt")),
                         "test": sandboxed(worker("T-02", "tests/unit/onboarding/case.txt")), "reviewer": CODE_REVIEWER})
    # 两个角色分开跑：模拟用的是改目录权限，并行时会互相干扰
    code, out = started.run("dispatch", "--role", "dev")
    assert code == 0 and "代 dev 执行：aipm task done T-01 → 完成" in out, out
    log = sorted((started.root / ".aipm" / "agents" / "logs").glob(f"{CHG}_dev_tasks-*.log"))[0].read_text(encoding="utf-8")
    assert "已记录：aipm task done T-01" in log and "不需要重试" in log
    assert started.status()["tasks"]["T-01"]["status"] == "done"
    assert not (started.wt("dev") / ".aipm" / "outbox.jsonl").exists()

    code, out = started.run("dispatch", "--role", "test")
    assert "代 test 执行：aipm task done T-02 → 完成" in out, out
    # 任务状态都已更新：引擎直接合并、请独立的代码审查、出阶段，不再启动 dev 和 test
    started.run("dispatch", "--rounds", "3")
    s = started.status()
    assert (s["stage"], s["state"]) == ("deploy", "in_progress")
    assert sorted(c[0] for c in calls(started)) == ["dev", "reviewer", "test"]


def test_arbiter_verdict_is_queued_when_it_cannot_write_engine_state(started, monkeypatch):
    """真实运行里发现的问题：arbiter 在材料目录里工作，那里不是工作区，结论记不下来，仲裁反复重来。"""
    commit_file(started.wt("test"), "tests/unit/onboarding/redirect.test.ts", "T-02 单测", "expect(step).toBe(2)\n")
    dispute(started, monkeypatch)
    verdict = f'{AIPM} cr arbitrate CR-001 --verdict test_wrong --cite "spec.md#AC-1" --reasoning "断言与 AC-1 矛盾"'
    use_agents(started, {"arbiter": sandboxed(verdict), "test": "true", "dev": "true"})
    code, out = started.run("dispatch", "--role", "arbiter")
    assert code == 0 and "代 arbiter 执行：aipm cr arbitrate CR-001" in out and "→ 完成" in out, out
    assert "arbiter：结束，有进展" in out  # 留下了排队的命令，不算空转
    cr = yaml.safe_load((started.state_dir / "change-requests" / "CR-001.yaml").read_text(encoding="utf-8"))
    assert cr["status"] == "accepted" and cr["arbitration"]["verdict"] == "test_wrong"
    assert started.status()["tasks"]["T-02"]["status"] == "pending"  # 写测试的角色接着改


def test_queued_command_counts_as_progress_and_failures_reach_the_agent(started):
    # 会话只留下了一条排队的命令，而且到执行时才发现它是错的
    entry = json.dumps({"argv": ["task", "done", "T-99"], "role": "dev", "change": CHG, "task": None, "at": "2026-01-01T00:00:00Z"})
    use_agents(started, {"dev": f"mkdir -p .aipm && echo '{entry}' >> .aipm/outbox.jsonl", "test": "true"})
    rounds = dispatch(started, "--role", "dev")
    assert rounds[0]["results"][0]["progressed"] is True
    queued = rounds[0]["queued"]
    assert queued[0]["argv"] == ["task", "done", "T-99"] and queued[0]["ok"] is False and "没有任务 T-99" in queued[0]["output"]
    # 下一次启动这个角色时，把失败告诉它
    details = dispatch(started, "--dry-run", "--role", "dev")[0]["jobs"][0]["details"]
    assert any("aipm task done T-99 没有成功" in d and "没有任务 T-99" in d for d in details)


def test_errors_found_before_any_write_are_reported_to_the_session_directly(started):
    use_agents(started, {"dev": sandboxed(f"{AIPM} task done T-99"), "test": "true"})
    rounds = dispatch(started, "--role", "dev")
    assert rounds[0]["queued"] == []  # 没有排队：命令当场就报了错
    log = Path(rounds[0]["results"][0]["log"]).read_text(encoding="utf-8")
    assert "没有任务 T-99" in log


def test_state_writes_fail_loudly_outside_a_worktree(ws, monkeypatch):
    ingest(ws, "引导太长")
    import subprocess
    locks = ws.root / ".aipm" / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    subprocess.run(["chmod", "-R", "a-w", str(locks)], check=True)
    try:
        monkeypatch.setenv("AIPM_STATE_ROOT", str(ws.root))
        monkeypatch.setenv("AIPM_ROLE", "triager")
        code, out = ws.run("candidate", "new", "--title", "t", "--signal", "SIG-0001", "--problem", "p", "--proposal", "q")
        assert code == 2 and "无法写入引擎状态" in out  # 主检出里没有待办箱可用，如实报错
    finally:
        subprocess.run(["chmod", "-R", "u+w", str(locks)], check=True)


# ---------- 费用 ----------

def json_agent(cost: float, body: str = "echo x >> note.txt") -> str:
    """像 --output-format json 那样在最后输出一行结果。"""
    result = {"result": "做完了", "total_cost_usd": cost, "num_turns": 7, "is_error": False,
              "usage": {"input_tokens": 10, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": 90000, "output_tokens": 3000},
              "modelUsage": {"claude-sonnet-5-5": {}}}
    return f"{body}\necho '{json.dumps(result, ensure_ascii=False)}'"


def test_cost_and_tokens_are_recorded_per_session(started):
    use_agents(started, {"dev": json_agent(0.42), "test": json_agent(0.30)})
    data = json.loads(started.run("dispatch", "--json")[1])
    results = {r["role"]: r for r in data["rounds"][0]["results"]}
    assert results["dev"]["cost_usd"] == 0.42 and results["dev"]["turns"] == 7 and results["dev"]["model"] == "claude-sonnet-5-5"
    assert results["dev"]["tokens"] == {"input": 10, "cache_write": 20000, "cache_read": 90000, "output": 3000}
    assert data["cost_usd"] == {CHG: 0.72}
    log = Path(results["dev"]["log"]).read_text(encoding="utf-8")
    assert log.startswith("做完了") and "费用 0.42 美元" in log  # 日志里是可读的结果，不是整段 JSON


def test_change_pauses_when_agent_cost_exceeds_the_limit(started):
    use_agents(started, {"dev": json_agent(3.0), "test": json_agent(2.5)}, max_cost_usd_per_change=5)
    started.run("dispatch")
    assert started.status()["state"] == "in_progress"
    code, out = started.run("dispatch")
    assert "费用已到 5.50 美元，超过上限 5 美元：已暂停" in out
    s = started.status()
    assert s["state"] == "blocked" and "超过上限" in s["blocked_reason"]
    assert len(calls(started)) == 2  # 超限之后没有再启动会话
    # 人同意继续：费用清零重新计
    assert started.run("resume", "--reason", "值得继续", "--by", "alice")[0] == 0
    assert len(planned(started)) == 2


def test_each_role_gets_its_configured_model_and_effort(started):
    record = 'echo "$AIPM_ROLE model=$AIPM_MODEL effort=$AIPM_EFFORT" >> "$AIPM_STATE_ROOT/.aipm/fake/models.log"'
    use_agents(started, {"dev": record, "test": record})
    text = (started.root / "aipm.yaml").read_text(encoding="utf-8")
    (started.root / "aipm.yaml").write_text(text.replace("    default: fable\n", "    default: fable\n    test: sonnet\n"), encoding="utf-8")
    dispatch(started)
    seen = sorted((started.root / ".aipm" / "fake" / "models.log").read_text(encoding="utf-8").splitlines())
    assert seen == ["dev model=opus effort=medium", "test model=sonnet effort=medium"]  # dev 按通道，test 单独指定


def test_architect_revision_continues_its_previous_session(ws):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    record = 'echo "$AIPM_ROLE $AIPM_SESSION_ARGS" >> "$AIPM_STATE_ROOT/.aipm/fake/sessions.log"\ncp "$AIPM_PROMPT_FILE" "$AIPM_STATE_ROOT/.aipm/fake/$AIPM_ROLE.prompt"\n'
    use_agents(ws, {"architect": record + 'echo x >> "$AIPM_STATE_ROOT/changes/' + CHG + '/notes.md"', "reviewer": record})
    log = lambda: (ws.root / ".aipm" / "fake" / "sessions.log").read_text(encoding="utf-8").splitlines()

    dispatch(ws)
    first = log()[-1].split()
    assert first[:2] == ["architect", "--session-id"]
    assert "你的产出是" in (ws.root / ".aipm" / "fake" / "architect.prompt").read_text(encoding="utf-8")

    ws.write_trace(**TRACE_REST)
    ws.write_body("tech-plan.md", PLAN_BODY)
    review_round(ws, blocker="可以补充埋点说明")
    dispatch(ws)  # 有阻断意见：architect 再次启动，接着上一次的会话
    assert log()[-1].split() == ["architect", "--resume", first[2]]
    prompt = (ws.root / ".aipm" / "fake" / "architect.prompt").read_text(encoding="utf-8")
    assert "接着你上一次的会话继续" in prompt and "未解决的阻断意见" in prompt and "你的产出是" not in prompt

    restore = ws.as_role_env("architect")
    assert ws.run("review", "request")[0] == 0
    restore()
    dispatch(ws)  # 审查的人每次都是新会话，不保存
    assert log()[-1] == "reviewer --no-session-persistence"


def test_resumed_session_is_charged_only_for_its_own_run(ws):
    """接续的会话报告的费用含这个会话之前几次的，引擎只记本次的部分。"""
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    use_agents(ws, {"architect": 'echo x >> "$AIPM_STATE_ROOT/changes/' + CHG + '/notes.md"\nsh "$AIPM_STATE_ROOT/.aipm/fake/report.sh"'})

    def run(reported: float) -> dict:
        (ws.root / ".aipm" / "fake" / "report.sh").write_text(json_agent(reported, "true"), encoding="utf-8")
        return json.loads(ws.run("dispatch", "--json")[1])

    first = run(0.2904)
    ws.write_trace(**TRACE_REST)
    # 留一个 architect 该修的问题（A6 没填），让它被再次启动：只差独立审查时引擎自己请 reviewer，不再启动 architect
    ws.write_body("tech-plan.md", PLAN_BODY.replace("- 新增外部依赖或服务：无", ""))
    second, third = run(0.4344), run(0.50)
    costs = [d["rounds"][0]["results"][0]["cost_usd"] for d in (first, second, third)]
    assert costs == pytest.approx([0.2904, 0.1440, 0.0656])
    assert third["cost_usd"][CHG] == pytest.approx(0.50)  # 合计等于会话最后一次报告的累计值
    assert "本次 0.0656 美元" in Path(third["rounds"][0]["results"][0]["log"]).read_text(encoding="utf-8")
    assert agents.stats(Project(ws.root))["by_change"][0]["cost_usd"] == 0.50

    # 报告值比上次的累计还小，说明这个版本的 Claude Code 只报本次的费用（2.1.277 以前）
    fourth = run(0.05)
    assert fourth["rounds"][0]["results"][0]["cost_usd"] == pytest.approx(0.05)
    assert fourth["cost_usd"][CHG] == pytest.approx(0.55)


def test_failed_session_is_not_continued(ws):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    use_agents(ws, {"architect": 'echo "$AIPM_SESSION_ARGS" >> "$AIPM_STATE_ROOT/.aipm/fake/sessions.log"\nexit 1'})
    dispatch(ws)
    dispatch(ws)
    lines = (ws.root / ".aipm" / "fake" / "sessions.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and all(l.startswith("--session-id ") for l in lines) and lines[0] != lines[1]


# ---------- 会话接续的规则（03-workbench.md 9.5）：接续只为省 token，省不了或会变差就新开 ----------

def _architect_recording_sessions(ws, **settings):
    """走到 architect 阶段，architect 每次记下会话参数、往变更目录里写一行（算有进展）。返回读会话参数的函数。"""
    ws.to_architect()
    record = 'echo "$AIPM_ROLE $AIPM_SESSION_ARGS" >> "$AIPM_STATE_ROOT/.aipm/fake/sessions.log"\n'
    use_agents(ws, {"architect": record + 'echo x >> "$AIPM_STATE_ROOT/changes/' + CHG + '/notes.md"'}, **settings)
    return lambda: [line.split() for line in (ws.root / ".aipm" / "fake" / "sessions.log").read_text(encoding="utf-8").splitlines()]


def _session_reasons(ws) -> list:
    return [(e.get("resumed"), e.get("fresh_reason")) for e in agents.events(Project(ws.root), CHG) if e["type"] == "session"]


def _age_last_session(ws, key: str, minutes: float | None) -> None:
    """把上一次会话的结束时间往前拨（None：去掉，模拟没有结束时间的旧记录）。"""
    from datetime import datetime, timedelta, timezone
    state = agent_state(ws)
    if minutes is None:
        state[key].pop("ended_at")
    else:
        state[key]["ended_at"] = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (ws.state / "agents" / "state.json").write_text(json.dumps(state), encoding="utf-8")


def test_a_session_is_continued_only_within_the_cache_window(ws):
    log = _architect_recording_sessions(ws)
    key = f"{CHG}:architect:draft"
    dispatch(ws)
    first = log()[-1]
    assert first[1] == "--session-id" and agent_state(ws)[key]["ended_at"]
    dispatch(ws)  # 刚结束：接续
    assert log()[-1] == ["architect", "--resume", first[2]]
    _age_last_session(ws, key, 6)  # 起步值 5 分钟：超过了就新开
    result = dispatch(ws)[0]["results"][0]
    assert log()[-1][1] == "--session-id" and log()[-1][2] != first[2]
    assert (result["resumed"], result["fresh_reason"]) == (False, "expired")
    _age_last_session(ws, key, None)  # 记录里没有结束时间的旧记录：按超过了处理
    dispatch(ws)
    assert log()[-1][1] == "--session-id"
    # 启动会话的记录里写明是接续还是新开、新开的原因
    assert _session_reasons(ws) == [(False, "first"), (True, None), (False, "expired"), (False, "expired")]


def test_resume_within_minutes_zero_never_continues(ws):
    log = _architect_recording_sessions(ws, resume_within_minutes=0)
    dispatch(ws)
    dispatch(ws)
    assert [line[1] for line in log()] == ["--session-id", "--session-id"]
    assert _session_reasons(ws) == [(False, "first"), (False, "disabled")]


def test_going_back_to_an_earlier_stage_starts_new_sessions(ws):
    log = _architect_recording_sessions(ws)
    key = f"{CHG}:architect:draft"
    dispatch(ws)
    assert agent_state(ws)[key]["session"]
    assert ws.run("regress", "--to", "design", "--reason", "spec 要补一条", "--by", "alice")[0] == 0
    state = agent_state(ws)
    assert "session" not in state[key] and state[key]["no_progress"] == 0 and state["_fresh"][CHG]["why"] == "regress"
    ws.review_pass("spec")
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    assert ws.status()["stage"] == "architect"
    dispatch(ws)
    assert log()[-1][1] == "--session-id" and log()[-1][2] != log()[0][2]
    assert _session_reasons(ws)[-1] == (False, "regress")


def test_why_a_session_is_new_is_decided_from_the_record():
    job = agents.Job(f"{CHG}:architect:draft", "agent", "architect", CHG, Path("."), "x")
    conf = {"resume_roles": ["architect"]}
    at = "2026-12-07T10:10:00Z"
    ran = {"exit": 0, "timed_out": False, "progressed": True, "log": "", "started_at": "2026-12-07T10:00:00Z"}
    saved = {job.key: {"session": "s1", "ended_at": "2026-12-07T10:08:00Z", "last": ran}}
    assert agents.resume_decision(conf, saved, job, at) == ("s1", None)
    assert agents.resume_decision({**conf, "resume_within_minutes": 1}, saved, job, at) == (None, "expired")
    assert agents.resume_decision({**conf, "resume_within_minutes": 0}, saved, job, at) == (None, "disabled")
    assert agents.resume_decision({**conf, "resume_within_minutes": "很久"}, saved, job, at) == (None, "disabled")  # 写错了按 0
    assert agents.resume_decision({**conf, "resume_within_minutes": None}, saved, job, at) == ("s1", None)  # 空着用起步值
    assert agents.resume_decision({"resume_roles": []}, saved, job, at) == (None, "not_resumable")
    reviewer = agents.Job(f"{CHG}:reviewer:review", "agent", "reviewer", CHG, Path("."), "x")
    assert agents.resume_decision({"resume_roles": ["reviewer"]}, {reviewer.key: saved[job.key]}, reviewer, at) == (None, "not_resumable")
    assert agents.resume_decision(conf, {}, job, at) == (None, "first")
    assert agents.resume_decision(conf, {job.key: {"last": ran}}, job, at) == (None, "unsaved")
    batch = agents.Job(job.key, "agent", "architect", CHG, Path("."), "x", batch=["T-02"])
    assert agents.resume_decision(conf, saved, batch, at) == (None, "batch")
    for why in ("resume", "suspended", "regress"):
        marked = {**saved, "_fresh": {CHG: {"why": why, "at": "2026-12-07T10:05:00Z"}}}
        assert agents.resume_decision(conf, marked, job, at) == (None, why)
    later = {**saved, "_fresh": {CHG: {"why": "regress", "at": "2026-12-07T09:00:00Z"}}}  # 之后又运行过：按平常的规则
    assert agents.resume_decision(conf, later, job, at) == ("s1", None)


def test_review_that_never_converges_goes_to_a_human(ws):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.write_trace(**TRACE_REST)
    ws.write_body("tech-plan.md", PLAN_BODY)
    # architect 每次都说改好了，reviewer 每次都说没有：双方都有动作，无进展检测发现不了
    use_agents(ws, ARGUING)
    restore = ws.as_role_env("architect")
    assert ws.run("review", "request")[0] == 0
    restore()

    dispatch(ws, "--rounds", "12")
    roles = [c[0] for c in calls(ws)]
    assert roles == ["reviewer", "architect", "reviewer", "architect", "reviewer"]  # 审了三轮就停，没有第四次修改
    s = ws.status()
    assert s["state"] == "blocked" and "审查了 3 轮" in s["blocked_reason"]
    assert "可以补充埋点说明" in ws.run("signal", "list")[1]

    assert ws.run("resume", "--reason", "按 reviewer 的意见改", "--by", "alice")[0] == 0  # 人裁决后轮数从头计
    assert planned(ws) == [(CHG, "architect", "根据审查意见和闸门结果修改技术方案")]


def stream_agent(five_hour: float, seven_day: float, resets: int = 4102444800, body: str = "echo x >> note.txt") -> str:
    """像 --output-format stream-json 那样逐行输出事件：中间有额度事件，最后是结果。"""
    limit = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour", "utilization": five_hour, "unifiedWindows": {
        "five_hour": {"utilization": five_hour, "resetsAt": resets}, "seven_day": {"utilization": seven_day, "resetsAt": resets}}}}
    result = {"type": "result", "result": "做完了", "total_cost_usd": 0.5, "num_turns": 3, "is_error": False,
              "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 3, "output_tokens": 4}, "modelUsage": {"claude-fable-5-2": {}}}
    events = [{"type": "system", "subtype": "init"}, limit, {"type": "assistant", "message": {}}, result]
    return body + "\n" + "\n".join(f"echo '{json.dumps(e, ensure_ascii=False)}'" for e in events)


def test_quota_use_is_recorded_per_session_and_per_change(started):
    use_agents(started, {"dev": stream_agent(0.30, 0.10), "test": stream_agent(0.30, 0.10)}, max_parallel=1)
    data = json.loads(started.run("dispatch", "--json")[1])
    results = data["rounds"][0]["results"]
    assert results[0]["cost_usd"] == 0.5 and results[0]["quota"]["five_hour"] == {"percent": 30.0, "resets_at": 4102444800}
    assert data["quota"]["seven_day"]["percent"] == 10.0
    assert data["quota_used"] == {CHG: {}}  # 第一次看到额度，没有可比的上一个值

    for role, body in {"dev": stream_agent(0.325, 0.11), "test": stream_agent(0.34, 0.11)}.items():
        (started.root / ".aipm" / "fake" / f"{role}.sh").write_text(RECORD + body + "\n", encoding="utf-8")
    code, out = started.run("dispatch")
    assert code == 0 and "5 小时额度 32.5%（这次 +2.5）" in out and "7 天额度 11%（这次 +1）" in out
    data = json.loads(started.run("dispatch", "--json", "--dry-run")[1])
    assert data["quota_used"] == {CHG: {"five_hour": 4.0, "seven_day": 1.0}}  # 两个会话合计，不重复算


def test_sessions_wait_only_when_quota_is_used_up(started):
    use_agents(started, {"dev": stream_agent(0.95, 0.20), "test": stream_agent(0.95, 0.20)})
    dispatch(started)
    before = len(calls(started))
    for role in ("dev", "test"):
        (started.root / ".aipm" / "fake" / f"{role}.sh").write_text(RECORD + stream_agent(1.0, 0.20) + "\n", encoding="utf-8")
    assert "暂不启动会话" not in started.run("dispatch")[1] and len(calls(started)) > before  # 95% 还没用完，照常启动
    before = len(calls(started))
    code, out = started.run("dispatch")
    assert code == 0 and "暂不启动会话：5 小时额度已用 100%，达到 100% 的暂缓线" in out
    assert len(calls(started)) == before and started.status()["state"] == "in_progress"  # 没启动会话，变更也没被暂停

    # 重置时间过了：照常启动
    state = started.state / "agents" / "state.json"
    data = json.loads(state.read_text(encoding="utf-8"))
    data["_quota"]["five_hour"]["resets_at"] = 1
    state.write_text(json.dumps(data), encoding="utf-8")
    dispatch(started)
    assert len(calls(started)) > before


def test_single_result_output_without_quota_still_works(started):
    use_agents(started, {"dev": json_agent(0.42), "test": json_agent(0.30)})
    data = json.loads(started.run("dispatch", "--json")[1])
    assert data["quota"] == {} and all(r["quota"] is None for r in data["rounds"][0]["results"])


def test_model_follows_the_lane_and_changes_when_the_lane_is_escalated(started):
    record = 'echo "$AIPM_ROLE $AIPM_MODEL" >> "$AIPM_STATE_ROOT/.aipm/fake/models.log"\necho x >> note.txt'
    use_agents(started, {"dev": record, "test": record})
    seen = lambda: sorted(set((started.root / ".aipm" / "fake" / "models.log").read_text(encoding="utf-8").splitlines()))
    dispatch(started)
    assert seen() == ["dev opus", "test opus"]  # feature 通道：常规变更
    with Project(started.root).change(CHG).locked_status() as status:
        status["lane"] = "critical"
    dispatch(started)
    assert seen() == ["dev fable", "dev opus", "test fable", "test opus"]  # 升级之后的会话换成最强的


def test_roles_that_work_before_the_lane_is_known_use_the_strongest_model(ws):
    project = Project(ws.root)
    job = lambda role, change: agents.Job(f"x:{role}", "agent", role, change, ws.root, "")
    assert agents.model_for(project, job("triager", None)) == "fable"
    assert agents.model_for(project, job("planner", CHG)) == "fable"
    assert agents.model_for(project, job("designer", CHG)) == "opus" and agents.model_for(project, job("reviewer", CHG)) == "opus"


def test_every_session_and_pause_is_logged_and_summarised(started):
    use_agents(started, {"dev": stream_agent(0.30, 0.10), "test": "exit 3"}, max_parallel=1)
    dispatch(started)
    (started.root / ".aipm" / "fake" / "dev.sh").write_text(RECORD + stream_agent(0.32, 0.10) + "\n", encoding="utf-8")
    dispatch(started)  # test 第二次失败：变更被暂停
    rows = agents.events(Project(started.root))
    first = next(r for r in rows if r["type"] == "session" and r["role"] == "dev")
    assert (first["lane"], first["stage"], first["model"], first["model_configured"], first["effort"]) == ("feature", "develop", "claude-fable-5-2", "opus", "medium")
    assert first["turns"] == 3 and first["tokens"]["output"] == 4 and first["progressed"] and "seconds" in first
    assert [r["type"] for r in rows].count("pause") == 1

    data = json.loads(started.run("stats", "--json")[1])
    by = {(r["model"], r["role"]): r for r in data["by_model_role"]}
    assert by[("claude-fable-5-2", "dev")]["sessions"] == 2 and by[("claude-fable-5-2", "dev")]["quota_used"] == {"five_hour": 2.0}
    assert by[("opus", "test")]["failed"] == 2  # 没有用量输出的会话，按配置的模型归类
    change = data["by_change"][0]
    assert change["change"] == CHG and change["lanes"] == ["feature"] and change["cost_usd"] == 1.0
    text = started.run("stats")[1]
    assert "test 失败，退出码 3" in text and "被暂停：连续 2 次没有进展" in text


def test_stats_show_how_the_review_went(ws):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.write_trace(**TRACE_REST)
    ws.write_body("tech-plan.md", PLAN_BODY)
    use_agents(ws, ARGUING)
    restore = ws.as_role_env("architect")
    assert ws.run("review", "request")[0] == 0
    restore()
    dispatch(ws, "--rounds", "12")
    data = json.loads(ws.run("stats", "--json")[1])
    change = data["by_change"][0]
    assert change["review_rounds"] == 3 and change["blockers_after_each_review"] == [1, 1, 1]
    assert any("审查了 3 轮" in a for a in data["attention"])
    assert ws.run("stats")[0] == 0


# ---------- 会话没有启动起来（登录失效、连不上模型接口……）：不是角色的问题 ----------

SIGN_IN = "Failed to refresh OAuth token: can't save to the Keychain."


def dead_agent(message: str = SIGN_IN, code: int = 1) -> str:
    """像 Claude Code 登录失效时那样：一条出错的结果，模型一个 token 都没有用，退出码非零。"""
    result = {"result": message, "total_cost_usd": 0, "num_turns": 1, "is_error": True,
              "usage": {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}}
    return f"echo {shlex.quote(json.dumps(result, ensure_ascii=False))}\nexit {code}"


def replace_agent(ws, role: str, body: str) -> None:
    (ws.root / ".aipm" / "fake" / f"{role}.sh").write_text(RECORD + body + "\n", encoding="utf-8")


def agent_state(ws) -> dict:
    return json.loads((ws.state / "agents" / "state.json").read_text(encoding="utf-8"))


def test_only_a_failed_session_that_used_no_tokens_counts_as_never_started():
    zero = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    assert agents.never_ran(1, {"tokens": zero, "is_error": True}, f"{SIGN_IN}\n\n[费用 0 美元]\n") == SIGN_IN
    assert agents.never_ran(1, {"tokens": zero}, "\n[费用 0 美元]\n") == "退出码 1，没有别的输出"
    assert agents.never_ran(0, {"tokens": zero, "is_error": True}, "额度用完了") == "额度用完了"  # 退出码是 0 但结果是出错
    assert agents.never_ran(0, {"tokens": zero}, "什么也没做") is None  # 正常结束的不算
    assert agents.never_ran(1, {"tokens": {**zero, "input": 12}}, "做到一半出错") is None  # 模型运行过：是这次会话的失败
    assert agents.never_ran(None, {"tokens": zero}, "超时") is None
    assert agents.never_ran(1, {"unreadable": "输出里没有结果", "assumed_usd": 1.0}, "sh: claude: not found") is None  # 不知道运行了没有
    assert agents.never_ran(1, {}, "x") is None


def test_sessions_that_never_started_are_not_blamed_on_the_roles(started):
    use_agents(started, {"dev": dead_agent(), "test": dead_agent()})
    code, out = started.run("dispatch", "--json")
    data = json.loads(out)
    assert code == 1  # 结果是否定的：定时任务能告警
    assert all(r["not_started"] == SIGN_IN and r["ok"] is False for r in data["rounds"][0]["results"])
    state = agent_state(started)
    assert state[f"{CHG}:dev:tasks"]["no_progress"] == 0 and state[f"{CHG}:test:tasks"]["no_progress"] == 0
    assert data["not_started"]["signal"] is None and not list((started.state / "signals").glob("SIG-*.yaml"))  # 一次不提醒
    assert "没有启动起来" in Path(data["rounds"][0]["results"][0]["log"]).read_text(encoding="utf-8")

    code, out = started.run("dispatch")
    assert code == 1 and f"dev：没有启动起来（{SIGN_IN}）" in out and "不算 dev 没有进展" in out
    assert "会话连续 2 次没有启动起来：已提醒人处理（信号 SIG-0001）" in out
    reminder = yaml.safe_load((started.state / "signals" / "SIG-0001.yaml").read_text(encoding="utf-8"))
    assert reminder["type"] == "reminder" and reminder["change"] is None and reminder["severity"] == "high"
    assert SIGN_IN in reminder["summary"] and f"{CHG}:dev:tasks" in reminder["summary"]
    s = started.status()
    assert s["state"] == "in_progress"  # 变更没有被暂停：问题不在变更里
    assert agent_state(started)[f"{CHG}:dev:tasks"]["no_progress"] == 0

    # 还是启动不了：照样试（很快、不花钱），不再重复提醒
    assert started.run("dispatch")[0] == 1
    assert len(list((started.state / "signals").glob("SIG-*.yaml"))) == 1
    stats = started.run("stats")[1]
    assert f"的会话没有启动起来（{SIGN_IN}）" in stats and "被暂停：会话启动不了" in stats

    # 人处理好了登录：照常启动，引擎自己关掉提醒
    replace_agent(started, "dev", json_agent(0.1))
    replace_agent(started, "test", json_agent(0.1))
    code, out = started.run("dispatch", "--json")
    assert code == 0 and json.loads(out)["not_started"] is None
    closed = yaml.safe_load((started.state / "signals" / "SIG-0001.yaml").read_text(encoding="utf-8"))
    assert closed["status"] == "dismissed" and closed["dismissed"]["by"] == "engine"
    assert "_not_started" not in agent_state(started)


def test_dispatch_stops_trying_once_a_human_has_been_told(started):
    use_agents(started, {"dev": dead_agent(), "test": dead_agent()})
    code, out = started.run("dispatch", "--json", "--rounds", "6")
    assert code == 1 and len(json.loads(out)["rounds"]) == 2
    assert [c[0] for c in calls(started)].count("dev") == 2


def test_one_session_failing_to_start_does_not_hold_back_the_others(started):
    use_agents(started, {"dev": dead_agent("model not found"), "test": json_agent(0.1)})
    code, out = started.run("dispatch", "--json")
    results = {r["role"]: r for r in json.loads(out)["rounds"][0]["results"]}
    assert code == 1 and results["dev"]["not_started"] == "model not found" and results["test"]["ok"] and not results["test"]["not_started"]
    assert list(agent_state(started)["_not_started"]["jobs"]) == [f"{CHG}:dev:tasks"]
    started.run("dispatch")
    reminder = yaml.safe_load((started.state / "signals" / "SIG-0001.yaml").read_text(encoding="utf-8"))
    assert "model not found" in reminder["summary"] and f"{CHG}:test" not in reminder["summary"]


def test_a_session_that_never_started_does_not_use_up_a_rework_round(ws):
    """演练里撞到的：designer 的会话登录不了，引擎带着“根据闸门结果修改 spec”一再启动它，最后记成 designer 没有进展。"""
    use_agents(ws, {"designer": dead_agent()}, max_no_progress=10)
    set_config(ws, "max_rework_rounds: 3", "max_rework_rounds: 2")
    ws.to_design()
    for _ in range(4):
        assert ws.run("dispatch")[0] == 1
    s = ws.status()
    assert s["state"] == "in_progress" and not (s.get("rework") or {}).get("designer")
    assert agent_state(ws)[next(k for k in agent_state(ws) if ":designer:" in k)]["no_progress"] == 0

    # 登录好了之后，designer 该有的机会一次不少：起草一次，再被退回 2 次
    replace_agent(ws, "designer", 'echo "- 又写了一行" >> "$PWD/changes/CHG-0001/spec.md"')
    before = len(calls(ws))
    code, out = ws.run("dispatch", "--rounds", "8")
    assert code == 0, out
    assert [c[0] for c in calls(ws)][before:] == ["designer"] * 3
    assert ws.status()["rework"]["designer"]["attempts"] == 2
