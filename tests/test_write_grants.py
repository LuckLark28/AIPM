"""方案分给角色的文件、角色却没有写权限（02-engine.md 第 4 节、19.8）：方案阶段就拦住（A3），人回答上报的问题时能一起放开；
离开暂停之后，引擎为那次暂停发的提醒自动关掉。"""
from __future__ import annotations

import json

import pytest
import yaml

from aipm import gates, permissions
from aipm.repo import Project, load_yaml
from test_develop import CHG, dev, started  # noqa: F401
from test_escalate import answer, as_role, escalate, reminder

CONFIG = {"paths": {"src": ["src/**"], "unit_tests": ["tests/**", "src/**/test_*.py"], "contracts": ["contracts/**"], "migrations": ["db/**"],
                    "ai_config": ["aipm.yaml"]},
          "roles": {"dev": {"write": ["@src"]}, "test": {"write": ["@unit_tests"]}, "e2e": {"write": []}}, "always_deny": ["@ai_config", "ci/**"]}


def gaps(role: str, *scope: str) -> list[tuple[str, bool]]:
    trace = {"tasks": [{"id": "T-01", "role": role, "scope": list(scope)}]}
    return [(g["path"], g["why_not"] is None) for g in permissions.scope_gaps(CONFIG, trace)]


def test_scopes_inside_the_role_range_are_not_gaps():
    assert gaps("dev", "src/a.py", "src/pkg/**", "src/*.py", "src/**") == []
    assert gaps("test", "tests/test_a.py", "tests/**", "src/pkg/test_a.py") == []


@pytest.mark.parametrize("role, path, grantable", [
    ("dev", "setup.py", True), ("dev", "tools/build.py", True), ("test", "conftest.py", True),
    ("dev", "**", False), ("dev", "tools/**", False), ("dev", "../x.py", False), ("dev", "/etc/x", False),
    ("dev", "aipm.yaml", False), ("dev", "lanes.yaml", False), ("dev", "prompts/dev.md", False), ("dev", ".claude/settings.json", False),
    ("dev", ".github/workflows/ci.yml", False), ("dev", "ci/run.sh", False), ("dev", "db/1.sql", False), ("dev", "contracts/api.yaml", False),
    ("dev", "changes/CHG-0001/spec.md", False), ("dev", "tests/test_a.py", False), ("dev", "src/test_a.py", False), ("test", "src/a.py", False)])
def test_only_plain_files_outside_the_protected_ones_can_be_allowed(role, path, grantable):
    assert gaps(role, path) == [(path, grantable)]


def wants(ws, path: str = "setup.py") -> None:
    """方案把根目录的一个文件也分给 T-01（dev）。"""
    trace = load_yaml(ws.dir / "trace.yaml")
    next(t for t in trace["tasks"] if t["id"] == "T-01")["scope"].append(path)
    (ws.dir / "trace.yaml").write_text(yaml.safe_dump(trace, allow_unicode=True, sort_keys=False), encoding="utf-8")


def question_item(ws) -> dict:
    code, out = ws.run("inbox", "--json")
    assert code == 0, out
    return next(i for i in json.loads(out)["items"] if i["type"] == "question")


def test_a3_fails_in_the_plan_stage_and_says_what_to_do(dev):
    change = Project(dev.root).change(CHG)
    assert gates.a3_scopes_disjoint(gates.Context(change)).status == "pass"
    wants(dev)
    r = gates.a3_scopes_disjoint(gates.Context(Project(dev.root).change(CHG)))
    assert r.status == "fail" and "setup.py" in r.messages[0] and "aipm escalate" in r.messages[0]


def test_the_answer_allows_the_file_and_the_role_can_then_write_it(started, monkeypatch):
    ws = started
    wants(ws)
    project = Project(ws.root)
    target = ws.wt("dev") / "setup.py"
    before = permissions.decide(project, ws.wt("dev"), "dev", CHG, "T-01", target, unit="dev")
    assert not before.allowed and "aipm escalate" in before.reason
    assert escalate(ws, monkeypatch, "dev", "要改 setup.py 才能打包")[0] == 0
    item = question_item(ws)
    assert item["detail"]["allow_write"] == [{"role": "dev", "path": "setup.py", "tasks": ["T-01"]}]
    assert any("--allow-write setup.py" in c for c in item["commands"])

    config = (ws.root / "aipm.yaml").read_text(encoding="utf-8")
    for bad in ("aipm.yaml", "other.py"):  # 不是方案分出去的：什么都不改，问题还在
        code, out = ws.run("answer", "Q-1", "--change", CHG, "--text", "行", "--allow-write", bad, "--by", "alice")
        assert code == 2 and "不能放开" in out
    assert (ws.root / "aipm.yaml").read_text(encoding="utf-8") == config and ws.status()["state"] == "blocked"
    as_role(ws, monkeypatch, "dev")
    code, _ = ws.run("answer", "Q-1", "--change", CHG, "--text", "行", "--allow-write", "setup.py")
    as_role(ws, monkeypatch, None)
    assert code == 2 and (ws.root / "aipm.yaml").read_text(encoding="utf-8") == config

    code, out = ws.run("answer", "Q-1", "--change", CHG, "--text", "行", "--allow-write", "setup.py", "--by", "alice")
    assert code == 0, out
    after = load_yaml(ws.root / "aipm.yaml")
    assert after["roles"]["dev"]["write"] == ["@src", "setup.py"]
    assert len((ws.root / "aipm.yaml").read_text(encoding="utf-8").splitlines()) == len(config.splitlines())  # 只动一行，注释都在
    s = ws.status()
    assert s["state"] == "in_progress" and "允许：dev 写 setup.py" in s["questions"][0]["answer"]["text"]
    project = Project(ws.root)
    assert permissions.decide(project, ws.wt("dev"), "dev", CHG, "T-01", target, unit="dev").allowed
    assert not permissions.decide(project, ws.wt("dev"), "dev", CHG, "T-01", ws.wt("dev") / "other.py", unit="dev").allowed


def test_a_question_about_something_else_does_not_offer_to_allow_the_file(started, monkeypatch):
    wants(started)
    assert escalate(started, monkeypatch, "dev", "引导能不能跳过")[0] == 0
    assert question_item(started)["detail"]["allow_write"] == []


def test_reminders_of_a_pause_close_when_the_change_moves_on(started, monkeypatch):
    ws = started
    assert escalate(ws, monkeypatch, "dev")[0] == 0
    first = ws.status()["paused"]["signal"]
    assert reminder(ws, first)["status"] == "new"
    assert answer(ws)[0] == 0
    closed = reminder(ws, first)
    assert closed["status"] == "dismissed" and closed["dismissed"]["by"] == "engine"
    code, out = ws.run("inbox", "--json")
    assert code == 0 and not [i for i in json.loads(out)["items"] if i["type"] == "reminder"]
    # 以前留下来没关的，下一次离开暂停时一起关掉
    path = ws.state / "signals" / f"{first}.yaml"
    closed.pop("dismissed")
    path.write_text(yaml.safe_dump({**closed, "status": "new"}, allow_unicode=True, sort_keys=False), encoding="utf-8")
    assert escalate(ws, monkeypatch, "dev", "另一个问题")[0] == 0
    assert answer(ws, "Q-2")[0] == 0
    assert reminder(ws, first)["status"] == "dismissed"
