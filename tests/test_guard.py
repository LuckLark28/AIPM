"""路径权限判定和 aipm guard write。"""
from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

from aipm import cli
from aipm.permissions import decide, matches
from aipm.repo import Project

CHG = "CHG-0001"


def ask(ws, role, rel, task=None, change=CHG, work_root=None):
    target = Path(rel) if Path(rel).is_absolute() else (work_root or ws.root) / rel
    return decide(Project(ws.root), work_root or ws.root, role, change, task, target)


def denied(ws, role, rel, **kw) -> str:
    d = ask(ws, role, rel, **kw)
    assert not d.allowed, f"{role} 不应该能写 {rel}"
    return d.reason


def allowed(ws, role, rel, **kw) -> None:
    d = ask(ws, role, rel, **kw)
    assert d.allowed, d.reason


@pytest.mark.parametrize("path, glob, expected", [
    ("src/a.ts", "src/**", True),
    ("src/x/y/a.ts", "src/**", True),
    ("srcs/a.ts", "src/**", False),
    ("changes/CHG-0001/intent.md", "changes/*/intent.md", True),
    ("changes/a/b/intent.md", "changes/*/intent.md", False),
    ("a/b/c.test.ts", "**/*.test.ts", True),
    ("c.test.ts", "**/*.test.ts", True),
    ("CLAUDE.md", "CLAUDE.md", True),
    ("docs/CLAUDE.md", "CLAUDE.md", False),
])
def test_glob_matching(path, glob, expected):
    assert matches(path, [glob]) is expected


def test_sessions_without_a_role_are_not_restricted(ws):
    allowed(ws, None, "changes/CHG-0001/status.yaml")


def test_planner_writes_intent_only_while_plan_is_in_progress(ws):
    allowed(ws, "planner", "changes/CHG-0001/intent.md")
    allowed(ws, "planner", "changes/CHG-0001/trace.yaml")
    assert "planner 不能写" in denied(ws, "planner", "changes/CHG-0001/spec.md")
    assert "只在 design 阶段工作" in denied(ws, "designer", "changes/CHG-0001/spec.md")

    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    assert "文档已冻结" in denied(ws, "planner", "changes/CHG-0001/intent.md")  # 审批中

    assert ws.run("approve", "--by", "alice")[0] == 0
    assert "只在 plan 阶段工作" in denied(ws, "planner", "changes/CHG-0001/intent.md")
    allowed(ws, "designer", "changes/CHG-0001/spec.md")
    assert "designer 不能写" in denied(ws, "designer", "changes/CHG-0001/intent.md")


def test_dev_is_confined_to_task_scope_and_told_the_way_out(ws):
    ws.to_develop()
    allowed(ws, "dev", "src/onboarding/steps/first.ts")
    # 变更请求文件只由引擎写，agent 用命令
    assert "aipm cr new" in denied(ws, "dev", "changes/CHG-0001/change-requests/CR-001.yaml")

    assert "target: tech-plan" in denied(ws, "dev", "src/billing/invoice.ts")
    assert "target: test" in denied(ws, "dev", "tests/unit/onboarding/redirect.test.ts")
    for upstream in ("contracts/api.openapi.yaml", "changes/CHG-0001/spec.md", "changes/CHG-0001/tech-plan.md"):
        reason = denied(ws, "dev", upstream)
        assert "只读" in reason and "aipm cr new" in reason
    assert "aipm task" in denied(ws, "dev", "changes/CHG-0001/status.yaml")
    assert "迁移文件" in denied(ws, "dev", "db/migrations/0001_init.sql")
    for config in ("aipm.yaml", "lanes.yaml", ".claude/settings.json", "CLAUDE.md", ".github/workflows/ci.yml"):
        assert "交给人处理" in denied(ws, "dev", config)


def test_test_roles_cannot_touch_implementation(ws):
    ws.to_develop()
    allowed(ws, "test", "tests/unit/onboarding/redirect.test.ts")
    assert "不能修改实现代码" in denied(ws, "test", "src/onboarding/first.ts")
    assert "文件范围" in denied(ws, "test", "tests/unit/billing/x.test.ts")
    # e2e 在这个变更里没有任务，哪里都写不了
    assert "文件范围" in denied(ws, "e2e", "tests/e2e/onboarding/x.spec.ts")


def test_task_env_narrows_scope_and_must_belong_to_role(ws):
    ws.to_develop()
    allowed(ws, "dev", "src/onboarding/a.ts", task="T-01")
    assert "不是 dev 的任务" in denied(ws, "dev", "src/onboarding/a.ts", task="T-02")
    assert "不存在" in denied(ws, "dev", "src/onboarding/a.ts", task="T-99")


def test_other_changes_and_outside_paths_are_off_limits(ws):
    ws.to_develop()
    assert "不能修改 CHG-0002" in denied(ws, "dev", "changes/CHG-0002/spec.md")
    assert "AIPM_CHANGE" in denied(ws, "dev", "src/onboarding/a.ts", change=None)
    assert "项目目录之外" in denied(ws, "dev", str(Path.home() / "somewhere" / "a.ts"))
    assert "没有角色" in denied(ws, "intern", "src/onboarding/a.ts")


def test_worktree_roles_write_only_in_their_worktree(ws, tmp_path_factory):
    ws.to_develop()
    wt = tmp_path_factory.mktemp("wt")
    shutil.copyfile(ws.root / "aipm.yaml", wt / "aipm.yaml")

    allowed(ws, "dev", "src/onboarding/a.ts", work_root=wt)
    # 直接改主检出里的代码不行
    assert "请在你的工作区" in denied(ws, "dev", str(ws.root / "src/onboarding/a.ts"), work_root=wt)
    # 状态分支上的变更请求，以及旧版本放变更请求的位置（主检出里的和工作区里的）
    for cr_file in (str(ws.state_dir / "change-requests" / "CR-001.yaml"), str(ws.dir / "change-requests" / "CR-001.yaml"),
                    "changes/CHG-0001/change-requests/CR-001.yaml"):
        assert "只由引擎写" in denied(ws, "dev", cr_file, work_root=wt)
    # 工作区里的上游文档同样只读
    assert "只读" in denied(ws, "dev", "contracts/api.openapi.yaml", work_root=wt)


# ---------- 命令行入口 ----------

def guard(ws, monkeypatch, payload, role="dev") -> tuple[int, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(payload if isinstance(payload, str) else json.dumps(payload)))
    if role:
        monkeypatch.setenv("AIPM_ROLE", role)
        monkeypatch.setenv("AIPM_CHANGE", CHG)
    return ws.run("guard", "write")


def test_guard_cli_blocks_with_exit_code_2_and_reason_on_stderr(ws, monkeypatch):
    ws.to_develop()
    code, out = guard(ws, monkeypatch, {"tool_name": "Edit", "tool_input": {"file_path": str(ws.root / "contracts/schema.sql")}})
    assert code == 2 and "aipm cr new" in out
    code, out = guard(ws, monkeypatch, {"tool_name": "Write", "tool_input": {"file_path": str(ws.root / "src/onboarding/a.ts")}})
    assert (code, out) == (0, "")
    code, _ = guard(ws, monkeypatch, {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": str(ws.root / "aipm.yaml")}})
    assert code == 2


def test_guard_cli_fails_closed_for_agents_and_open_for_humans(ws, monkeypatch):
    ws.to_develop()
    code, out = guard(ws, monkeypatch, "不是 JSON")
    assert code == 2 and "已拒绝" in out
    monkeypatch.delenv("AIPM_ROLE")
    monkeypatch.delenv("AIPM_CHANGE")
    assert guard(ws, monkeypatch, "不是 JSON", role=None)[0] == 0
    assert guard(ws, monkeypatch, {"tool_input": {"file_path": str(ws.root / "aipm.yaml")}}, role=None)[0] == 0


def test_guard_cli_ignores_tool_calls_without_a_path(ws, monkeypatch):
    ws.to_develop()
    assert guard(ws, monkeypatch, {"tool_name": "Bash", "tool_input": {"command": "ls"}})[0] == 0
