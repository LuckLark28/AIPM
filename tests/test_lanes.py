"""四条通道、通道校验和升级。在临时目录的真实 git 仓库里跑。"""
from __future__ import annotations

import copy
import json

import pytest
import yaml

from aipm import cli

from conftest import PLAN_BODY, TRACE_REST, TRACE_SC, cached_state
from test_develop import CHG, ENV_VARS, TEST_COMMAND, DevWorkspace, commit_file, dev, git, started  # noqa: F401

LITE_BODY = """
# Intent（简版）：修正引导页跳转

## 1. 问题

注册后有时跳到首页而不是引导页。应该始终进入引导第一步。

## 2. 依据

实现偏离了已有的验收标准。

## 3. 成功标准

### SC-1 跳转正确

- 表述：注册后始终进入引导第一步
- 是否可度量：否
- 原因：以对应的测试通过为准

## 5. AI 做的假设

| # | 假设 | 如果不成立会影响什么 |
|---|---|---|
| 1 | 只有注册入口受影响 | 需要排查其他入口 |
"""
LITE_SC = [{"id": "SC-1", "statement": "注册后始终进入引导第一步", "measurable": False, "reason": "以对应的测试通过为准"}]
INVARIANT_AC = [{"id": "AC-1", "satisfies": ["SC-1"], "statement": "跳转行为符合已有定义", "invariant": True}]
MINOR_PLAN = PLAN_BODY.replace("| M-1 | SC-1 | analytics | >= 0.35 | < 0.20 |\n", "")
MINOR_REST = {k: v for k, v in TRACE_REST.items() if k != "monitors"}


def repo(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    git(tmp_path, "init", "-q", "-b", "main")
    assert cli.main(["init"]) == 0
    config = tmp_path / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace('test: ""', f"test: {json.dumps(TEST_COMMAND)}")
                      .replace("  skip: false", "  skip: true"), encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")


@pytest.fixture
def minor(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    repo(tmp_path, monkeypatch)
    assert cli.main(["new", "--title", "修正引导页跳转", "--lane", "minor", "--by", "alice"]) == 0
    return DevWorkspace(tmp_path, capsys)


def fill_minor(ws) -> None:
    ws.write_body("intent.md", LITE_BODY)
    ws.write_trace(success_criteria=LITE_SC)
    code, out = ws.run("submit")  # minor 在 plan 由人批准需求
    assert code == 0, out
    assert (ws.status()["stage"], ws.status()["state"]) == ("plan", "awaiting_approval")
    code, out = ws.run("approve", "--by", "alice")
    assert code == 0, out
    assert ws.status()["stage"] == "architect"
    ws.write_body("tech-plan.md", MINOR_PLAN)
    ws.write_trace(acceptance_criteria=INVARIANT_AC, **MINOR_REST)
    ws.review_clean()


def test_open_questions_stop_a_minor_change_at_plan_until_a_human_answers(minor):
    """需求里有要人回答的问题时，批准不了，也就进不了技术方案：没有角色答得了。手工勾选、写答案的老写法照样能用。"""
    asked = LITE_BODY + "\n## 待定问题\n\n- [ ] 已经完成引导的用户要不要再进一次？\n"
    minor.write_body("intent.md", asked)
    minor.write_trace(success_criteria=LITE_SC)
    code, out = minor.run("submit")
    assert code == 0 and "待定问题要由人回答（intent.md：已经完成引导的用户要不要再进一次？）" in out
    s = minor.status()
    assert (s["stage"], s["state"]) == ("plan", "awaiting_approval")
    code, out = minor.run("approve", "--by", "alice")
    assert code != 0 and "还有 1 个待定问题没有回答" in out

    minor.write_body("intent.md", asked.replace("- [ ] 已经完成引导的用户要不要再进一次？", "- [x] 已经完成引导的用户要不要再进一次？不要"))
    assert minor.run("approve", "--by", "alice")[0] == 0
    s = minor.status()
    assert (s["stage"], s["state"]) == ("architect", "in_progress")
    assert [(a["artifact"], a["decision"]) for a in s["approvals"]] == [("intent.md", "approved")]  # 答案随批准一起定下来


def verify(ws, *extra) -> tuple[int, dict]:
    code, out = ws.run("lane", "verify", "--json", "--change", ws.change, *extra)
    return code, json.loads(out)


# ---------- minor ----------

def test_minor_lane_uses_lite_intent_and_approves_the_requirement(minor):
    assert "简版" in (minor.dir / "intent.md").read_text(encoding="utf-8")
    minor.write_trace(success_criteria=LITE_SC)
    assert "问题" in "\n".join(minor.check()["P1"]["messages"])  # 正文还是模板
    fill_minor(minor)
    assert not (minor.dir / "spec.md").exists()  # 没有 design 阶段
    checks = minor.check()
    assert all(c["status"] == "pass" for k, c in checks.items() if k not in ("V7", "V8")), checks  # 这个夹具放弃了 V7

    minor.commit_all("方案")
    assert minor.run("submit")[0] == 0  # 技术方案靠评审和闸门把关，不等人
    s = minor.status()
    assert (s["stage"], s["state"]) == ("develop", "in_progress")
    assert [(a["artifact"], a["stage"]) for a in s["approvals"]] == [("intent.md", "plan")]  # 人只在需求上批过一次
    # 审批之后简版 intent 同样受保护
    (minor.dir / "intent.md").write_text((minor.dir / "intent.md").read_text(encoding="utf-8") + "\n改\n", encoding="utf-8")
    assert minor.check()["G1"]["status"] == "fail"


def test_a_minor_tech_plan_that_adds_a_dependency_waits_for_a_human(minor):
    """minor 的技术方案平时不等人，但引入新的外部依赖时要人看一眼：这一次只批技术方案，需求已经批过了。"""
    fill_minor(minor)
    minor.write_body("tech-plan.md", MINOR_PLAN.replace("- 新增外部依赖或服务：无", "- 新增外部依赖或服务：Redis，用于缓存引导进度"))
    minor.review_clean()
    minor.commit_all("方案")
    code, out = minor.run("submit")
    assert code == 0 and "引入了新的外部依赖或服务" in out, out
    s = minor.status()
    assert (s["stage"], s["state"]) == ("architect", "awaiting_approval")
    assert minor.run("approve", "--by", "alice")[0] == 0
    s = minor.status()
    assert s["stage"] == "develop"
    assert [(a["artifact"], a["stage"]) for a in s["approvals"]] == [("intent.md", "plan"), ("tech-plan.md", "architect")]
    assert minor.check()["G3"]["status"] == "pass"


def test_a_lane_without_a_plan_gate_approves_the_requirement_together_with_the_tech_plan(tmp_path, monkeypatch, capsys):
    """项目自己把 minor 改回在技术方案出口审批时，需求和技术方案一起批，需求不会没人看过就放过去。"""
    repo(tmp_path, monkeypatch)
    lanes = tmp_path / "lanes.yaml"
    text = lanes.read_text(encoding="utf-8")
    assert "human_gates: [plan, deploy]" in text
    lanes.write_text(text.replace("human_gates: [plan, deploy]", "human_gates: [architect, deploy]", 1), encoding="utf-8")
    git(tmp_path, "commit", "-q", "-am", "minor 在技术方案出口审批")
    assert cli.main(["new", "--title", "修正引导页跳转", "--lane", "minor", "--by", "alice"]) == 0
    ws = DevWorkspace(tmp_path, capsys)

    ws.write_body("intent.md", LITE_BODY)
    ws.write_trace(success_criteria=LITE_SC)
    assert ws.run("submit")[0] == 0
    assert (ws.status()["stage"], ws.status()["state"]) == ("architect", "in_progress")  # plan 不等人
    ws.write_body("tech-plan.md", MINOR_PLAN)
    ws.write_trace(acceptance_criteria=INVARIANT_AC, **MINOR_REST)
    ws.review_clean()
    ws.commit_all("方案")
    assert ws.run("submit")[0] == 0
    assert (ws.status()["stage"], ws.status()["state"]) == ("architect", "awaiting_approval")
    assert ws.run("approve", "--by", "alice")[0] == 0
    s = ws.status()
    assert s["stage"] == "develop"
    assert [a["artifact"] for a in s["approvals"]] == ["intent.md", "tech-plan.md"]  # 一次审两份
    assert ws.check()["G3"]["status"] == "pass"


def test_minor_can_reference_an_existing_acceptance_criterion(minor):
    fill_minor(minor)
    minor.write_trace(acceptance_criteria=[{"id": "AC-1", "satisfies": ["SC-1"], "statement": "s", "ref": "CHG-0007:AC-2"}])
    assert "引用的 CHG-0007:AC-2 不存在" in "\n".join(minor.check()["A1"]["messages"])
    # 被引用的是另一个变更：它的追溯链在它自己的工作区里，不在这个变更的分支上
    assert minor.run("new", "--title", "另一个", "--by", "alice")[0] == 0
    other = DevWorkspace(minor.root, minor.capsys, "CHG-0002")
    other.write_trace(acceptance_criteria=[{"id": "AC-2"}])
    minor.write_trace(acceptance_criteria=[{"id": "AC-1", "satisfies": ["SC-1"], "statement": "s", "ref": "CHG-0002:AC-2"}])
    assert minor.check()["A1"]["status"] == "pass"
    assert minor.check()["G2"]["status"] == "pass"  # 引用已有的不算新增


def test_new_acceptance_criterion_escalates_minor_to_feature(minor):
    fill_minor(minor)
    minor.write_trace(acceptance_criteria=[{"id": "AC-1", "satisfies": ["SC-1"], "statement": "新增：支持跳过引导"}])
    msg = "\n".join(minor.check()["G2"]["messages"])
    assert "需要升级到 feature 通道" in msg and "新增了验收标准 AC-1" in msg and "aipm lane verify --apply" in msg
    assert minor.run("submit")[0] == 1

    code, v = verify(minor)
    assert code == 1 and v["required"] == "feature" and v["applied"] == []
    code, v = verify(minor, "--apply")
    s = minor.status()
    assert (s["lane"], s["stage"], s["state"]) == ("feature", "plan", "in_progress")
    assert [h["lane"] for h in s["lane_history"]] == ["minor", "feature"] and s["lane_history"][-1]["by"] == "ci"
    assert any("按完整模板重写" in n for n in v["applied"])
    # 简版 intent 过不了 feature 通道的 plan 闸门
    assert "解决谁的问题" in "\n".join(minor.check()["P1"]["messages"])
    assert minor.check()["G2"]["status"] == "pass"


def jobs(ws) -> list[tuple]:
    return [(j["role"], j["reason"]) for j in json.loads(ws.run("dispatch", "--dry-run", "--json")[1])["rounds"][0]["jobs"]]


def test_engine_upgrades_the_lane_itself_instead_of_leaving_it_to_a_role(minor):
    fill_minor(minor)
    minor.write_trace(acceptance_criteria=[{"id": "AC-1", "satisfies": ["SC-1"], "statement": "新增一个跳过按钮"}], **MINOR_REST)
    minor.commit_all("方案里多了新的产品行为")
    [(role, reason)] = jobs(minor)  # 不启动 architect 或 reviewer 去发现这件事
    assert role is None and reason.startswith("通道要从 minor 升到 feature：新增了验收标准")

    code, out = minor.run("dispatch")
    assert code == 0 and "通道 minor → feature" in out and "退回 plan 阶段" in out
    s = minor.status()
    assert (s["lane"], s["stage"], s["state"]) == ("feature", "plan", "in_progress")
    assert (s["lane_history"][-1]["by"], "新增了验收标准" in s["lane_history"][-1]["reason"]) == ("engine", True)
    assert not any(role is None for role, _ in jobs(minor))  # 升完就不再升


def test_lite_intent_that_cannot_confirm_its_lane_is_upgraded_before_any_design_work(minor):
    checklist = "\n## 4. 确认不触及\n\n- [x] 不修改 `contracts/`\n- [ ] 不新增验收标准 —— 不成立：要改一条已有的验收标准\n- [x] 不涉及认证、支付相关路径\n"
    assert jobs(minor) == []  # 刚建好的变更，intent 还是模板：三项都没勾不代表不满足

    minor.write_body("intent.md", LITE_BODY + checklist)
    minor.write_trace(success_criteria=LITE_SC)
    code, out = minor.run("submit")
    assert code == 1 and "需要升级到 feature 通道" in out and "确认不触及" in out  # 带着这个声明出不了 plan
    [(role, reason)] = jobs(minor)
    assert role is None and "简版需求的“确认不触及”里有没有确认的项：不新增验收标准" in reason
    assert minor.run("dispatch")[0] == 0
    s = minor.status()
    assert (s["lane"], s["stage"]) == ("feature", "plan")  # 还没花一个技术方案的会话


def test_confirmed_lite_intent_stays_minor(minor):
    checklist = "\n## 4. 确认不触及\n\n- [x] 不修改 `contracts/`\n- [x] 不新增验收标准\n- [x] 不涉及认证、支付相关路径\n"
    minor.write_body("intent.md", LITE_BODY + checklist)
    minor.write_trace(success_criteria=LITE_SC)
    assert minor.run("submit")[0] == 0 and minor.status()["lane"] == "minor"
    assert (minor.status()["stage"], minor.status()["state"]) == ("plan", "awaiting_approval")


def test_contract_change_escalates_minor_to_feature(minor):
    fill_minor(minor)
    (minor.work / "contracts").mkdir(exist_ok=True)
    (minor.work / "contracts" / "ui-manifest.yaml").write_text("pages: []\n", encoding="utf-8")
    code, v = verify(minor)
    assert code == 1 and v["required"] == "feature"
    assert v["escalations"][0]["id"] == "contracts-changed" and "contracts/ui-manifest.yaml" in v["escalations"][0]["reason"]


# ---------- feature → critical ----------

def test_sensitive_path_escalates_feature_to_critical_and_reopens_architect(started, monkeypatch):
    # feature 通道，方案自动放行，已在 develop
    assert started.status()["approvals"][-1]["artifact"] == "spec.md"
    commit_file(started.wt("dev"), "src/onboarding/impl.txt", "T-01 实现")
    commit_file(started.work, "src/auth/session.ts", "T-01 顺手改了登录")
    code, v = verify(started)
    assert code == 1 and v["required"] == "critical" and "src/auth/session.ts" in v["escalations"][0]["reason"]

    code, v = verify(started, "--apply")
    s = started.status()
    # critical 要求人审批技术方案，而它当初是自动放行的，所以退回 architect
    assert (s["lane"], s["stage"], s["state"]) == ("critical", "architect", "in_progress")
    assert all(t["status"] == "pending" for t in s["tasks"].values())
    assert "通道为 critical" in "\n".join(started.check()["A5"]["messages"])  # 现在必须有回滚方案

    # 再次校验不会重复升级
    code, v = verify(started, "--apply")
    assert v["escalations"] == [] and started.status()["lane"] == "critical"


def test_escalation_keeps_stage_when_plan_was_already_human_approved(dev):
    (dev.work / "contracts").mkdir(exist_ok=True)
    (dev.work / "contracts" / "schema.sql").write_text("CREATE TABLE t (id TEXT PRIMARY KEY);\n", encoding="utf-8")
    dev.commit_all("上游文档")
    dev.review_clean()
    assert dev.run("submit")[0] == 0 and dev.run("approve", "--by", "alice")[0] == 0  # 条件审批：人批过方案
    assert dev.status()["stage"] == "develop"
    commit_file(dev.work, "src/payments/charge.ts", "T-01 改了支付")
    verify(dev, "--apply")
    s = dev.status()
    assert (s["lane"], s["stage"]) == ("critical", "develop")  # 方案已被人批准过，不用退回


def test_schema_deletion_and_security_answers_escalate_to_critical(dev):
    commit_file(dev.work, "note.txt", "无关")
    code, v = verify(dev)
    assert v["required"] == "feature"

    spec = dev.dir / "spec.md"
    spec.write_text(spec.read_text(encoding="utf-8") + "\n## 5. 安全与合规\n\n| 问题 | 回答 | 说明 |\n|---|---|---|\n"
                    "| 是否涉及支付或资金 | 是 | 新增扣款 |\n| 是否涉及认证或权限 | 否 |  |\n", encoding="utf-8")
    code, v = verify(dev)
    assert v["required"] == "critical" and "是否涉及支付或资金" in v["escalations"][0]["reason"]


def test_lane_only_goes_up_automatically(started):
    assert started.run("lane", "set", "critical", "--reason", "保险起见", "--by", "alice")[0] == 0
    code, v = verify(started, "--apply")
    assert v["escalations"] == [] and started.status()["lane"] == "critical"  # 规则只要求 feature，不会降回去


def test_lane_set_is_human_only_and_records_history(started, monkeypatch):
    started.as_role(monkeypatch, "dev")
    assert started.run("lane", "set", "minor", "--reason", "x")[0] == 2
    started.as_role(monkeypatch, None)
    assert "已经在 feature 通道" in started.run("lane", "set", "feature", "--reason", "x", "--by", "alice")[1]
    code, out = started.run("lane", "set", "critical", "--reason", "涉及合规", "--by", "alice")
    assert code == 0 and "feature → critical" in out and "退回 architect" in out
    s = started.status()
    assert s["lane_history"][-1] == {**s["lane_history"][-1], "lane": "critical", "by": "alice", "reason": "涉及合规"}


def test_lane_verify_needs_git(ws):
    code, out = ws.run("lane", "verify")
    assert code == 1 and "无法校验通道" in out
    ws.to_plan_filled()
    assert ws.check()["G2"]["status"] == "skip"


# ---------- hotfix ----------

HOTFIX = ["new", "--title", "订单列表重复返回一条", "--lane", "hotfix", "--origin", "incident", "--ref", "SIG-9",
          "--rollback", "attempted", "--scope", "src/orders/**", "--test-path", "tests/unit/orders/page.test.ts", "--by", "alice"]


@pytest.fixture
def hotfix(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    monkeypatch.chdir(tmp_path)

    def build():
        repo(tmp_path, monkeypatch)
        config = tmp_path / "aipm.yaml"
        config.write_text(config.read_text(encoding="utf-8").replace(TEST_COMMAND, "test -f tests/unit/orders/page.test.ts"), encoding="utf-8")
        git(tmp_path, "commit", "-q", "-am", "测试命令")
        assert cli.main(HOTFIX) == 0

    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    cached_state("hotfix", tmp_path, build)
    return DevWorkspace(tmp_path, capsys)


def test_hotfix_entry_requirements(tmp_path, monkeypatch, capsys):
    repo(tmp_path, monkeypatch)
    ws = DevWorkspace(tmp_path, capsys)
    code, out = ws.run("new", "--title", "x", "--lane", "hotfix", "--by", "alice")
    assert code == 2 and "只接受来源为 incident" in out
    code, out = ws.run("new", "--title", "x", "--lane", "hotfix", "--origin", "incident", "--by", "alice")
    assert code == 2 and all(flag in out for flag in ("--rollback", "--scope", "--test-path"))
    assert not (tmp_path / ".aipm" / "worktrees" / "CHG-0001").exists() and not (tmp_path / ".aipm" / "state" / "changes" / "CHG-0001").exists()


def test_hotfix_goes_straight_to_develop_with_a_generated_plan(hotfix, monkeypatch):
    s = hotfix.status()
    assert (s["lane"], s["stage"], s["state"]) == ("hotfix", "develop", "in_progress")
    assert set(s["tasks"]) == {"T-01", "T-02"} and "已尝试回滚" in s["lane_history"][0]["reason"]
    trace = hotfix.trace()
    assert trace["tasks"][0]["scope"] == ["src/orders/**"] and trace["tests"][0]["path"] == "tests/unit/orders/page.test.ts"
    assert not (hotfix.dir / "spec.md").exists() and not (hotfix.dir / "tech-plan.md").exists()

    code, out = hotfix.run("develop", "start")
    assert code == 2 and "请先提交" in out
    hotfix.commit_all("hotfix 文档")
    code, out = hotfix.run("develop", "start")
    assert code == 0, out
    assert hotfix.status()["baseline_commit"] == git(hotfix.work, "rev-parse", "HEAD")

    # 还没有回归测试时出不了 develop
    commit_file(hotfix.wt("dev"), "src/orders/page.ts", "T-01 修复分页")
    hotfix.as_role(monkeypatch, "dev")
    assert hotfix.run("task", "done", "T-01")[0] == 0
    hotfix.as_role(monkeypatch, None)
    assert "还没有回归测试" in "\n".join(hotfix.check()["G2"]["messages"])

    commit_file(hotfix.wt("test"), "tests/unit/orders/page.test.ts", "T-02 回归测试")
    hotfix.as_role(monkeypatch, "test")
    assert hotfix.run("task", "done", "T-02")[0] == 0
    hotfix.as_role(monkeypatch, None)
    assert hotfix.run("develop", "merge")[0] == 0
    # hotfix 也要经过独立的代码审查（审查报告 C1，第 22 节）：条目是任务覆盖的 AC-1（hotfix 没有单独写验收标准）
    assert hotfix.check()["V10"]["status"] == "fail"
    hotfix.review_pass("code")
    checks = hotfix.check()
    assert all(c["status"] == "pass" for k, c in checks.items() if k not in ("V7", "V8")), checks  # 这个夹具放弃了 V7
    assert hotfix.run("submit")[0] == 0 and hotfix.status()["stage"] == "deploy"


def test_hotfix_cannot_touch_contracts_and_grows_into_minor_when_large(hotfix):
    hotfix.commit_all("hotfix 文档")
    commit_file(hotfix.work, "contracts/schema.sql", "T-01 改表", "CREATE TABLE t (id TEXT);\n")
    code, v = verify(hotfix)
    assert v["required"] == "feature"  # 改契约直接要求 feature，越过 minor
    git(hotfix.work, "reset", "-q", "--hard", "HEAD~1")

    for i in range(11):
        (hotfix.work / "src" / "orders").mkdir(parents=True, exist_ok=True)
        (hotfix.work / "src" / "orders" / f"f{i}.ts").write_text("x\n", encoding="utf-8")
    code, v = verify(hotfix)
    assert v["required"] == "minor" and "改动了 11 个文件，超过上限 10" in v["escalations"][0]["reason"]
    code, v = verify(hotfix, "--apply")
    s = hotfix.status()
    assert (s["lane"], s["stage"]) == ("minor", "plan")
