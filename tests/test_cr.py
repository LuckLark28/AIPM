"""变更请求、测试仲裁、熔断。在临时目录的真实 git 仓库里跑。"""
from __future__ import annotations

import copy

import pytest
import yaml

from conftest import PLAN_BODY, SPEC_BODY, TRACE_AC, TRACE_REST
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401  （夹具）

EVIDENCE = "spec.md#AC-1::注册后进入引导第一步"


def cr(ws, cr_id="CR-001") -> dict:
    return yaml.safe_load((ws.state_dir / "change-requests" / f"{cr_id}.yaml").read_text(encoding="utf-8"))


def new_cr(ws, monkeypatch, role="dev", target="tech-plan", touches=(f"changes/{CHG}/trace.yaml",), extra=()):
    ws.as_role(monkeypatch, role)
    args = ["cr", "new", "--target", target, "--task", "T-01", "--claim", "范围不够", "--evidence", EVIDENCE,
            "--proposed", "扩大 T-01 的范围", *extra]
    for t in touches:
        args += ["--touches", t]
    result = ws.run(*args)
    ws.as_role(monkeypatch, None)
    return result


def widen_scope(ws, message="扩大 T-01 的范围") -> None:
    """architect 的修改：让 T-01 也能改 src/shared/。"""
    rest = copy.deepcopy(TRACE_REST)
    rest["tasks"][0]["scope"].append("src/shared/**")
    ws.write_trace(**rest)
    ws.commit_all(message)


def guard(ws, monkeypatch, role, rel) -> tuple[int, str]:
    """在变更的工作区里（architect、designer 工作的地方）判断能不能写。"""
    ws.as_role(monkeypatch, role)
    monkeypatch.chdir(ws.work)
    result = ws.run("guard", "write", "--path", str(ws.work / rel))
    monkeypatch.chdir(ws.root)
    ws.as_role(monkeypatch, None)
    return result


def as_agent(ws, monkeypatch, role, *argv) -> tuple[int, str]:
    ws.as_role(monkeypatch, role)
    result = ws.run(*argv)
    ws.as_role(monkeypatch, None)
    return result


# ---------- L1：改技术方案 ----------

def test_l1_change_request_end_to_end(started, monkeypatch):
    as_agent(started, monkeypatch, "dev", "task", "start", "T-01")
    code, out = new_cr(started, monkeypatch)
    assert code == 0, out
    c = cr(started)
    assert (c["level"], c["status"], c["requires_human"], c["raised_by"]) == ("L1", "open", False, "dev")
    s = started.status()
    assert s["tasks"]["T-01"] == {"status": "blocked", "blocked_by": "CR-001"}
    assert s["tasks"]["T-02"]["status"] == "pending"  # 无关任务不受影响
    assert s["change_requests"] == {"open": ["CR-001"], "l2_plus_count": 0}
    # 被阻塞的任务不能标记完成
    assert as_agent(started, monkeypatch, "dev", "task", "done", "T-01")[0] == 2

    # 采纳之前 architect 不能动上游文档；提出者不能自己裁决
    assert "没有已采纳" in guard(started, monkeypatch, "architect", f"changes/{CHG}/trace.yaml")[1]
    assert "reviewer 或人" in as_agent(started, monkeypatch, "dev", "cr", "resolve", "CR-001", "--accept", "--reason", "x")[1]
    assert as_agent(started, monkeypatch, "reviewer", "cr", "resolve", "CR-001", "--accept", "--reason", "合理")[0] == 0
    assert cr(started)["status"] == "accepted"

    # 采纳之后 architect 能改技术方案，但 L1 不够改契约和 spec
    assert guard(started, monkeypatch, "architect", f"changes/{CHG}/trace.yaml")[0] == 0
    assert guard(started, monkeypatch, "architect", f"changes/{CHG}/tech-plan.md")[0] == 0
    assert "最高是 L1" in guard(started, monkeypatch, "architect", "contracts/schema.sql")[1]
    assert "最高是 L1" in guard(started, monkeypatch, "architect", f"changes/{CHG}/spec.md")[1]
    assert guard(started, monkeypatch, "dev", f"changes/{CHG}/trace.yaml")[0] == 2

    code, out = as_agent(started, monkeypatch, "architect", "cr", "apply", "CR-001")
    assert code == 2 and "没有任何已提交的改动" in out
    widen_scope(started)
    code, out = as_agent(started, monkeypatch, "architect", "cr", "apply", "CR-001")
    assert code == 0, out
    assert "dev 的工作区已同步上游改动" in out and "test 的工作区已同步上游文档和契约" in out
    c = cr(started)
    assert c["status"] == "applied" and list(c["resolution"]["applied_files"]) == [f"changes/{CHG}/trace.yaml"]
    s = started.status()
    assert s["tasks"]["T-01"] == {"status": "pending", "blocked_by": None}  # 需要重做
    assert s["change_requests"]["open"] == []
    # 工作区里已经是新的方案，新范围立即生效
    assert "src/shared/**" in (started.wt("dev") / "changes" / CHG / "trace.yaml").read_text(encoding="utf-8")
    monkeypatch.chdir(started.wt("dev"))
    started.as_role(monkeypatch, "dev")
    assert started.run("guard", "write", "--path", str(started.wt("dev") / "src/shared/util.ts"))[0] == 0
    monkeypatch.chdir(started.root)

    # 之后照常完成并合并，V5 放行经变更请求改动的上游文件
    commit_file(started.wt("dev"), "src/shared/util.txt", "T-01 公共工具")
    started.finish_all_work(monkeypatch)
    code, out = started.run("develop", "merge")
    assert code == 0, out
    checks = started.check()
    assert {k: v["status"] for k, v in checks.items() if k.startswith("V")} == {**{f"V{i}": "pass" for i in range(1, 7)}, "V7": "skip", "V8": "skip",
                                                                                "V9": "pass", "V10": "fail"}
    started.review_pass("code")  # 只差独立的代码审查（审查报告 C1）
    assert started.run("submit")[0] == 0 and started.status()["stage"] == "deploy"


def test_upstream_edit_after_apply_is_caught(started, monkeypatch):
    new_cr(started, monkeypatch)
    started.run("cr", "resolve", "CR-001", "--accept", "--reason", "合理", "--by", "alice")
    widen_scope(started)
    assert started.run("cr", "apply", "CR-001", "--by", "alice")[0] == 0
    assert started.check()["V5"]["status"] == "pass"
    # 落实之后再偷偷改一次
    rest = copy.deepcopy(TRACE_REST)
    rest["tasks"][0]["scope"] += ["src/shared/**", "src/billing/**"]
    started.write_trace(**rest)
    started.commit_all("再扩大一点")
    assert "与变更请求落实时的内容不一致" in "\n".join(started.check()["V5"]["messages"])


def test_rejected_request_restores_task_status(started, monkeypatch):
    as_agent(started, monkeypatch, "dev", "task", "start", "T-01")
    new_cr(started, monkeypatch)
    code, out = started.run("cr", "resolve", "CR-001", "--reject", "--reason", "现有范围够用", "--by", "alice")
    assert code == 0 and "已驳回" in out
    assert cr(started)["status"] == "rejected"
    assert started.status()["tasks"]["T-01"] == {"status": "in_progress", "blocked_by": None}
    assert started.run("cr", "list")[1].strip() == "没有未关闭的变更请求。"
    assert "CR-001" in started.run("cr", "list", "--all")[1]


def test_apply_must_pass_architect_gates(started, monkeypatch):
    new_cr(started, monkeypatch)
    started.run("cr", "resolve", "CR-001", "--accept", "--reason", "合理", "--by", "alice")
    rest = copy.deepcopy(TRACE_REST)
    rest["tests"] = []  # 改坏：AC-1 没有测试了
    started.write_trace(**rest)
    started.commit_all("改坏的方案")
    code, out = started.run("cr", "apply", "CR-001", "--by", "alice")
    assert code == 2 and "没有通过 architect 阶段的闸门" in out and "A1" in out
    assert cr(started)["status"] == "accepted"


def test_new_request_validates_input(started, monkeypatch):
    started.as_role(monkeypatch, "dev")
    base = ["cr", "new", "--target", "tech-plan", "--claim", "c", "--proposed", "p"]
    assert "必须有证据" in started.run(*base, "--touches", f"changes/{CHG}/trace.yaml")[1]
    assert "出处::原文" in started.run(*base, "--evidence", "没有分隔符")[1]
    assert "--touches" in started.run(*base, "--evidence", EVIDENCE)[1]
    assert "不存在的任务" in started.run(*base, "--evidence", EVIDENCE, "--touches", "x", "--task", "T-99")[1]
    assert "不需要变更请求" in started.run(*base, "--evidence", EVIDENCE, "--touches", "src/onboarding/a.ts")[1]
    assert not (started.state_dir / "change-requests" / "CR-001.yaml").exists()


# ---------- L2：改契约 ----------

def test_level_follows_the_files_not_the_declared_target(started, monkeypatch):
    code, out = new_cr(started, monkeypatch, target="tech-plan", touches=("contracts/schema.sql",))
    assert code == 0 and "target 已从 tech-plan 上调为 contract" in out
    c = cr(started)
    assert (c["level"], c["breaking"], c["requires_human"]) == ("L2", True, True)
    assert started.status()["change_requests"]["l2_plus_count"] == 1
    code, out = as_agent(started, monkeypatch, "reviewer", "cr", "resolve", "CR-001", "--accept", "--reason", "x")
    assert code == 2 and "需要人裁决" in out


def test_apply_refuses_changes_above_the_request_level(started, monkeypatch):
    new_cr(started, monkeypatch)
    started.run("cr", "resolve", "CR-001", "--accept", "--reason", "合理", "--by", "alice")
    commit_file(started.work, "contracts/schema.sql", "顺便改契约", "CREATE TABLE t (id TEXT);\n")
    code, out = started.run("cr", "apply", "CR-001", "--by", "alice")
    assert code == 2 and "是 L1，不能改动：contracts/schema.sql" in out


def test_compatible_contract_change_is_verified_at_apply(started, monkeypatch):
    commit_file(started.work, "README.md", "无关提交")  # 让契约文件先存在于 baseline 之后也无妨
    code, out = new_cr(started, monkeypatch, target="contract", touches=("contracts/ui-manifest.yaml",), extra=("--compatible",))
    assert code == 0, out
    c = cr(started)
    assert (c["level"], c["breaking"], c["requires_human"]) == ("L2", False, False)
    assert as_agent(started, monkeypatch, "reviewer", "cr", "resolve", "CR-001", "--accept", "--reason", "只新增")[0] == 0
    assert guard(started, monkeypatch, "architect", "contracts/ui-manifest.yaml")[0] == 0

    manifest = "pages:\n  - id: onboarding\n    states: [{id: ready, testid: onboarding-ready}]\n"
    commit_file(started.work, "contracts/ui-manifest.yaml", "新增页面", manifest)
    assert as_agent(started, monkeypatch, "architect", "cr", "apply", "CR-001")[0] == 0

    # 第二个请求声称兼容，实际删了一行：落实时被发现，转人确认
    new_cr(started, monkeypatch, target="contract", touches=("contracts/ui-manifest.yaml",), extra=("--compatible",))
    as_agent(started, monkeypatch, "reviewer", "cr", "resolve", "CR-002", "--accept", "--reason", "只新增")
    commit_file(started.work, "contracts/ui-manifest.yaml", "改名", manifest.replace("onboarding-ready", "onboarding-done"))
    code, out = as_agent(started, monkeypatch, "architect", "cr", "apply", "CR-002")
    assert code == 2 and "不向后兼容" in out and "onboarding-ready 被移除或改名" in out
    c = cr(started, "CR-002")
    assert (c["status"], c["breaking"], c["requires_human"]) == ("accepted", True, True)
    assert as_agent(started, monkeypatch, "architect", "cr", "apply", "CR-002")[0] == 2
    assert started.run("cr", "apply", "CR-002", "--by", "alice")[0] == 0


# ---------- L3：改 spec ----------

def test_l3_request_pauses_change_and_sends_it_back_to_design(started, monkeypatch):
    as_agent(started, monkeypatch, "dev", "task", "start", "T-01")
    code, out = new_cr(started, monkeypatch, target="spec", touches=(f"changes/{CHG}/spec.md",))
    assert code == 0 and "变更暂停" in out
    s = started.status()
    assert (s["state"], s["blocked_reason"]) == ("blocked", "CR-001")
    # 暂停期间所有 agent 都不能写
    monkeypatch.chdir(started.wt("dev"))
    started.as_role(monkeypatch, "dev")
    assert "文档已冻结" in started.run("guard", "write", "--path", str(started.wt("dev") / "src/onboarding/a.ts"))[1]
    monkeypatch.chdir(started.root)
    assert "需要人裁决" in as_agent(started, monkeypatch, "reviewer", "cr", "resolve", "CR-001", "--accept", "--reason", "x")[1]
    assert "aipm cr resolve" in started.run("resume", "--reason", "x", "--by", "alice")[1]

    code, out = started.run("cr", "resolve", "CR-001", "--accept", "--reason", "AC-1 确实漏了情况", "--by", "alice")
    assert code == 0 and "退回 design" in out
    s = started.status()
    assert (s["stage"], s["state"], s["blocked_reason"]) == ("design", "in_progress", None)
    assert s["tasks"]["T-01"]["status"] == "pending" and s["change_requests"]["open"] == ["CR-001"]
    assert [(a["artifact"], a["decision"]) for a in s["approvals"]][-1] == ("spec.md", "superseded")

    # designer 现在可以改 spec，改完不会被“批准后不可改”拦住；intent 仍然受保护
    assert guard(started, monkeypatch, "designer", f"changes/{CHG}/spec.md")[0] == 0
    started.write_body("spec.md", SPEC_BODY.replace("进入引导第一步", "进入引导第一步；已完成引导的用户不再进入"))
    assert started.check()["G1"]["status"] == "pass"
    (started.dir / "intent.md").write_text((started.dir / "intent.md").read_text(encoding="utf-8") + "\n改一下\n", encoding="utf-8")
    assert started.check()["G1"]["status"] == "fail"
    git(started.work, "checkout", "--", f"changes/{CHG}/intent.md")

    started.review_pass("spec")  # spec 改了：design 出口的独立审查重新做（审查报告 C2）
    assert started.run("submit")[0] == 0 and started.run("approve", "--by", "alice")[0] == 0
    started.commit_all("修改后的 spec")
    started.review_clean()  # spec 改了，方案要按新的 spec 重新审查
    code, out = started.run("submit")  # architect：方案不用改，没有命中条件审批
    assert code == 0 and "CR-001 已随上游文档的重新审批落实" in out, out
    s = started.status()
    assert (s["stage"], s["state"]) == ("develop", "in_progress")
    assert s["baseline_commit"] == git(started.work, "rev-parse", "HEAD")
    assert cr(started)["status"] == "applied" and s["change_requests"]["open"] == []
    assert set(s["tasks"]) == {"T-01", "T-02"}
    # 旧的工作区同步后继续用
    assert "已同步" in started.run("develop", "sync")[1]
    assert "已完成引导的用户不再进入" in (started.wt("test") / "changes" / CHG / "spec.md").read_text(encoding="utf-8")


# ---------- 测试争议 ----------

def fail_until_exhausted(ws) -> str:
    out = ""
    for _ in range(4):  # 第一次失败不算修复，之后三次用完额度
        code, out = ws.run("test", "result", "TS-01", "fail")
        assert code == 0
    return out


def dispute(ws, monkeypatch):
    ws.as_role(monkeypatch, "dev")
    result = ws.run("cr", "new", "--target", "test", "--test", "TS-01", "--task", "T-01", "--claim", "测试断言与 AC-1 不符",
                    "--evidence", EVIDENCE, "--proposed", "断言应检查进入第一步")
    ws.as_role(monkeypatch, None)
    return result


def test_fix_attempts_are_limited(started):
    assert "已尝试修复 0/3 次" in started.run("test", "result", "TS-01", "fail")[1]
    assert "已尝试修复 1/3 次" in started.run("test", "result", "TS-01", "fail")[1]
    assert started.run("test", "result", "TS-01", "pass")[0] == 0
    # “已核对通过”只由引擎在 V7 通过时记录，agent 报告的通过只中断连续失败的计数
    assert started.status()["tests"]["TS-01"]["status"] == "pending"
    out = fail_until_exhausted(started)
    assert "次数已用完" in out and "aipm cr new --target test --test TS-01" in out
    assert started.status()["state"] == "in_progress"
    assert started.run("test", "result", "TS-99", "fail")[0] == 2


def test_arbitration_bundle_contains_no_implementation(started, monkeypatch):
    commit_file(started.wt("dev"), "src/onboarding/impl.txt", "T-01 实现")
    commit_file(started.wt("test"), "tests/unit/onboarding/redirect.test.ts", "T-02 单测", "expect(step).toBe(2)\n")
    code, out = dispute(started, monkeypatch)
    assert code == 0 and "aipm cr brief CR-001" in out
    assert started.status()["tests"]["TS-01"]["status"] == "disputed"
    assert "正在争议中" in started.run("test", "result", "TS-01", "fail")[1]

    code, out = started.run("cr", "brief", "CR-001")
    assert code == 0 and "AIPM_ROLE=arbiter" in out
    bundle = started.root / ".aipm" / "arbitration" / CHG / "CR-001"
    files = sorted(p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file())
    assert files == ["CR-001.yaml", "README.md", "disputed-test/redirect.test.ts", "spec.md"]
    assert (bundle / "disputed-test" / "redirect.test.ts").read_text(encoding="utf-8") == "expect(step).toBe(2)\n"


def test_verdict_code_wrong_resets_attempts_once_then_escalates(started, monkeypatch):
    as_agent(started, monkeypatch, "dev", "task", "start", "T-01")
    fail_until_exhausted(started)
    dispute(started, monkeypatch)
    code, out = as_agent(started, monkeypatch, "dev", "cr", "arbitrate", "CR-001", "--verdict", "test_wrong", "--reasoning", "x")
    assert code == 2 and "只能由 arbiter 或人" in out

    code, out = as_agent(started, monkeypatch, "arbiter", "cr", "arbitrate", "CR-001", "--verdict", "code_wrong",
                         "--cite", "spec.md#AC-1", "--reasoning", "断言与 AC-1 一致")
    assert code == 0 and "修复次数已重置一次" in out
    c = cr(started)
    assert c["status"] == "rejected" and c["arbitration"]["verdict"] == "code_wrong"
    s = started.status()
    assert s["tests"]["TS-01"] == {"status": "failing", "fix_attempts": 0, "disputes": 1, "reset_used": True}
    assert s["tasks"]["T-01"] == {"status": "in_progress", "blocked_by": None}

    # 再次用完额度：转人工，变更暂停
    for _ in range(3):
        code, out = started.run("test", "result", "TS-01", "fail")
    assert "变更暂停" in out
    s = started.status()
    assert s["state"] == "blocked" and "TS-01" in s["blocked_reason"]
    assert s["paused"]["gate"] == "修复次数" and "TS-01" in s["paused"]["quote"] and s["paused"]["commands"]  # 和别的暂停一样交给人
    assert yaml.safe_load((started.state / "signals" / f"{s['paused']['signal']}.yaml").read_text(encoding="utf-8"))["type"] == "reminder"
    assert as_agent(started, monkeypatch, "dev", "resume", "--reason", "x")[0] == 2
    assert started.run("resume", "--reason", "和 dev 一起看过了", "--by", "alice")[0] == 0
    s = started.status()
    assert s["state"] == "in_progress" and s["tests"]["TS-01"]["fix_attempts"] == 0


def test_verdict_test_wrong_reopens_the_test_task(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    dispute(started, monkeypatch)
    code, out = as_agent(started, monkeypatch, "arbiter", "cr", "arbitrate", "CR-001", "--verdict", "test_wrong",
                         "--cite", "spec.md#AC-1", "--reasoning", "AC-1 说的是第一步")
    assert code == 0 and "T-02 重新打开" in out
    s = started.status()
    assert s["tasks"]["T-02"]["status"] == "pending" and s["tasks"]["T-01"]["status"] == "blocked"
    assert s["tests"]["TS-01"]["status"] == "pending"
    assert "未完成的任务" in started.run("develop", "merge")[1]
    # dev 始终不能改测试，也不能替测试角色确认
    assert as_agent(started, monkeypatch, "dev", "cr", "apply", "CR-001")[0] == 2
    assert as_agent(started, monkeypatch, "test", "cr", "apply", "CR-001")[0] == 0
    s = started.status()
    assert s["tasks"]["T-01"] == {"status": "done", "blocked_by": None}
    assert cr(started)["status"] == "applied" and s["change_requests"]["open"] == []


def test_second_dispute_of_same_test_goes_to_a_human(started, monkeypatch):
    dispute(started, monkeypatch)
    as_agent(started, monkeypatch, "arbiter", "cr", "arbitrate", "CR-001", "--verdict", "code_wrong", "--reasoning", "测试没错")
    code, out = dispute(started, monkeypatch)
    assert code == 0 and "直接转人工裁决" in out and "aipm cr brief" not in out
    assert cr(started, "CR-002")["requires_human"] is True
    args = ("cr", "arbitrate", "CR-002", "--verdict", "test_wrong", "--reasoning", "再看确实有错")
    assert "已转人工裁决" in as_agent(started, monkeypatch, "arbiter", *args)[1]
    assert started.run(*args, "--by", "alice")[0] == 0


def test_ambiguous_spec_becomes_an_upstream_request(started, monkeypatch):
    dispute(started, monkeypatch)
    base = ("cr", "arbitrate", "CR-001", "--verdict", "spec_ambiguous", "--reasoning", "AC-1 没说已完成引导的用户")
    assert "--retarget" in as_agent(started, monkeypatch, "arbiter", *base)[1]
    code, out = as_agent(started, monkeypatch, "arbiter", *base, "--retarget", "spec")
    assert code == 0 and "改为 L3" in out
    c = cr(started)
    assert (c["target"], c["level"], c["status"], c["requires_human"]) == ("spec", "L3", "open", True)
    s = started.status()
    assert (s["state"], s["blocked_reason"]) == ("blocked", "CR-001") and s["change_requests"]["l2_plus_count"] == 1
    assert started.run("cr", "resolve", "CR-001", "--reject", "--reason", "按现有理解即可", "--by", "alice")[0] == 0
    assert started.status()["state"] == "in_progress"


def test_undecided_verdict_escalates(started, monkeypatch):
    dispute(started, monkeypatch)
    code, out = as_agent(started, monkeypatch, "arbiter", "cr", "arbitrate", "CR-001", "--verdict", "undecided", "--reasoning", "看不出来")
    assert code == 0 and "已转人工" in out
    c = cr(started)
    assert (c["status"], c["requires_human"]) == ("under_review", True)
    assert started.check()["V3"]["status"] == "fail"


# ---------- 熔断、退回、取消 ----------

def trip_breaker(ws, monkeypatch) -> str:
    out = ""
    for _ in range(4):
        code, out = new_cr(ws, monkeypatch, target="contract", touches=("contracts/schema.sql",))
        assert code == 0, out
    return out


def test_circuit_breaker_trips_after_too_many_contract_requests(started, monkeypatch):
    for i in range(3):
        new_cr(started, monkeypatch, target="contract", touches=("contracts/schema.sql",))
        assert started.status()["state"] == "in_progress"
    code, out = new_cr(started, monkeypatch, target="contract", touches=("contracts/schema.sql",))
    assert "触发熔断" in out
    s = started.status()
    assert (s["state"], s["blocked_reason"]) == ("blocked", "circuit_breaker")
    assert s["change_requests"]["l2_plus_count"] == 4
    assert "变更请求只在 develop 阶段处理" in new_cr(started, monkeypatch)[1]  # 暂停后不能再提


def test_regress_after_breaker_restarts_the_plan(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    trip_breaker(started, monkeypatch)
    assert as_agent(started, monkeypatch, "architect", "regress", "--to", "architect", "--reason", "x")[0] == 2
    code, out = started.run("regress", "--to", "architect", "--reason", "契约反复改，方案重做", "--by", "alice")
    assert code == 0 and "CR-001" in out and "CR-004" in out
    s = started.status()
    assert (s["stage"], s["state"], s["blocked_reason"]) == ("architect", "in_progress", None)
    assert s["change_requests"] == {"open": [], "l2_plus_count": 0}
    assert all(t["status"] == "pending" for t in s["tasks"].values())
    assert all(cr(started, f"CR-00{i}")["status"] == "rejected" for i in range(1, 5))
    assert guard(started, monkeypatch, "architect", f"changes/{CHG}/tech-plan.md")[0] == 0
    assert "只能退回到" in started.run("regress", "--to", "architect", "--reason", "x", "--by", "alice")[1]


def test_resume_after_breaker_resets_the_counter(started, monkeypatch):
    trip_breaker(started, monkeypatch)
    assert started.run("resume", "--reason", "这几个请求其实是同一件事", "--by", "alice")[0] == 0
    s = started.status()
    assert s["state"] == "in_progress" and s["change_requests"]["l2_plus_count"] == 0
    assert len(s["change_requests"]["open"]) == 4  # 请求本身仍待裁决


def test_cancel_is_human_only_and_final(started, monkeypatch):
    assert as_agent(started, monkeypatch, "dev", "cancel", "--reason", "x")[0] == 2
    assert started.run("cancel", "--reason", "需求取消", "--by", "alice")[0] == 0
    assert started.status()["state"] == "cancelled"
    assert started.run("cancel", "--reason", "x", "--by", "alice", "--change", CHG)[0] == 2
    assert not started.wt("dev").exists() and not started.work.exists()  # 工作区随取消清理掉
    started.as_role(monkeypatch, "dev")
    code, out = started.run("guard", "write", "--path", str(started.root / "src/onboarding/a.ts"))
    assert code == 2 and "cancelled" in out
