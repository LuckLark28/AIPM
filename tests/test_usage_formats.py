"""会话的用量和额度可以换格式，换了启动命令时说清楚哪些保护还在（审查报告 G8；02-engine.md 第 24 节）：

4. 读不出用量不等于没有用量：读不出时不记成 0，按 agents.usage.unreadable_session_usd 计入费用上限，报告里写明“读不出”；
   时限、会话数这些不看输出的限制照旧由引擎执行。
5. 换一个 agent 的启动命令时，引擎说清楚哪些保护还在、哪些不在：没有 hook 的会话不假装受保护。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from aipm import agents
from aipm.repo import Project

from test_develop import CHG, dev, started  # noqa: F401
from test_dispatch import calls, dispatch, use_agents
from test_deploy import set_config

LINE = '{"format": "aipm-usage/1", "cost_usd": %s, "turns": 3, "model": "other-cli-1"}'


def usage(ws, **values) -> None:
    """改 aipm.yaml 的 agents.usage（主检出里的，agent 改不了）。"""
    text = (ws.root / "aipm.yaml").read_text(encoding="utf-8")
    start = text.index("  usage:\n")
    end = text.index("\n  # 写入、Bash", start)
    block = "  usage:\n" + "".join(f"    {k}: {json.dumps(v)}\n" for k, v in values.items())
    (ws.root / "aipm.yaml").write_text(text[:start] + block.rstrip("\n") + text[end:], encoding="utf-8")


def results(rounds) -> list[dict]:
    return [r for rnd in rounds for r in rnd["results"] if r.get("role")]


# ---------- 读不出用量 ----------

def test_unreadable_usage_is_reported_and_not_counted_as_zero(started):
    """默认格式是 Claude Code 的；冒充的会话什么都不输出：读不出，如实标明，按 1 美元计入费用上限。"""
    use_agents(started, {"dev": "echo x >> note.txt", "test": "echo x >> note.txt"})
    code, out = started.run("dispatch", "--json")
    data = json.loads(out)
    got = results(data["rounds"])
    assert {r["usage"] for r in got} == {"unreadable"} and all(r["cost_usd"] is None and r["cost_assumed_usd"] == 1.0 for r in got)
    assert "Claude Code 的结果" in got[0]["usage_problem"]
    assert data["unmetered"][CHG]["sessions"] == 2 and data["unmetered"][CHG]["usd"] == 2.0
    assert agents.charged(Project(started.root), CHG) == 2.0 and agents.spent(Project(started.root), CHG) == 0.0
    text = started.run("dispatch", "--dry-run")[1]
    stats = json.loads(started.run("stats", "--json")[1])
    row = stats["by_change"][0]
    assert row["usage_unreadable"] == 2 and row["cost_assumed_usd"] == 2.0 and row["cost_usd"] == 0.0
    assert any("读不出用量" in a for a in stats["attention"])
    assert "读不出 2 次" in started.run("stats")[1]
    log = Path(got[0]["log"]).read_text(encoding="utf-8")
    assert "[用量读不出" in log


def test_sessions_that_never_report_usage_still_hit_the_cost_cap(started):
    """用量一直读不出时，费用上限照样有效：max_cost / unreadable_session_usd 个会话之后暂停，交给人，原因写明是估算的。"""
    use_agents(started, {"dev": "echo x >> note.txt", "test": "echo x >> note.txt"}, max_cost_usd_per_change=3)
    for _ in range(6):
        if started.status()["state"] != "in_progress":
            break
        started.run("dispatch")
    s = started.status()
    assert s["state"] == "blocked" and "读不出用量" in s["blocked_reason"]
    assert len(calls(started)) <= 4  # 3 美元 / 每次 1 美元，加上同一轮并行启动的一个
    before = len(calls(started))
    started.run("dispatch")
    assert len(calls(started)) == before  # 暂停之后不再启动
    assert started.run("resume", "--reason", "看过了", "--by", "alice")[0] == 0
    assert agents.charged(Project(started.root), CHG) == 0.0  # 人同意继续：估算也从头算


def test_the_agreed_format_is_read_from_the_session_output(started):
    usage(started, format="aipm-usage")
    use_agents(started, {"dev": "echo x >> note.txt\necho 'some text'\necho '%s'" % (LINE % "0.25"),
                         "test": "echo '%s'\necho x >> note.txt\necho '%s'" % (LINE % "9", LINE % "0.5")})
    data = json.loads(started.run("dispatch", "--json")[1])
    by = {r["role"]: r for r in results(data["rounds"])}
    assert by["dev"]["cost_usd"] == 0.25 and by["dev"]["usage"] == "read" and by["dev"]["model"] == "other-cli-1"
    assert by["test"]["cost_usd"] == 0.5  # 最后一行为准
    assert data["cost_usd"] == {CHG: 0.75} and not data["unmetered"]


@pytest.mark.parametrize("fmt, line", [
    ("aipm-usage", LINE % "-5"),             # 负数会把已花的钱减掉
    ("aipm-usage", LINE % '"0.1"'),          # 不是数
    ("aipm-usage", LINE % "NaN"),
    ("aipm-usage", LINE % "Infinity"),
    ("aipm-usage", '{"format": "aipm-usage/1", "turns": 3}'),
    ("aipm-usage", '{"format": "aipm-usage/1", "cost_usd": 0.1, "cost": -9}'),   # 多出来的字段：不符合格式
    ("aipm-usage", '{"format": "aipm-usage/1", "cost_usd": 0.1'),               # 写了一半
    ("claude-code", '{"type": "result", "total_cost_usd": -3, "num_turns": 1}'),
    ("claude-code", '{"type": "result", "total_cost_usd": null, "num_turns": 1}'),
])
def test_a_cost_that_is_not_a_non_negative_number_is_unreadable(started, fmt, line):
    usage(started, format=fmt)
    use_agents(started, {"dev": f"echo x >> note.txt\necho '{line}'", "test": "echo x >> note.txt"})
    got = {r["role"]: r for r in results(dispatch(started))}
    assert got["dev"]["usage"] == "unreadable" and got["dev"]["cost_usd"] is None and got["dev"]["cost_assumed_usd"] == 1.0
    assert agents.spent(Project(started.root), CHG) == 0.0 and agents.charged(Project(started.root), CHG) == 2.0


CONVERTER = '''import json, sys
text = open(sys.argv[1], encoding="utf-8").read()
cost = float(text.split("COST=")[1].split()[0])
print(json.dumps({"format": "aipm-usage/1", "cost_usd": cost, "turns": 2}))
'''


def test_a_project_command_converts_other_output_formats(started, monkeypatch):
    monkeypatch.setenv("DEPLOY_TOKEN", "deploy-secret")
    (started.root / "ops").mkdir()
    (started.root / "ops" / "usage.py").write_text(CONVERTER, encoding="utf-8")
    command = f'env > "$AIPM_PROJECT_ROOT/.aipm/env-usage.txt" && {json.dumps(sys.executable)} ops/usage.py {{output}}'
    usage(started, format="command", command=command)
    use_agents(started, {"dev": "echo x >> note.txt\necho 'done COST=0.4 tokens'", "test": "echo x >> note.txt\necho 'COST=0.1'"})
    data = json.loads(started.run("dispatch", "--json")[1])
    assert data["cost_usd"] == {CHG: 0.5} and not data["unmetered"]
    env = dict(l.split("=", 1) for l in (started.root / ".aipm" / "env-usage.txt").read_text(encoding="utf-8").splitlines() if "=" in l)
    assert "DEPLOY_TOKEN" not in env and "AIPM_SIGNING_KEY" not in env  # 只经过 checks.run：白名单环境变量
    rows = [json.loads(l) for l in (started.root / ".aipm" / "timings.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(r.get("check") == "usage" for r in rows)


@pytest.mark.parametrize("command, said", [
    ("sleep 5", "没有结束"),
    ("exit 4", "退出码 4"),
    ("echo 不是 JSON", "不是 JSON"),
    ("echo '{\"cost_usd\": 1}'", "不符合 aipm-usage/1"),
])
def test_a_conversion_command_that_fails_means_unreadable(started, command, said):
    usage(started, format="command", command=command, timeout_seconds=1)
    use_agents(started, {"dev": "echo x >> note.txt", "test": "echo x >> note.txt"})
    got = results(dispatch(started))
    assert all(r["usage"] == "unreadable" and said in r["usage_problem"] for r in got)
    assert agents.charged(Project(started.root), CHG) == 2.0


@pytest.mark.parametrize("values, said", [
    ({"format": "claude-code", "unreadable_session_usd": 0}, "必须是大于 0 的数"),
    ({"format": "claude-code", "unreadable_session_usd": -1}, "必须是大于 0 的数"),
    ({"format": "codex-json"}, "只能是"),
    ({"format": "command"}, "没有写 agents.usage.command"),
])
def test_a_broken_usage_configuration_never_turns_the_cap_off(started, values, said):
    usage(started, **values)
    use_agents(started, {"dev": "echo x >> note.txt\necho '%s'" % (LINE % "0.1"), "test": "echo x >> note.txt"})
    got = results(dispatch(started))
    assert all(r["usage"] == "unreadable" and said in r["usage_problem"] and r["cost_assumed_usd"] == 1.0 for r in got)


def test_time_limits_hold_whatever_the_output_format(started):
    """不看输出的限制照旧：会话超过 max_minutes 被结束，同样按读不出用量计。"""
    usage(started, format="aipm-usage")
    use_agents(started, {"dev": "sleep 30", "test": "echo x >> note.txt"})
    set_config(started, "  max_minutes: 30", "  max_minutes: 0.02")
    got = {r["role"]: r for r in results(dispatch(started))}
    assert got["dev"]["timed_out"] and got["dev"]["usage"] == "unreadable"


# ---------- 换了启动命令：哪些保护还在 ----------

def test_a_command_without_the_hook_says_which_protections_are_gone(started):
    use_agents(started, {"dev": "echo x >> note.txt", "test": "echo x >> note.txt"})
    code, out = started.run("dispatch")
    assert "不受引擎的 Bash、读写守卫约束" in out
    assert "不在了：写入守卫" in out and "不在了：读文件守卫" in out and "仍然在：人的操作要签名" in out
    events = [e for e in agents.events(Project(started.root)) if e["type"] == "session"]
    assert events and all(e["guarded"] is False for e in events)
    assert any("不受引擎的 hook 守卫约束" in a for a in agents.stats(Project(started.root))["attention"])


@pytest.mark.parametrize("guard, hooked", [("claude-code", True), ("none", False), ("cursor", False)])
def test_the_guard_setting_decides_what_the_engine_claims(started, guard, hooked):
    use_agents(started, {"dev": "echo x >> note.txt", "test": "echo x >> note.txt"})
    set_config(started, 'sh \\"$AIPM_STATE_ROOT/.aipm/fake/$AIPM_ROLE.sh\\""',
               'sh \\"$AIPM_STATE_ROOT/.aipm/fake/$AIPM_ROLE.sh\\" \\"$AIPM_CLAUDE_SETTINGS\\""')
    set_config(started, "  guard: claude-code", f"  guard: {guard}")
    p = agents.protections(Project(started.root))
    assert p["hooked"] is hooked and bool(p["lost"]) is not hooked and p["kept"]
    out = started.run("dispatch")[1]
    assert ("不在了：写入守卫" in out) is not hooked
    assert all(e["guarded"] is hooked for e in agents.events(Project(started.root)) if e["type"] == "session")
