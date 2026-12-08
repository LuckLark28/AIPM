"""事故处理中断之后接得上，而且不会悄悄停下（02-engine.md 25.1，不变量 1）。

做法：故障注入。事故处理的每一步写完之后调用 steps.reached(名字)；测试把它换成“到这一步就中断”（抛出一个不被捕获的异常，
和进程被杀一样，后面的步骤都不做），然后运行下一次 health check（或 monitor run），核对结果只有两种：
  - 做完了：回滚了、建立了修复变更，而且只建了一个；
  - 交给人并发了提醒：回滚命令执行过没有说不清（“开始了、没有结果”）时，不再执行一次，按回滚失败交给人。
回滚命令的执行次数不超过一次。回滚命令执行之中被杀，用真的子进程：回滚脚本自己把运行 aipm 的进程 kill -9。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from aipm import release, steps
from aipm.repo import Project
from conftest import cached_state
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, dev, git, started  # noqa: F401
from test_health import break_production, go_live
from test_maintain import live, metric  # noqa: F401
from test_release import log

SRC = str(Path(__file__).resolve().parents[1] / "src")
FIX = "CHG-0002"


class Killed(BaseException):
    """进程在这一步被杀：不是 Exception，引擎的任何兜底都接不住它。"""


def alerts(ws) -> list[str]:
    path = ws.root / ".aipm" / "alerts.log"
    return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


def hooks(ws) -> None:
    set_config(ws, 'on_incident: ""', 'on_incident: "echo incident $AIPM_INCIDENT_SIGNALS >> .aipm/alerts.log"')
    set_config(ws, 'on_urgent: ""', 'on_urgent: "echo urgent $AIPM_URGENT_CHANGE $AIPM_URGENT_SIGNAL >> .aipm/alerts.log"')


def followup(ws, sig: str = "SIG-0001") -> dict:
    return json.loads((ws.state / "health" / "followups" / f"{sig}.json").read_text(encoding="utf-8"))


def kill_at(monkeypatch, name: str) -> list[str]:
    """到 name 这一步就中断。返回走过的步骤。"""
    seen = []

    def reached(step: str) -> None:
        seen.append(step)
        if step == name:
            raise Killed(step)
    monkeypatch.setattr(steps, "reached", reached)
    return seen


def changes(ws) -> list[str]:
    return sorted(p.name for p in (ws.state / "changes").iterdir())


def outcome_is_done_or_handed(ws, sig: str = "SIG-0001") -> str:
    """不会悄悄停下：做完了（修复建好了），或者交给人并提醒了。返回是哪一种。"""
    rec = followup(ws, sig)
    if rec["outcome"] == "pending":
        assert rec["fix_change"], rec
        return "done"
    assert rec["outcome"] == "handed_to_human", rec
    assert any(line.startswith("urgent") for line in alerts(ws)), alerts(ws)  # 发了提醒（on_urgent）
    return "handed"


# 每一步中断之后应当是什么结果：回滚命令执行之前中断的，接着做完；留下“开始了”之后、结果记下之前中断的，交给人
HEALTH_EXPECT = {
    "journal": ("done", 1), "signal": ("done", 1), "open": ("done", 1), "followup": ("done", 1), "alerted": ("done", 1),
    "attempt": ("done", 1), "marker": ("handed", 0), "executed": ("handed", 1), "recorded": ("done", 1),
    "reopened": ("done", 1), "attempt_done": ("done", 1), "probed": ("done", 1), "closed": ("done", 1),
    "fix_creating": ("done", 1), "fix_created": ("done", 1), "fix_linked": ("done", 1),
}


def test_every_step_is_covered():
    assert set(HEALTH_EXPECT) == set(steps.STEPS)
    # 每一步都真的在流程里（源码里有 reached("<名字>")），没有写了名字却不调用的
    text = "".join(p.read_text(encoding="utf-8") for p in (Path(SRC) / "aipm").glob("*.py"))
    for name in steps.STEPS:
        assert f'steps.reached("{name}")' in text, name


@pytest.fixture
def online(deploying):
    def build():
        go_live(deploying, cache=True)
        hooks(deploying)

    cached_state("online", deploying.root, build)
    return deploying


def first_failure(ws) -> str:
    released = ws.status()["releases"][0]["at"][:10]
    break_production(ws)
    code, _ = ws.run("health", "check", "--at", f"{released}T23:51:00Z")
    assert code == 1
    return released


@pytest.mark.parametrize("step", list(HEALTH_EXPECT))
def test_health_check_interrupted_at_each_step_is_finished_or_handed_over(online, monkeypatch, step):
    ws = online
    day = first_failure(ws)
    seen = kill_at(monkeypatch, step)
    with pytest.raises(Killed):
        ws.run("health", "check", "--at", f"{day}T23:52:00Z")
    assert seen[-1] == step
    monkeypatch.setattr(steps, "reached", lambda name: None)
    code, out = ws.run("health", "check", "--at", f"{day}T23:53:00Z")
    kind, runs = HEALTH_EXPECT[step]
    assert outcome_is_done_or_handed(ws) == kind, out
    assert log(ws).count("rolled-back") == runs, (log(ws), out)
    s = ws.status()
    assert "rollback_pending" not in s  # 不会留着“开始了”
    if kind == "done":
        assert followup(ws)["fix_change"] == FIX and changes(ws) == [CHG, FIX], changes(ws)  # 修复只建了一个
        assert (s["stage"], s["state"]) == ("deploy", "blocked")
    else:
        rec = followup(ws)
        assert rec["cause"] == "rollback_interrupted" and "不知道" in rec["reason"] + out, rec
        last = [r for r in s["releases"] if r["action"] == "rollback"][-1]
        assert last["ok"] is False and "不再执行一次" in last["detail"]
        urgent = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in (ws.state / "signals").glob("SIG-*.yaml")]
        assert any(u["source"] == "engine" and u["type"] == "incident" for u in urgent)  # 回滚失败照旧建紧急变更
        assert any(line.startswith("urgent") for line in alerts(ws))
    # 只告警了一次事故（中断在“已告警”之前的，接着做时再告警一次也可以，但事故信号只有一条）
    incidents = [p for p in (ws.state / "signals").glob("SIG-*.yaml")
                 if yaml.safe_load(p.read_text(encoding="utf-8"))["source"] == "health"]
    assert len(incidents) == 1, incidents
    assert any(line.startswith("incident SIG-0001") for line in alerts(ws))
    # 再来一次：不会再回滚，不会再建修复
    ws.run("health", "check", "--at", f"{day}T23:54:00Z")
    assert log(ws).count("rolled-back") == runs and followup(ws)["fix_change"] == (FIX if kind == "done" else None)
    assert ws.run("verify")[0] == 0


MONITOR_STEPS = [s for s in HEALTH_EXPECT if s not in ("open", "probed")]  # 监控项的事故没有“进行中的健康事故”，回滚后不重测


@pytest.fixture
def breached(live, monkeypatch):
    hooks(live)
    metric(live, 0.15)  # 突破事故阈值 < 0.20
    return live


@pytest.mark.parametrize("step", MONITOR_STEPS)
def test_monitor_run_interrupted_at_each_step_is_finished_or_handed_over(breached, monkeypatch, step):
    ws = breached
    kill_at(monkeypatch, step)
    with pytest.raises(Killed):
        ws.run("monitor", "run", "--at", "2026-03-05T00:00:00Z")
    monkeypatch.setattr(steps, "reached", lambda name: None)
    code, out = ws.run("monitor", "run", "--at", "2026-03-05T00:10:00Z")
    kind, runs = HEALTH_EXPECT[step]
    assert outcome_is_done_or_handed(ws) == kind, out
    assert log(ws).count("rolled-back") == runs, (log(ws), out)
    assert "rollback_pending" not in ws.status()
    if kind == "done":
        assert followup(ws)["fix_change"] == FIX and changes(ws) == [CHG, FIX]
    ws.run("monitor", "run", "--at", "2026-03-05T00:20:00Z")
    assert log(ws).count("rolled-back") == runs
    assert ws.run("verify")[0] == 0


def test_a_rollback_killed_while_its_command_runs_is_not_run_again(deploying, monkeypatch):
    """回滚命令执行之中，运行 aipm 的进程被 kill -9（真的子进程，没有任何清理）：下一次探测看到“开始了、没有结果”，不再执行，交给人。"""
    ws = deploying
    script = ws.work / "scripts" / "release" / "rollback.sh"
    script.write_text('#!/bin/sh\ncd "$AIPM_PROJECT_ROOT" && test ! -f .aipm/fail-rollback && echo rolled-back >> .aipm/release.log'
                      ' && if [ -f .aipm/kill-pid ]; then kill -9 "$(cat .aipm/kill-pid)"; sleep 1; fi\n', encoding="utf-8")
    go_live(ws)
    hooks(ws)
    day = first_failure(ws)
    runner = ("import os, sys\nopen('.aipm/kill-pid', 'w').write(str(os.getpid()))\nfrom aipm import cli\n"
              f"sys.exit(cli.main(['health', 'check', '--at', '{day}T23:52:00Z']))\n")
    env = {**os.environ, "PYTHONPATH": SRC, "PYTHONDONTWRITEBYTECODE": "1"}  # 不往源码目录写字节码（test_drill 核对仓库没被写过）
    r = subprocess.run([sys.executable, "-c", runner], cwd=ws.root, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == -9, (r.returncode, r.stdout, r.stderr)
    (ws.root / ".aipm" / "kill-pid").unlink()
    assert log(ws).count("rolled-back") == 1
    assert ws.status().get("rollback_pending")  # 留下了“开始了”，没有结果
    code, out = ws.run("health", "check", "--at", f"{day}T23:53:00Z")
    assert log(ws).count("rolled-back") == 1, out  # 没有再执行
    rec = followup(ws)
    assert (rec["outcome"], rec["cause"]) == ("handed_to_human", "rollback_interrupted"), rec
    assert "不再执行一次" in out and any(line.startswith("urgent") for line in alerts(ws))
    assert "rollback_pending" not in ws.status()


def test_a_human_rollback_interrupted_is_handed_over_by_the_next_probe(online, monkeypatch):
    """不属于事故的回滚（人运行的）开始了、没有结果：下一次 health check 不再执行，按回滚失败交给人。人自己再运行一次才会执行。"""
    ws = online
    kill_at(monkeypatch, "marker")
    with pytest.raises(Killed):
        ws.run("rollback", "run", "--reason", "客户投诉", "--by", "alice")
    monkeypatch.setattr(steps, "reached", lambda name: None)
    assert log(ws).count("rolled-back") == 0 and ws.status()["rollback_pending"]["by"] == "alice"
    code, out = ws.run("health", "check")
    assert "不再执行一次，按回滚失败交给人" in out and log(ws).count("rolled-back") == 0, out
    assert "rollback_pending" not in ws.status() and any(line.startswith("urgent") for line in alerts(ws))
    # 人查明之后明确再运行一次：这时才执行
    code, out = ws.run("rollback", "run", "--change", CHG, "--reason", "查过了，再回滚一次", "--by", "alice")
    assert code == 0 and log(ws).count("rolled-back") == 1, out


def test_a_second_rollback_while_one_is_running_does_not_execute(online):
    """另一个进程正拿着这个变更的回滚锁（正在回滚）：不执行，也不当成中断。"""
    ws = online
    change = Project(ws.root).change(CHG)
    with release._rollback_lock(change):
        code, out = ws.run("rollback", "run", "--reason", "x", "--by", "alice")
        assert code == 2 and "另一个进程正在回滚" in out
        assert release.running(change)
    assert not release.running(change) and log(ws).count("rolled-back") == 0


def test_rolling_back_again_after_an_interrupted_rollback_does_not_execute(online, monkeypatch):
    """不经过 health check、直接再运行一次回滚（人、发布失败之后的回滚）：上一次开始了、没有结果，这一次也不执行，按回滚失败报告。"""
    ws = online
    kill_at(monkeypatch, "executed")  # 回滚命令执行完了，结果还没记下
    with pytest.raises(Killed):
        ws.run("rollback", "run", "--reason", "客户投诉", "--by", "alice")
    monkeypatch.setattr(steps, "reached", lambda name: None)
    assert log(ws).count("rolled-back") == 1
    code, out = ws.run("rollback", "run", "--change", CHG, "--reason", "再回滚一次", "--by", "alice")
    assert code == 1 and "不再执行一次" in out and log(ws).count("rolled-back") == 1, out
    last = [r for r in ws.status()["releases"] if r["action"] == "rollback"][-1]
    assert last["ok"] is False and "rollback_pending" not in ws.status()


def test_a_health_check_that_finds_another_one_handling_the_incident_only_records_the_probe(online, monkeypatch):
    """另一个 health check 正在处理事故（拿着事故锁，可能正在回滚）：这一次只记探测结果，不把它的“开始了”当成中断。"""
    import fcntl
    ws = online
    day = first_failure(ws)
    kill_at(monkeypatch, "marker")
    with pytest.raises(Killed):
        ws.run("health", "check", "--at", f"{day}T23:52:00Z")
    monkeypatch.setattr(steps, "reached", lambda name: None)
    lock = ws.root / ".aipm" / "locks" / "incident.lock"
    with lock.open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # 像另一个进程正拿着它
        probes = len((ws.state / "health" / "probes.jsonl").read_text(encoding="utf-8").splitlines())
        code, out = ws.run("health", "check", "--at", f"{day}T23:53:00Z")
        assert "正在处理事故" in out and ws.status().get("rollback_pending"), out
        assert followup(ws)["outcome"] == "pending"
        assert len((ws.state / "health" / "probes.jsonl").read_text(encoding="utf-8").splitlines()) == probes + 1
    code, out = ws.run("health", "check", "--at", f"{day}T23:54:00Z")  # 它不在了：接着处理（这里是交给人）
    assert followup(ws)["cause"] == "rollback_interrupted" and log(ws).count("rolled-back") == 0, out
