"""技术方案的审查结论由引擎记录：谁能做什么由命令执行者的角色决定，方案改过要重审，人看得到意见。"""
from __future__ import annotations

from pathlib import Path

from aipm.permissions import decide
from aipm.repo import Project
from conftest import PLAN_BODY

CHG = "CHG-0001"


def as_(ws, monkeypatch, role, *argv):
    if role:
        monkeypatch.setenv("AIPM_ROLE", role)
    else:
        monkeypatch.delenv("AIPM_ROLE", raising=False)
    return ws.run("review", *argv)


def test_each_role_can_only_do_its_part(ws, monkeypatch):
    ws.to_architect_filled(reviewed=False)
    assert "不在审查中" in as_(ws, monkeypatch, "reviewer", "done")[1]
    assert "不在审查中" in as_(ws, monkeypatch, "reviewer", "comment", "--level", "阻断", "x")[1]
    assert "由 architect" in as_(ws, monkeypatch, "reviewer", "request")[1]
    assert as_(ws, monkeypatch, "architect", "request")[0] == 0
    # architect 不能自己结束审查、不能宣布意见已解决
    assert "由 reviewer" in as_(ws, monkeypatch, "architect", "done")[1]
    assert as_(ws, monkeypatch, "reviewer", "comment", "--level", "阻断", "测试覆盖不到 AC-1")[0] == 0
    assert "由 reviewer" in as_(ws, monkeypatch, "architect", "resolve", "R-1", "--reason", "我改好了")[1]
    assert "由 architect" in as_(ws, monkeypatch, "reviewer", "respond", "R-1", "x")[1]
    # 别的角色都不行
    for role in ("dev", "test", "planner", "designer", "releaser"):
        assert "当前会话的角色是" in as_(ws, monkeypatch, role, "done")[1]
    # 逐条给结论之前结束不了这一轮（第 22 节）
    assert "还有条目没有结论：AC-1" in as_(ws, monkeypatch, "reviewer", "done")[1]
    assert as_(ws, monkeypatch, "reviewer", "verdict", "AC-1", "pass", "--evidence", "tech-plan.md")[0] == 0
    assert as_(ws, monkeypatch, "reviewer", "done")[0] == 0
    assert ws.run("review", "show")[1].count("R-1 [阻断][未解决]") == 1


def test_review_file_is_engine_state_nobody_writes(ws):
    path = ws.state_dir / "review.yaml"
    for role in ("architect", "reviewer"):
        d = decide(Project(ws.root), ws.root, role, CHG, None, path)
        assert not d.allowed and "只由引擎写" in d.reason


def test_changing_the_plan_after_review_needs_a_new_review(ws, monkeypatch):
    ws.to_architect_filled()
    assert ws.check()["A4"]["status"] == "pass"
    ws.write_body("tech-plan.md", PLAN_BODY + "\n审查之后加的一段\n")
    messages = ws.check()["A4"]["messages"]
    assert any("要重新审查" in m for m in messages)
    assert "审查之后方案又被修改过" in ws.run("review", "show")[1]
    ws.review_clean()
    assert ws.check()["A4"]["status"] == "pass"
    # 契约也算方案的一部分
    (ws.root / "contracts" / "schema.sql").write_text("CREATE TABLE t (id TEXT);\n", encoding="utf-8")
    assert any("要重新审查" in m for m in ws.check()["A4"]["messages"])


def test_a_human_settles_a_review_only_with_a_signature(ws, monkeypatch):
    ws.to_architect_filled(reviewed=False)
    assert as_(ws, monkeypatch, "architect", "request")[0] == 0
    assert as_(ws, monkeypatch, "reviewer", "comment", "--level", "阻断", "需要人决定")[0] == 0
    assert as_(ws, monkeypatch, "reviewer", "verdict", "AC-1", "pass", "--evidence", "tech-plan.md")[0] == 0
    assert as_(ws, monkeypatch, "reviewer", "done")[0] == 0
    monkeypatch.delenv("AIPM_ROLE")
    key = Path(__import__("os").environ["AIPM_SIGNING_KEY"])
    monkeypatch.setenv("AIPM_SIGNING_KEY", "")
    code, out = ws.run("review", "resolve", "R-1", "--reason", "人裁决：按现方案做")
    assert code == 2 and "--key" in out
    # 审查谈不拢交给人：人签名后可以直接裁决一条意见
    monkeypatch.setenv("AIPM_SIGNING_KEY", str(key))
    code, out = ws.run("review", "resolve", "R-1", "--reason", "人裁决：按现方案做", "--by", "alice")
    assert code == 0, out
    assert "alice 确认解决：人裁决" in ws.run("review", "show")[1]
    assert ws.check()["A4"]["status"] == "pass"


def test_humans_see_review_comments_when_approving(ws, monkeypatch):
    monkeypatch.chdir(ws.root)
    ws.to_architect_filled(reviewed=False)
    assert as_(ws, monkeypatch, "architect", "request")[0] == 0
    assert as_(ws, monkeypatch, "reviewer", "comment", "--level", "建议", "可以补充埋点说明")[0] == 0
    assert as_(ws, monkeypatch, "reviewer", "verdict", "AC-1", "pass", "--evidence", "tech-plan.md")[0] == 0
    assert as_(ws, monkeypatch, "reviewer", "done")[0] == 0
    monkeypatch.delenv("AIPM_ROLE")
    code, out = ws.run("submit")  # 不在 git 仓库里：方案按规则要人审批
    assert code == 0 and "R-1 [建议][未解决] reviewer：可以补充埋点说明" in out
    assert "技术方案审查：已完成，1 轮" in ws.run("status")[1]


def test_old_review_section_in_the_plan_is_ignored_by_the_scheduler(ws):
    from aipm import agents
    ws.to_architect_filled(reviewed=False)
    ws.write_body("tech-plan.md", PLAN_BODY + "\n## 8. 审查结论\n\n- 审查状态：已完成\n")
    assert agents._review_state(Project(ws.root).change(CHG)) == ("未开始", [])
    assert Path(ws.state_dir / "review.yaml").exists() is False
