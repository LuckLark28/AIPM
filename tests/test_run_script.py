"""scripts/run_real_change.py：人工审批不把含糊输入当决定、不替人提交没看过的改动；会话的命令权限。"""
from __future__ import annotations

import argparse
import importlib.util
import subprocess
from pathlib import Path

import pytest
import yaml

from test_deploy import deploying  # noqa: F401
from test_develop import CHG, dev, git, started  # noqa: F401

_spec = importlib.util.spec_from_file_location("run_real_change", Path(__file__).resolve().parents[1] / "scripts" / "run_real_change.py")
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

DIRTY = "scripts/release/health.sh"


@pytest.fixture
def waiting(deploying):
    """等人确认发布，变更的工作区里有一个没提交的脚本改动。"""
    assert deploying.run("submit")[0] == 0
    (deploying.work / DIRTY).write_text("#!/bin/sh\ntrue  # 会话留下的改动\n", encoding="utf-8")
    return deploying


def approve(ws, monkeypatch, *answers: str, auto: bool = False) -> tuple[bool, list[str]]:
    """用给定的键盘输入走一次审批。返回 (结果, 出现过的提问)。"""
    run = script.Run(argparse.Namespace(dir=str(ws.root), auto_approve=auto, approver="alice"))

    def aipm(*args, check=True):
        code, out = ws.run(*args)
        return subprocess.CompletedProcess(args, code, out, "")

    asked, queue = [], list(answers)

    def keyboard(prompt: str = "") -> str:
        asked.append(prompt)
        return queue.pop(0)

    monkeypatch.setattr(run, "aipm", aipm)
    monkeypatch.setattr("builtins.input", keyboard)
    ok = run.approve("deploy")
    assert not queue, f"还有没用到的输入：{queue}"
    return ok, asked


def decisions(ws) -> list[tuple[str, str]]:
    return [(a["decision"], a["comment"]) for a in ws.status()["approvals"] if a["artifact"] == "release"]


def head(ws) -> str:
    return git(ws.work, "rev-parse", "HEAD")


def test_unclear_input_is_asked_again_instead_of_rejecting(waiting, monkeypatch):
    before = head(waiting)
    # 回车、拼错、选 n 后理由留空、理由误输成 y，都不算决定
    ok, asked = approve(waiting, monkeypatch, "", "yse", "n", "", "n", "y", "n", "回滚没有覆盖重新发布")
    assert ok and decisions(waiting) == [("rejected", "回滚没有覆盖重新发布")]
    assert head(waiting) == before  # 驳回不提交任何东西
    assert len(asked) == 8


def test_uncommitted_changes_are_shown_and_only_those_are_committed(waiting, monkeypatch, capsys):
    before = head(waiting)
    shown = []
    monkeypatch.setattr(script, "say", lambda text="": shown.append(text))
    ok, asked = approve(waiting, monkeypatch, "y")
    assert ok and decisions(waiting) == [("approved", "")]
    assert DIRTY in "\n".join(shown) and "会话留下的改动" in "\n".join(shown)  # 批准之前看得到改了什么
    assert "提交上面这些改动" in asked[0]
    assert git(waiting.work, "diff", "--name-only", before, "HEAD") == DIRTY
    assert git(waiting.root, "status", "--porcelain") == ""  # 提交在变更的工作区里，主检出不动


def test_auto_approve_never_commits_unseen_changes(waiting, monkeypatch):
    before = head(waiting)
    ok, asked = approve(waiting, monkeypatch, auto=True)
    assert not ok and not asked and head(waiting) == before and decisions(waiting) == []


def test_clean_workspace_needs_no_extra_commit(waiting, monkeypatch):
    git(waiting.work, "checkout", "--", DIRTY)
    before = head(waiting)
    ok, asked = approve(waiting, monkeypatch, "y")
    assert ok and head(waiting) == before and "提交" not in asked[0]


def test_scripts_called_through_bash_are_shown_for_review(waiting, monkeypatch):
    git(waiting.work, "checkout", "--", DIRTY)
    plan = waiting.dir / "deploy-plan.yaml"
    plan.write_text(plan.read_text(encoding="utf-8").replace("command: scripts/", "command: bash scripts/"), encoding="utf-8")
    run = script.Run(argparse.Namespace(dir=str(waiting.root), auto_approve=False, approver="alice"))
    shown = []
    monkeypatch.setattr(run, "show", lambda rel, limit=60: shown.append(rel))
    run.show_stage("deploy")
    assert shown == [f"changes/{CHG}/deploy-plan.yaml", "scripts/release/deploy.sh", DIRTY, "scripts/release/rollback.sh"]


def test_sessions_get_production_permissions_and_only_the_releaser_runs_its_scripts(tmp_path):
    claude = tmp_path / "claude"
    claude.write_text('#!/bin/sh\nfor a in "$@"; do printf \'%s\\n\' "$a"; done\n', encoding="utf-8")  # 把收到的参数逐行打印出来
    claude.chmod(0o755)
    run = script.Run(argparse.Namespace(dir=str(tmp_path / "textkit"), auto_approve=False, approver="alice",
                                        claude=str(claude), minutes=15, budget="2.00", max_cost="10",
                                        replace_claude_sandbox=False))
    run.setup()
    config = yaml.safe_load((run.root / "aipm.yaml").read_text(encoding="utf-8"))
    # 人自己的 Claude Code 命令沙箱：不加 --replace-claude-sandbox 时脚本不让引擎关掉它
    assert config["isolation"]["session"]["replace_claude_sandbox"] is False
    agreed = script.Run(argparse.Namespace(dir=str(tmp_path / "agreed" / "textkit"), auto_approve=False, approver="alice",
                                           claude=str(claude), minutes=15, budget="2.00", max_cost="10",
                                           replace_claude_sandbox=True))
    agreed.setup()
    assert yaml.safe_load((agreed.root / "aipm.yaml").read_text(encoding="utf-8"))["isolation"]["session"]["replace_claude_sandbox"] is True
    prompt = tmp_path / "prompt.md"
    prompt.write_text("提示词", encoding="utf-8")
    env = dict(run.env, AIPM_ROLE="dev", AIPM_PROMPT_FILE=str(prompt), AIPM_MODEL="m", AIPM_EFFORT="low",
               AIPM_SESSION_ARGS="--no-session-persistence", AIPM_CLAUDE_SETTINGS="/x/settings.json")
    args = subprocess.run(config["agents"]["command"], shell=True, cwd=run.root, env=env, capture_output=True, text=True,
                          check=True).stdout.splitlines()
    assert args[:2] == ["-p", "提示词"] and args[-2:] == ["--max-budget-usd", "2.00"]
    # hook 由引擎指定，Bash 不按前缀放行，没有额外放开 python、cat、ls
    assert args[args.index("--settings") + 1] == "/x/settings.json" and args[args.index("--setting-sources") + 1] == "user"
    assert args[args.index("--allowedTools") + 1:args.index("--output-format")] == ["Bash", "Read", "Edit", "Write", "Glob", "Grep"]
    assert not any("Bash(" in a for a in args)
    assert not (run.root / ".claude").exists()
    bash = config["agents"]["bash"]
    assert bash["releaser"] == ["bash -n scripts/release/*", "bash scripts/release/rehearse*", "bash scripts/release/verify*"]
    assert all("bash" not in " ".join(bash[r]) for r in ("dev", "test", "e2e"))
    assert config["approvals"]["approvers"][0]["name"] == "alice" and run.env["AIPM_SIGNING_KEY"]
    notes = (run.root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "`rehearse` 开头" in notes and "`verify` 开头" in notes and "PYTHONPATH" not in notes