"""可配置的检查（审查报告 C7，docs/design/02-engine.md 第 22 节，不变量 7）：构建、静态检查、类型检查、依赖和安全扫描……每项是一个闸门。

每项有自己的编号（Q 加数字）、在哪个阶段的出口运行、失败归谁（配置里必须写，没有默认值）、超时；都经过 checks.run；
出现在流转记录、用时记录、合并请求的描述、aipm check 的输出里；原来的 commands.test 等照旧可用。
"""
from __future__ import annotations

import json
import sys

import pytest

from aipm import forge, gates, history, quality
from aipm.repo import Project
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, dev, started  # noqa: F401
from test_dispatch import merge_round

PY = sys.executable


def configure(ws, *items: dict) -> None:
    set_config(ws, "quality_gates: []", "quality_gates:\n" + "".join(f"  - {json.dumps(i, ensure_ascii=False)}\n" for i in items))


def gate(gid="Q1", command="true", stage="develop", owner="role:dev", **extra) -> dict:
    return {"id": gid, "title": f"检查 {gid}", "command": command, "stage": stage, "owner": owner, **extra}


def test_a_configured_check_is_a_gate_everywhere_gates_show_up(started, monkeypatch):
    """aipm check 的输出、流转记录、用时记录、合并请求的描述里都有它；在 develop 里排在测试之后、独立的代码审查之前。"""
    configure(started, gate("Q1", f"{PY} -c pass"), gate("Q2", "true", stage="deploy", owner="human"))
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    checks = started.check()
    order = list(checks)
    assert checks["Q1"]["status"] == "pass" and "Q2" not in checks  # Q2 在 deploy 的出口
    assert order.index("Q1") > order.index("V9") and order.index("Q1") < order.index("V10")
    assert "[通过] Q1 检查 Q1（可配置的检查）" in started.run("check")[1]
    change = Project(started.root).change(CHG)
    with history.gate_purpose("submit"):
        results = gates.run(change, "develop")
    [row] = [e for e in history.read(Project(started.root)) if e["type"] == "gates"][-1:]
    assert any(r["id"] == "Q1" and r["status"] == "pass" for r in row["results"])
    timings = [json.loads(l) for l in (started.root / ".aipm" / "timings.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(t["kind"] == "gate" and t["gate"] == "Q1" for t in timings)
    assert any(t["kind"] == "check" and t["check"] == "quality" and t["where"] == "Q1" for t in timings)
    _, body = forge.describe(change, "0" * 40, results)
    assert "Q1" in body


def test_it_runs_only_through_the_single_entry_with_the_whitelisted_environment(started, monkeypatch):
    out = started.root / ".aipm" / "q-env.txt"
    configure(started, gate("Q1", f"env > {out}"))
    monkeypatch.setenv("DEPLOY_TOKEN", "secret")
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    assert started.check()["Q1"]["status"] == "pass"
    seen = out.read_text(encoding="utf-8")
    assert "AIPM_SIGNING_KEY" not in seen and "DEPLOY_TOKEN" not in seen and "AIPM_WORKSPACE=" in seen


def test_a_failure_goes_to_its_declared_owner(started, monkeypatch):
    """归 dev 的：退回 dev 返工（返工的种类 quality，说明里带着命令的输出）；其余闸门照常。"""
    configure(started, gate("Q1", "echo 'src/a.ts:3 未使用的变量' && false"))
    started.finish_all_work(monkeypatch)
    result = merge_round(started, review=False)
    assert result["handed_off"] and "已退回 dev 返工" in result["note"]
    s = started.status()
    assert s["rework"]["dev"]["kind"] == "quality" and "未使用的变量" in s["rework"]["dev"]["reasons"][0]
    assert "test" not in s["rework"] and s["tasks"]["T-02"]["status"] == "done"


def test_a_human_owned_failure_pauses_the_change(started, monkeypatch):
    configure(started, gate("Q3", "false", owner="human", title="依赖漏洞扫描"))
    started.finish_all_work(monkeypatch)
    result = merge_round(started, review=False)
    assert result.get("paused") and started.status()["state"] == "blocked" and "Q3" in started.status()["paused"]["gate"]


def test_a_timeout_is_a_failure_not_a_pass(started, monkeypatch):
    configure(started, gate("Q1", "sleep 5", timeout_seconds=1))
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    r = started.check()["Q1"]
    assert r["status"] == "fail" and "超过 1 秒没有结束" in r["messages"][0] and r["owned"] == {"role:dev": r["messages"]}


@pytest.mark.parametrize("item, said", [
    ({"id": "Q1", "command": "true", "stage": "develop"}, "没有默认值"),                                # 没写归属
    ({"id": "Q1", "command": "true", "stage": "develop", "owner": "dev"}, "owner 只能是"),               # 写错了归属
    ({"id": "Q1", "command": "true", "stage": "deploy", "owner": "role:dev"}, "deploy 阶段没有角色 dev"),  # 这个阶段没有这个角色
    ({"id": "V2", "command": "true", "stage": "develop", "owner": "human"}, "编号要写成 Q 加数字"),      # 冒充引擎自己的闸门
    ({"id": "Q1", "command": "", "stage": "develop", "owner": "human"}, "没有写命令"),
    ({"id": "Q1", "command": "true", "stage": "maintain", "owner": "human"}, "stage 只能是"),
    ({"id": "Q1", "command": "true", "stage": "develop", "owner": "human", "timeout_seconds": 0}, "timeout_seconds 要是正数"),
])
def test_a_misconfigured_check_fails_in_every_stage_and_goes_to_a_human(started, monkeypatch, item, said):
    configure(started, item)
    r = next(c for c in started.check().values() if c["id"].startswith("Q"))
    assert r["status"] == "fail" and said in r["messages"][0] and set(r["owned"]) == {"human"}
    assert any(c["id"].startswith("Q") and c["status"] == "fail" for c in started.check("deploy").values())


def test_duplicate_ids_are_a_configuration_error(started):
    configure(started, gate("Q1"), gate("Q1"))
    items = quality.items(Project(started.root))
    assert items[0]["problem"] is None and "重复" in items[1]["problem"]


def test_a_deploy_stage_check_runs_at_the_deploy_exit(deploying):
    configure(deploying, gate("Q4", "false", stage="deploy", owner="human"))
    r = deploying.check()["Q4"]
    assert r["status"] == "fail" and r["owned"] == {"human": r["messages"]}
    assert deploying.run("submit")[0] == 1


def test_without_configured_checks_nothing_changes(started, monkeypatch):
    """原来的 commands.test 照旧：没有配置 quality_gates 时没有 Q 开头的闸门，测试命令照旧是 V2。"""
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    checks = started.check()
    assert not [k for k in checks if k.startswith("Q")] and checks["V2"]["status"] == "pass"
