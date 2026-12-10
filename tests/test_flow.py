"""端到端流转和各项闸门的行为。"""
from __future__ import annotations

import copy

from aipm import md
from aipm.repo import sha256

from conftest import PLAN_BODY, SPEC_BODY, TRACE_REST


def failed(checks: dict, check_id: str) -> str:
    """断言该检查失败，返回它的全部失败原因。"""
    assert checks[check_id]["status"] == "fail", checks[check_id]
    return "\n".join(checks[check_id]["messages"])


# ---------- 完整流转 ----------

def test_full_flow_plan_to_develop(ws):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    assert (ws.status()["stage"], ws.status()["state"]) == ("plan", "awaiting_approval")

    assert ws.run("approve", "--by", "alice")[0] == 0
    s = ws.status()
    assert (s["stage"], s["state"]) == ("design", "in_progress")
    assert s["approvals"][0]["artifact"] == "intent.md"
    assert s["approvals"][0]["sha256"] == sha256(ws.dir / "intent.md")
    # spec.md 记下了它所依据的 intent 版本
    front, _ = md.split_front_matter((ws.dir / "spec.md").read_text(encoding="utf-8"))
    assert front["intent_sha256"] == sha256(ws.dir / "intent.md")
    assert front["change_id"] == "CHG-0001"

    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=[{"id": "AC-1", "satisfies": ["SC-1"], "statement": "注册后进入引导"}])
    assert ws.run("submit")[0] == 1  # spec 没有经过独立审查（D4），出不了 design（审查报告 C2）
    ws.review_pass("spec")
    assert ws.run("submit")[0] == 0
    assert ws.run("approve", "--by", "alice")[0] == 0
    assert ws.status()["stage"] == "architect"

    ws.write_body("tech-plan.md", PLAN_BODY)
    ws.write_trace(**TRACE_REST)
    ws.review_clean()
    code, out = ws.run("submit")
    assert code == 0, out
    s = ws.status()
    # 这个目录不是 git 仓库，判断不了契约是否改动，按规则要人审批技术方案
    assert (s["stage"], s["state"]) == ("architect", "awaiting_approval")
    assert "无法判断改动了哪些文件" in s["approval_reasons"][0] and "需要审批的原因" in out
    assert ws.run("approve", "--by", "alice")[0] == 0
    s = ws.status()
    assert (s["stage"], s["state"]) == ("develop", "in_progress")
    assert s["approval_reasons"] == []
    assert set(s["tasks"]) == {"T-01", "T-02"} and set(s["tests"]) == {"TS-01"}
    assert s["tasks"]["T-01"]["status"] == "pending"
    assert [a["artifact"] for a in s["approvals"]] == ["intent.md", "spec.md", "tech-plan.md"]


def test_dependency_declaration_is_required(ws):
    ws.to_architect_filled()
    assert ws.check()["A6"]["status"] == "pass"
    ws.write_body("tech-plan.md", PLAN_BODY.replace("- 新增外部依赖或服务：无", "- 新增外部依赖或服务："))
    assert "新增外部依赖或服务" in failed(ws.check(), "A6")
    assert ws.run("submit")[0] == 1


def test_develop_gate_fails_without_git_and_finished_tasks(ws):
    ws.to_develop()
    checks = ws.check()
    assert "T-01" in failed(checks, "V1")
    assert "baseline_commit" in failed(checks, "V4")
    assert "commands.test" in failed(checks, "V2")
    assert ws.run("submit")[0] == 1
    assert ws.status()["stage"] == "develop"


def test_maintain_stage_is_not_implemented_yet(ws):
    code, out = ws.run("check", "--stage", "maintain")
    assert code == 2 and "尚未实现" in out


# ---------- plan ----------

def test_untouched_template_fails_structure_then_plan_gate(ws):
    checks = ws.check()
    assert "success_criteria" in failed(checks, "G0")
    assert checks["P1"]["status"] == "skip"
    # 只补 trace、不填 intent 正文：模板占位内容不算回答
    ws.write_trace(success_criteria=[{"id": "SC-1", "statement": "x", "measurable": False, "reason": "y"},
                                     {"id": "SC-2", "statement": "x", "measurable": False, "reason": "y"}])
    checks = ws.check()
    msg = failed(checks, "P1")
    assert all(k in msg for k in ("解决谁的问题", "核心价值", "最小场景"))
    assert "没有名称" in failed(checks, "P2")
    assert ws.run("submit")[0] == 1
    assert ws.status()["state"] == "in_progress"


def test_intent_and_trace_ids_must_match(ws):
    ws.to_plan_filled()
    ws.write_trace(success_criteria=[{"id": "SC-9", "statement": "x", "measurable": False, "reason": "y"}])
    msg = failed(ws.check(), "P2")
    assert "SC-1" in msg and "SC-9" in msg


def test_missing_assumptions_section(ws):
    ws.to_plan_filled()
    path = ws.dir / "intent.md"
    path.write_text(path.read_text(encoding="utf-8").split("## 6. AI 做的假设")[0], encoding="utf-8")
    msg = failed(ws.check(), "P3")
    assert "AI 做的假设" in msg and "待定问题" in msg


# ---------- 审批 ----------

def test_approved_document_cannot_change(ws):
    ws.to_design()
    path = ws.dir / "intent.md"
    path.write_text(path.read_text(encoding="utf-8") + "\n偷偷加一句\n", encoding="utf-8")
    assert "批准后又被修改" in failed(ws.check(), "G1")
    assert ws.run("submit")[0] == 1


def test_agent_session_cannot_approve(ws, monkeypatch):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    monkeypatch.setenv("AIPM_ROLE", "planner")
    code, out = ws.run("approve", "--by", "alice")
    assert code == 2 and "只能由人" in out
    assert ws.status()["state"] == "awaiting_approval"


def test_reject_returns_to_in_progress_and_is_recorded(ws):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    assert ws.run("reject", "--by", "bob", "--reason", "成功标准太虚")[0] == 0
    s = ws.status()
    assert (s["stage"], s["state"]) == ("plan", "in_progress")
    assert s["approvals"][-1]["decision"] == "rejected" and s["approvals"][-1]["comment"] == "成功标准太虚"
    # 被驳回的版本不构成“已批准”，改完可以再提交
    path = ws.dir / "intent.md"
    path.write_text(path.read_text(encoding="utf-8") + "\n补充说明\n", encoding="utf-8")
    assert ws.run("submit")[0] == 0
    assert ws.run("approve", "--by", "bob")[0] == 0


def test_approve_requires_pending_approval_and_rechecks(ws):
    ws.to_plan_filled()
    assert ws.run("approve", "--by", "alice")[0] == 2  # 还没提交
    assert ws.run("submit")[0] == 0
    ws.write_trace(success_criteria=[])  # 提交之后把文档改坏
    assert ws.run("approve", "--by", "alice")[0] == 1
    assert ws.status()["state"] == "awaiting_approval"


# ---------- design ----------

def test_design_gate_failures(ws):
    ws.to_design()
    checks = ws.check()  # spec.md 还是模板
    assert "SC-1" in failed(checks, "D1")
    assert "没有名称" in failed(checks, "D2")

    ws.write_body("spec.md", SPEC_BODY.replace("- 操作：点击“完成注册”", "- 操作："))
    ws.write_trace(acceptance_criteria=[{"id": "AC-1", "satisfies": ["SC-1"], "statement": "s"}])
    assert "AC-1 缺少：操作" in failed(ws.check(), "D2")

    ws.write_trace(acceptance_criteria=[{"id": "AC-1", "satisfies": ["SC-7"], "statement": "s"}])
    msg = failed(ws.check(), "D1")
    assert "不存在的成功标准：SC-7" in msg and "没有被任何验收标准覆盖" in msg


def test_open_question_blocks_design_exit(ws):
    ws.to_design_filled()
    assert ws.check()["D3"]["status"] == "pass"  # 空的 `- [ ]` 不算问题
    ws.write_body("spec.md", SPEC_BODY.replace("- [ ]", "- [ ] 引导是否需要支持多语言？"))
    assert "多语言" in failed(ws.check(), "D3")

    # 待定问题归人回答：提交不退回给 designer，转给人；答完之前批准不了。spec 的独立审查在提交之前（D4）
    ws.review_pass("spec")
    code, out = ws.run("submit")
    assert code == 0 and "待定问题要由人回答（spec.md：引导是否需要支持多语言？）" in out
    s = ws.status()
    assert s["state"] == "awaiting_approval" and "多语言" in s["approval_reasons"][0]
    code, out = ws.run("approve", "--by", "alice")
    assert code != 0 and "还有 1 个待定问题没有回答" in out and ws.status()["state"] == "awaiting_approval"
    ws.write_body("spec.md", SPEC_BODY.replace("- [ ]", "- [x] 引导是否需要支持多语言？不需要，只做中文"))
    # 人在等审批时只回答了待定问题：审查不作废（角色在等审批时写不了文档）
    assert ws.run("approve", "--by", "alice")[0] == 0 and ws.status()["stage"] == "architect"


def test_other_gate_failures_still_go_back_to_the_role_even_with_open_questions(ws):
    ws.to_design_filled()
    ws.write_body("spec.md", SPEC_BODY.replace("- [ ]", "- [ ] 引导是否需要支持多语言？").replace("- 操作：点击“完成注册”", "- 操作："))
    assert ws.run("submit")[0] == 1 and ws.status()["state"] == "in_progress"


# ---------- architect ----------

def test_trace_completeness_rules(ws):
    ws.to_architect_filled()
    assert ws.check()["A1"]["status"] == "pass"

    rest = copy.deepcopy(TRACE_REST)
    rest["tests"], rest["monitors"] = [], []
    rest["tasks"][0]["role"] = "test"
    ws.write_trace(**rest)
    msg = failed(ws.check(), "A1")
    assert "没有 dev 任务覆盖的验收标准：AC-1" in msg
    assert "没有测试验证的验收标准：AC-1" in msg
    assert "可度量但没有监控项的成功标准：SC-1" in msg
    assert "tech-plan.md 里有、trace.yaml 里没有的测试：TS-01" in msg
    assert "tech-plan.md 里有、trace.yaml 里没有的监控项：M-1" in msg


def test_dangling_references_and_cycles(ws):
    ws.to_architect_filled()
    rest = copy.deepcopy(TRACE_REST)
    rest["tasks"][0]["depends_on"] = ["T-02"]
    rest["tasks"][1]["depends_on"] = ["T-01"]
    rest["tests"][0]["task"] = "T-09"
    rest["tasks"][1]["covers"] = ["AC-5"]
    ws.write_trace(**rest)
    msg = failed(ws.check(), "A1")
    assert "任务依赖成环" in msg
    assert "TS-01 所属的任务 T-09 不存在" in msg
    assert "T-02 覆盖了不存在的验收标准：AC-5" in msg


def test_parallel_scope_overlap(ws):
    ws.to_architect_filled()
    rest = copy.deepcopy(TRACE_REST)
    rest["tasks"][1].update(role="dev", scope=["src/onboarding/steps/**"])  # 同一个角色的两个任务：只看重叠，不牵涉可写范围
    ws.write_trace(**rest)
    assert "T-01 和 T-02" in failed(ws.check(), "A3")
    # 有先后依赖就不会并行，允许重叠
    rest["tasks"][1]["depends_on"] = ["T-01"]
    ws.write_trace(**rest)
    assert ws.check()["A3"]["status"] == "pass"


def test_review_must_be_done_and_clean(ws, monkeypatch):
    ws.to_architect_filled(reviewed=False)
    assert "审查尚未完成" in failed(ws.check(), "A4")
    # 方案里写一节“审查结论：已完成”没有用：结论是引擎状态
    ws.write_body("tech-plan.md", PLAN_BODY + "\n## 8. 审查结论\n\n- 审查状态：已完成\n")
    assert "审查尚未完成" in failed(ws.check(), "A4")
    monkeypatch.setenv("AIPM_ROLE", "architect")
    assert ws.run("review", "request")[0] == 0
    monkeypatch.setenv("AIPM_ROLE", "reviewer")
    assert ws.run("review", "comment", "--level", "阻断", "缺少埋点说明")[0] == 0
    assert ws.run("review", "verdict", "AC-1", "pass", "--evidence", "tech-plan.md T-01 TS-01")[0] == 0
    assert ws.run("review", "done")[0] == 0
    assert "未解决的阻断意见 R-1" in failed(ws.check(), "A4")
    monkeypatch.setenv("AIPM_ROLE", "architect")
    assert ws.run("review", "respond", "R-1", "补上了")[0] == 0
    assert "未解决的阻断意见 R-1" in failed(ws.check(), "A4")  # architect 回应了不算解决
    assert ws.run("review", "request")[0] == 0
    monkeypatch.setenv("AIPM_ROLE", "reviewer")
    assert ws.run("review", "resolve", "R-1", "--reason", "已补")[0] == 0
    assert ws.run("review", "verdict", "AC-1", "pass", "--evidence", "tech-plan.md T-01 TS-01")[0] == 0
    assert ws.run("review", "done")[0] == 0
    assert ws.check()["A4"]["status"] == "pass"


def test_breaking_change_needs_migration_plan(ws):
    ws.to_architect_filled()
    breaking = PLAN_BODY.replace("| 新增引导页 | 是 |", "| 删除旧字段 | 否 |")
    ws.write_body("tech-plan.md", breaking)
    assert "迁移步骤、回滚步骤" in failed(ws.check(), "A5")
    ws.write_body("tech-plan.md", breaking.replace("- 迁移步骤：", "- 迁移步骤：先双写再切换")
                  .replace("- 回滚步骤：", "- 回滚步骤：切回旧字段"))
    assert ws.check()["A5"]["status"] == "pass"


def test_contract_files_are_validated(ws):
    ws.to_architect_filled()
    contracts = ws.root / "contracts"
    (contracts / "api.openapi.yaml").write_text("openapi: 3.1.0\ninfo: {title: t, version: '1'}\n", encoding="utf-8")
    (contracts / "ui-manifest.yaml").write_text(
        "pages:\n  - id: a\n    states: [{id: ready, testid: dup}]\n    elements: [{testid: dup, kind: button}]\n",
        encoding="utf-8")
    msg = failed(ws.check(), "A2")
    assert "缺少 openapi 或 paths" in msg and "testid 重复：dup" in msg


# ---------- 通道 ----------

def test_critical_lane_requires_human_approval_of_tech_plan(tmp_path, monkeypatch, capsys):
    from conftest import Workspace
    from aipm import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIPM_ROLE", raising=False)
    assert cli.main(["init"]) == 0
    assert cli.main(["new", "--title", "支付改造", "--lane", "critical", "--by", "alice"]) == 0
    ws = Workspace(tmp_path, capsys)
    ws.to_architect_filled()
    assert "通道为 critical" in failed(ws.check(), "A5")
    ws.write_body("tech-plan.md", PLAN_BODY.replace("- 迁移步骤：", "- 迁移步骤：无数据变更")
                  .replace("- 回滚步骤：", "- 回滚步骤：回退版本"))
    ws.review_clean()
    assert ws.run("submit")[0] == 0
    assert (ws.status()["stage"], ws.status()["state"]) == ("architect", "awaiting_approval")
    assert ws.run("approve", "--by", "alice")[0] == 0
    s = ws.status()
    assert s["stage"] == "develop" and s["approvals"][-1]["artifact"] == "tech-plan.md"


def test_change_ids_increment_and_status_lists_all(ws):
    assert ws.run("new", "--title", "第二个", "--by", "alice")[0] == 0
    code, out = ws.run("status", "--all")
    assert code == 0 and "CHG-0001" in out and "CHG-0002" in out
    # 有多个进行中的变更时必须指定
    code, out = ws.run("check")
    assert code == 2 and "--change" in out
    assert ws.run("check", "--change", "CHG-0002")[0] == 1
