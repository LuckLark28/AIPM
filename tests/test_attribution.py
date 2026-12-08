"""归因和回滚的规则写进配置，判不准时不乱回滚（审查报告 E5，02-engine.md 25.2，不变量 2）；
成功标准的跟踪覆盖所有通道（审查报告 D2，25.3，不变量 3）。

线上用 .aipm/live 和 .aipm/history 模拟一个版本栈：发布把被确认的提交压上去，回滚弹出一个。两个 hotfix 先后上线：
CHG-0001 带着线上才暴露的问题，CHG-0002 是之后无关的发布。探测：CHG-0001 的提交还在栈里（线上或之下）就不可用。
"""
from __future__ import annotations

import json

import pytest
import yaml

from aipm.repo import Project
from test_deploy import set_config, write_release_plan  # noqa: F401
from test_develop import CHG, DevWorkspace, commit_file, git
from test_incident import SCRIPTS as STACK
from conftest import PLAN_BODY, TRACE_REST, cached_state
from test_lanes import HOTFIX, LITE_BODY, MINOR_REST, INVARIANT_AC, hotfix, minor  # noqa: F401
from test_release import fail

SECOND = "CHG-0002"
PROBE = """bad=$(cat .aipm/bad)
test -f .aipm/broken || exit 0
if grep -qx "$bad" .aipm/live .aipm/history 2>/dev/null; then echo 线上报错 >&2; exit 1; fi
"""


def runs(ws, what: str) -> int:
    path = ws.root / ".aipm" / "runs.log"
    return path.read_text(encoding="utf-8").split().count(what) if path.is_file() else 0


def ship(ws, monkeypatch) -> str:
    """hotfix 走到发布：栈式的发布和回滚脚本（每次执行在 runs.log 里记一笔），人确认，执行发布。返回发布的提交。"""
    ws.commit_all("hotfix 文档")
    assert ws.run("develop", "start", "--change", ws.change)[0] == 0
    commit_file(ws.wt("dev"), "src/orders/page.ts", "T-01 修复分页")
    commit_file(ws.wt("test"), "tests/unit/orders/page.test.ts", "T-02 回归测试")
    for role, task in (("dev", "T-01"), ("test", "T-02")):
        ws.as_role(monkeypatch, role)
        monkeypatch.setenv("AIPM_CHANGE", ws.change)
        assert ws.run("task", "done", task)[0] == 0
    ws.as_role(monkeypatch, None)
    assert ws.run("develop", "merge", "--change", ws.change)[0] == 0
    ws.review_pass("code")
    assert ws.run("submit", "--change", ws.change)[0] == 0
    write_release_plan(ws, ws.change)
    for name, body in STACK.items():
        marker = {"deploy.sh": "deploy", "rollback.sh": "rollback"}.get(name)
        extra = f' && echo {marker} >> "$AIPM_PROJECT_ROOT/.aipm/runs.log"' if marker else ""
        (ws.work / "scripts" / "release" / name).write_text("#!/bin/sh\n" + body.rstrip("\n") + extra + "\n", encoding="utf-8")
    ws.commit_all("发布方案和栈式的发布脚本")
    assert ws.run("submit", "--change", ws.change)[0] == 0
    code, out = ws.run("approve", "--change", ws.change, "--by", "alice")
    assert code == 0, out
    code, out = ws.run("deploy", "run", "--change", ws.change, "--by", "alice")
    assert code == 0, out
    return ws.status()["releases"][0]["commit"]


@pytest.fixture
def two_releases(hotfix, monkeypatch):
    """CHG-0001（带问题）和之后的 CHG-0002（无关）都在线上，探测配好，CHG-0001 的问题在线上暴露。"""
    def build():
        first = ship(hotfix, monkeypatch)
        assert hotfix.run(*HOTFIX)[0] == 0
        second = DevWorkspace(hotfix.root, hotfix.capsys, SECOND)
        ship(second, monkeypatch)
        (hotfix.root / ".aipm" / "probe.sh").write_text(PROBE, encoding="utf-8")
        (hotfix.root / ".aipm" / "bad").write_text(first + "\n", encoding="utf-8")
        set_config(hotfix, '    command: ""                  # 退出码 0 表示可用', "    command: 'sh .aipm/probe.sh'   # 退出码 0 表示可用")
        (hotfix.root / ".aipm" / "broken").write_text("x", encoding="utf-8")

    cached_state("two-releases", hotfix.root, build)
    return hotfix


def incident(ws) -> dict:
    assert ws.run("health", "check")[0] == 1
    code, out = ws.run("health", "check", "--json")
    return json.loads(out)["checks"][0]


def followup(ws, sig: str = "SIG-0003") -> dict:
    """SIG-0001、SIG-0002 是两次 hotfix 上线时起草复盘的信号。"""
    return json.loads((ws.state / "health" / "followups" / f"{sig}.json").read_text(encoding="utf-8"))


def status_of(ws, cid: str) -> dict:
    return yaml.safe_load((ws.state / "changes" / cid / "status.yaml").read_text(encoding="utf-8"))


def test_newest_first_until_recovered_and_the_fix_goes_to_the_one_that_recovered(two_releases):
    ws = two_releases
    r = incident(ws)
    said = "\n".join(r["notes"])
    assert f"线上的版本是 {SECOND}" in said  # 先算在最新的那次发布头上
    assert f"回滚 {SECOND} 之后服务仍不可用" in said and f"接着回滚更早的发布 {CHG}" in said, said
    assert "回滚后服务恢复可用" in said
    assert runs(ws, "rollback") == 2  # 恰好两次：恢复了就停
    rec = followup(ws)
    assert [(a["change"], a["ok"], a["recovered"]) for a in rec["attempts"]] == [(SECOND, True, False), (CHG, True, True)]
    # 事故和修复算在“回滚它之后恢复了”的那一次头上
    assert (rec["change"], rec["commit"]) == (CHG, status_of(ws, CHG)["releases"][0]["commit"])
    fix = rec["fix_change"]
    assert fix and status_of(ws, fix)["incident"]["responsible"]["change"] == CHG
    # 之前回滚掉的那一次：不是原因（或不只是它），暂停交给人决定是否重新发布
    s2 = status_of(ws, SECOND)
    assert (s2["stage"], s2["state"]) == ("deploy", "blocked") and "可能不是它引起的" in s2["blocked_reason"]
    # 5 分钟的目标：按第一次回滚算、按恢复算，都报告
    rep = json.loads(ws.run("health", "report", "--json")[1])
    [i] = rep["incidents"]
    assert i["seconds_to_first_rollback"] is not None and i["seconds_to_recover"] is not None
    assert i["rollbacks"] == 2 and rep["first_rollback"]["met"] in (True, False) and rep["met"]["recovery"] in (True, False)
    text = ws.run("health", "report")[1]
    assert "到第一次回滚做完" in text and "发现到恢复" in text
    assert ws.run("verify")[0] == 0


def test_max_rollbacks_stops_and_hands_over(two_releases):
    ws = two_releases
    set_config(ws, "    max_rollbacks: 2", "    max_rollbacks: 1")
    r = incident(ws)
    said = "\n".join(r["notes"])
    assert runs(ws, "rollback") == 1 and "可能不是这次发布引起的" in said, said
    rec = followup(ws)
    assert (rec["outcome"], rec["cause"]) == ("handed_to_human", "not_recovered") and "max_rollbacks" in rec["reason"]
    assert status_of(ws, CHG)["state"] == "done"  # 更早的那次没有动
    assert rec["fix_change"] is None


@pytest.mark.tampers_state
def test_an_older_release_outside_the_window_is_not_rolled_back(two_releases):
    """第二个嫌疑超出归因窗口：不回滚它，按“可能不是发布引起的”交给人。（把 CHG-0001 的发布时间改早，模拟几天前的发布）"""
    ws = two_releases
    path = ws.state / "changes" / CHG / "status.yaml"
    s = yaml.safe_load(path.read_text(encoding="utf-8"))
    for item in s["releases"]:
        item["at"] = "2020-01-01T00:00:00Z"
    path.write_text(yaml.safe_dump(s, allow_unicode=True, sort_keys=False), encoding="utf-8")
    r = incident(ws)
    said = "\n".join(r["notes"])
    assert runs(ws, "rollback") == 1 and "已经超过 24 小时" in said, said
    rec = followup(ws)
    assert (rec["outcome"], rec["cause"]) == ("handed_to_human", "not_recovered") and "超过" in rec["reason"]


@pytest.mark.tampers_state
def test_a_release_without_a_confirmed_rollback_plan_is_not_rolled_back(two_releases):
    """只回滚有被确认过的回滚方案的发布：线上那次的发布确认被作废了，不回滚，交给人。"""
    ws = two_releases
    path = ws.state / "changes" / SECOND / "status.yaml"
    s = yaml.safe_load(path.read_text(encoding="utf-8"))
    last = s["approvals"][-1]
    s["approvals"].append({**{k: last[k] for k in ("stage", "artifact", "sha256", "commit") if k in last},
                           "decision": "superseded", "by": "engine", "at": last["at"], "comment": "作废", "via": "engine"})
    path.write_text(yaml.safe_dump(s, allow_unicode=True, sort_keys=False), encoding="utf-8")
    r = incident(ws)
    assert runs(ws, "rollback") == 0, r["notes"]
    rec = followup(ws)
    assert (rec["outcome"], rec["cause"]) == ("handed_to_human", "no_rollback_plan") and "回滚方案" in rec["reason"]


def test_attribution_config_is_validated(two_releases):
    ws = two_releases
    set_config(ws, "    max_rollbacks: 2", "    max_rollbacks: 0")
    code, out = ws.run("health", "check")
    assert code == 2 and "monitoring.attribution" in out


# ---------- D2：没有 maintain 阶段的通道，发布之后同样跟踪成功标准 ----------

MEASURABLE = [{"id": "SC-1", "statement": "注册后始终进入引导第一步", "measurable": True,
               "metric": {"name": "d7_retention", "target": ">= 0.35", "window_days": 7}}]
MONITORS = TRACE_REST["monitors"]  # M-1：SC-1，目标 >= 0.35，事故阈值 < 0.20


@pytest.fixture
def minor_live(minor, monkeypatch):
    """minor 通道的变更发布上线（发布命令成功即完成），追溯链里登记了监控项。"""
    ws = minor

    def build():
        set_config(ws, 'command: ""                # 例如 "scripts/metric.sh {query}"', 'command: "cat metrics/{query}"')
        lite = LITE_BODY.replace("- 是否可度量：否\n- 原因：以对应的测试通过为准",
                                 "- 是否可度量：是\n- 指标：d7_retention\n- 目标：≥ 35%\n- 观察窗口：7 天")
        ws.write_body("intent.md", lite)
        ws.write_trace(success_criteria=MEASURABLE)
        code, out = ws.run("submit")
        assert code == 0 and ws.status()["state"] == "awaiting_approval", out  # minor 在 plan 由人批准需求
        assert ws.run("approve", "--by", "alice")[0] == 0 and ws.status()["stage"] == "architect"
        ws.write_body("tech-plan.md", PLAN_BODY)  # 带监控项 M-1 的那一节
        ws.write_trace(acceptance_criteria=INVARIANT_AC, **MINOR_REST, monitors=MONITORS)
        ws.review_clean()
        ws.commit_all("方案")
        code, out = ws.run("submit")
        assert code == 0 and ws.status()["stage"] == "develop", out  # 技术方案不等人
        assert ws.run("develop", "start")[0] == 0
        ws.finish_all_work(monkeypatch)
        assert ws.run("develop", "merge")[0] == 0
        ws.review_pass("code")
        assert ws.run("submit")[0] == 0
        write_release_plan(ws)
        ws.commit_all("发布方案")
        assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
        code, out = ws.run("deploy", "run", "--by", "alice")
        assert code == 0, out
        assert ws.status()["state"] == "done" and "maintain" not in ws.status()["lane"]
        (ws.root / "metrics").mkdir()

    cached_state("minor-live", ws.root, build)
    return ws


def value(ws, v: float) -> None:
    (ws.root / "metrics" / "d7_retention").write_text(f"{v}\n", encoding="utf-8")


def released_day(ws) -> str:
    return ws.status()["releases"][0]["at"][:10]


def test_a_minor_change_is_watched_after_release_and_a_breach_is_rolled_back_and_fixed(minor_live):
    ws = minor_live
    day = released_day(ws)
    value(ws, 0.4)
    code, out = ws.run("monitor", "run", "--at", f"{day}T23:00:00Z", "--json")
    [r] = json.loads(out)["reports"]
    assert code == 0 and r["after_done"] and r["monitors"][0]["met"] is True and ws.status()["state"] == "done"
    value(ws, 0.1)  # 突破事故阈值：和带 maintain 的通道一样判定事故、回滚、建修复
    code, out = ws.run("monitor", "run", "--at", f"{day}T23:30:00Z")
    assert code == 1 and f"{CHG} 已回滚" in out and "已建立修复变更" in out, out
    s = ws.status()
    assert (s["stage"], s["state"]) == ("deploy", "blocked")
    rec = json.loads(next((ws.state / "health" / "followups").glob("SIG-*.json")).read_text(encoding="utf-8"))
    assert (rec["source"], rec["change"], rec["outcome"]) == ("monitor", CHG, "pending") and rec["fix_change"]


def test_after_the_window_the_conclusion_is_recorded_and_the_change_stays_done(minor_live):
    ws = minor_live
    day = released_day(ws)
    value(ws, 0.3)  # 没达标，也没到事故阈值
    assert ws.run("monitor", "run", "--at", f"{day}T23:00:00Z")[0] == 0
    code, out = ws.run("monitor", "run", "--at", "2099-01-01T00:00:00Z", "--json")
    [r] = json.loads(out)["reports"]
    assert r["closed"] and r["outcome"] == {"SC-1": "not_met"}
    s = ws.status()
    assert s["state"] == "done" and s["outcome"]["criteria"] == {"SC-1": "not_met"}  # “已完成”的含义不变
    signal = yaml.safe_load((ws.state / "signals" / f"{r['signals'][0]}.yaml").read_text(encoding="utf-8"))
    assert signal["type"] == "metrics" and "未达成功标准 SC-1" in signal["summary"]
    # 有了结论之后不再跟踪
    assert ws.run("monitor", "run", "--at", "2099-01-02T00:00:00Z")[1].strip() == "没有处于 maintain 阶段的变更。"


def test_old_done_changes_are_not_back_checked_after_an_upgrade(minor_live):
    """升级之前就完成、观察期早就过了、从来没被检查过的变更：不补查，不会突然生成一批“没达成”的信号。"""
    ws = minor_live
    value(ws, 0.1)
    code, out = ws.run("monitor", "run", "--at", "2099-01-01T00:00:00Z")
    assert out.strip() == "没有处于 maintain 阶段的变更。" and not list((ws.state / "signals").glob("SIG-*.yaml"))
