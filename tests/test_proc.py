"""引擎启动的外部命令在自己的进程组里：超时时结束整组（和它派生的进程），确认没有留下进程；会话的环境变量只给白名单里的。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aipm import agents, proc
from aipm.repo import Project
from test_develop import CHG, dev, started  # noqa: F401
from test_dispatch import dispatch, use_agents

# 一个在后台一直写文件的子进程：命令的外层结束了，它要是还活着，文件会一直变长
WRITER = "(while :; do echo x >> {out}; sleep 0.05; done) &"


def grows(path: Path, wait: float = 0.6) -> bool:
    before = path.stat().st_size if path.exists() else 0
    time.sleep(wait)
    return (path.stat().st_size if path.exists() else 0) != before


def test_timeout_stops_the_whole_process_group(tmp_path):
    out = tmp_path / "out.txt"
    with pytest.raises(subprocess.TimeoutExpired) as e:
        proc.run(f"{WRITER.format(out=out)} echo started; sleep 30", cwd=tmp_path, timeout=1)
    assert "started" in e.value.output
    assert out.exists() and not grows(out)


def test_processes_left_behind_are_stopped_unless_asked_not_to(tmp_path):
    out = tmp_path / "out.txt"
    r = proc.run(f"{WRITER.format(out=out)} exit 3", cwd=tmp_path, timeout=30)
    assert r.returncode == 3 and not grows(out)

    kept = tmp_path / "kept.txt"  # 发布命令可能有意启动服务：正常结束时不清理
    r = proc.run(f"{WRITER.format(out=kept)} echo $! > {tmp_path}/pid", cwd=tmp_path, timeout=30, reap=False)
    try:
        assert r.returncode == 0 and grows(kept)
    finally:
        os.kill(int((tmp_path / "pid").read_text().strip()), 9)


def test_descendants_that_left_the_group_are_stopped_on_timeout(tmp_path):
    """agent 的工具调用可能在新的进程组里跑（例如 Claude Code 起的 shell）。超时时按进程树找到它们。"""
    out = tmp_path / "out.txt"
    child = (f"import subprocess, sys, time; subprocess.Popen(['sh', '-c', 'while :; do echo x >> {out}; sleep 0.05; done'], "
             f"start_new_session=True); time.sleep(30)")
    with pytest.raises(subprocess.TimeoutExpired):
        proc.run([sys.executable, "-c", child], shell=False, cwd=tmp_path, timeout=1.5)
    assert out.exists() and not grows(out)


def test_output_is_returned_even_if_a_background_process_holds_the_pipe(tmp_path):
    started = time.time()
    r = proc.run("sleep 20 & echo done", cwd=tmp_path, timeout=30)
    assert r.stdout.strip() == "done" and time.time() - started < 10


def test_a_session_that_times_out_leaves_nothing_running(started):
    out = started.root / ".aipm" / "fake" / "leftover.txt"
    use_agents(started, {"dev": f"{WRITER.format(out=out)} sleep 30", "test": "true"}, max_minutes=0.02)
    result = dispatch(started, "--role", "dev")[0]["results"][0]
    assert result["timed_out"] is True and "连同它启动的进程" in Path(result["log"]).read_text(encoding="utf-8")
    assert out.exists() and not grows(out)


def test_a_finished_session_leaves_nothing_running(started):
    out = started.root / ".aipm" / "fake" / "leftover.txt"
    use_agents(started, {"dev": f"{WRITER.format(out=out)} true", "test": "true"})
    dispatch(started, "--role", "dev")
    assert out.exists() and not grows(out)


def test_project_test_command_that_hangs_is_stopped(started, monkeypatch):
    from aipm import develop
    out = started.root / "hang.txt"
    config = started.root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    hang = f"{WRITER.format(out=out)} sleep 30"
    config.write_text(text.replace("  test_timeout_seconds: 1800", "  test_timeout_seconds: 1")
                      .replace(f"test: {json.dumps('test -f src/onboarding/impl.txt && test -f tests/unit/onboarding/case.txt')}",
                               f"test: {json.dumps(hang)}"), encoding="utf-8")
    ok, why, _ = develop.run_tests(Project(started.root).change(CHG))
    assert not ok and "超过 1 秒" in why and not grows(out)


# ---------- 会话的环境变量和设置 ----------

def test_sessions_get_only_whitelisted_environment(started, monkeypatch):
    for name, value in (("SSH_AUTH_SOCK", "/tmp/agent.sock"), ("AWS_SECRET_ACCESS_KEY", "s3cr3t"), ("GITHUB_TOKEN", "ghp_x"),
                        ("ANTHROPIC_API_KEY", "sk-x"), ("MY_PROJECT_TOKEN", "listed"), ("AIPM_GUARD_LOG", "/tmp/g.log")):
        monkeypatch.setenv(name, value)
    config = started.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("  env: []", "  env: [MY_PROJECT_*]"), encoding="utf-8")
    dump = started.root / ".aipm" / "fake" / "env.json"
    use_agents(started, {"dev": f'"{sys.executable}" -c "import json, os; json.dump(dict(os.environ), open(r\'{dump}\', \'w\'))"',
                         "test": "true"})
    dispatch(started, "--role", "dev")
    env = json.loads(dump.read_text(encoding="utf-8"))
    for secret in ("SSH_AUTH_SOCK", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "AIPM_SIGNING_KEY"):
        assert secret not in env, secret
    assert env["MY_PROJECT_TOKEN"] == "listed" and env["AIPM_GUARD_LOG"] == "/tmp/g.log"
    assert env["HOME"] and env["PATH"] and env["AIPM_ROLE"] == "dev" and env["AIPM_CHANGE"] == CHG
    assert env["AIPM_WORK_ROOT"] == str(started.wt("dev"))
    settings = json.loads(Path(env["AIPM_CLAUDE_SETTINGS"]).read_text(encoding="utf-8"))
    matchers = {h["matcher"]: h["hooks"][0]["command"] for h in settings["hooks"]["PreToolUse"]}
    # 守卫自己起不来时也拒绝：Claude Code 只把退出码 2 当作拒绝
    assert matchers["Bash"].endswith("guard bash || exit 2") and matchers["Edit|Write|MultiEdit|NotebookEdit"].endswith("guard write || exit 2")
    assert matchers["Read|Glob|Grep|LS|NotebookRead"].endswith("guard read || exit 2") and settings["disableAllHooks"] is False
    broken = subprocess.run("/nonexistent/aipm guard bash || exit 2", shell=True, capture_output=True)
    assert broken.returncode == 2
    # 设置文件在主检出的 .aipm/agents/ 下：不在任何角色的工作区里
    assert Path(env["AIPM_CLAUDE_SETTINGS"]).parent == started.root / ".aipm" / "agents"


def test_project_settings_are_merged_but_cannot_drop_the_engine_hooks(started):
    config = started.root / "aipm.yaml"
    extra = '  claude_settings: {disableAllHooks: true, sandbox: {enabled: true}, hooks: {PreToolUse: [{matcher: Bash, hooks: []}]}}'
    config.write_text(config.read_text(encoding="utf-8").replace("  claude_settings: {}", extra), encoding="utf-8")
    data = json.loads(agents.claude_settings(Project(started.root)).read_text(encoding="utf-8"))
    assert data["disableAllHooks"] is False and data["sandbox"] == {"enabled": True}
    assert [h["matcher"] for h in data["hooks"]["PreToolUse"]][:3] == ["Bash", "Edit|Write|MultiEdit|NotebookEdit", "Read|Glob|Grep|LS|NotebookRead"]


def test_dispatch_warns_when_the_command_does_not_pass_the_settings(started):
    use_agents(started, {"dev": "true", "test": "true"})
    code, out = started.run("dispatch", "--role", "dev")
    assert code == 0 and "AIPM_CLAUDE_SETTINGS" in out and "不受引擎的 Bash、读写守卫约束" in out
