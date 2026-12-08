"""服务健康：探测、事故判定、自动回滚后的恢复确认、可用率和恢复用时。"""
from __future__ import annotations

import json

import yaml

from conftest import cached_state
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, dev, started  # noqa: F401
from test_maintain import sig  # noqa: F401
from test_release import log, release

# 探测命令：线上是坏的（.aipm/broken 存在）而且最近一次发布动作不是回滚时，不可用
PROBE = 'test ! -f .aipm/broken || tail -n 1 .aipm/release.log | grep -q rolled-back'


def watch(ws) -> None:
    set_config(ws, '    command: ""                  # 退出码 0 表示可用', f"    command: '{PROBE}'   # 退出码 0 表示可用")


def go_live(ws, cache: bool = False) -> None:
    """走完发布：人确认，然后真的执行发布方案。
    cache：ws 正是 deploying 夹具刚给出的状态时传 True，走完的结果存成快照，别的测试直接复制（之前改过什么的不能传）。"""
    def build():
        watch(ws)
        ws.commit_all("健康探测")
        release(ws)
        assert ws.run("deploy", "run", "--by", "alice")[0] == 0

    cached_state("went-live", ws.root, build) if cache else build()


def check(ws, at: str) -> tuple[int, dict]:
    code, out = ws.run("health", "check", "--at", at, "--json")
    return code, json.loads(out)["checks"][0]


def report(ws) -> dict:
    return json.loads(ws.run("health", "report", "--json")[1])


def break_production(ws, broken: bool = True) -> None:
    marker = ws.root / ".aipm" / "broken"
    marker.write_text("x", encoding="utf-8") if broken else marker.unlink()


def test_probe_needs_a_command(deploying):
    code, out = deploying.run("health", "check")
    assert code != 0 and "monitoring.health.command" in out


def test_one_failed_probe_is_not_an_incident(deploying):
    go_live(deploying, cache=True)
    assert check(deploying, "2026-03-02T00:00:00Z")[0] == 0
    break_production(deploying)
    code, r = check(deploying, "2026-03-02T00:01:00Z")
    assert code == 1 and r["incident"] is None and "连续 1 次" in r["notes"][0]
    assert not list(deploying.state.glob("signals/SIG-*.yaml")) and log(deploying)[-1] != "rolled-back"
    break_production(deploying, False)  # 一次抖动，自己好了
    assert check(deploying, "2026-03-02T00:02:00Z")[0] == 0
    r = report(deploying)
    assert r["incidents"] == [] and r["downtime_seconds"]["unattributed"] == 60 and r["availability_percent"] == 50.0


def test_recent_release_is_rolled_back_and_recovery_is_confirmed(deploying):
    go_live(deploying, cache=True)
    released = deploying.status()["releases"][0]["at"][:10]
    t = lambda clock: f"{released}T{clock}Z"  # 探测发生在发布当天稍后
    assert check(deploying, t("23:50:00"))[0] == 0
    break_production(deploying)
    assert check(deploying, t("23:51:00"))[0] == 1
    code, r = check(deploying, t("23:52:00"))
    said = "\n".join(r["notes"])
    assert f"线上的版本是 {CHG}" in said and f"{CHG} 已回滚" in said and "回滚后服务恢复可用" in said
    assert log(deploying)[-1] == "rolled-back"
    s = deploying.status()
    assert s["releases"][-1]["by"] == "health" and s["releases"][-1]["action"] == "rollback"
    incident = sig(deploying, "SIG-0001")
    assert (incident["type"], incident["source"], incident["change"]) == ("incident", "health", CHG)

    # 事故结束了：下一次探测正常，不会再回滚
    assert check(deploying, t("23:53:00"))[0] == 0 and log(deploying).count("rolled-back") == 1
    r = report(deploying)
    [i] = r["incidents"]
    assert (i["kind"], i["change"], i["rollback"]["ok"]) == ("change", CHG, True)
    assert (i["first_failure_at"], i["detected_at"], i["recovered_at"]) == (t("23:51:00"), t("23:52:00"), t("23:52:00"))
    assert (i["seconds_to_detect"], i["seconds_to_recover"]) == (60, 0) and r["met"]["recovery"] is True
    assert r["downtime_seconds"] == {"change": 60, "infrastructure": 0, "unattributed": 0}


def test_old_release_is_not_blamed_and_not_rolled_back(deploying):
    go_live(deploying, cache=True)
    break_production(deploying)
    check(deploying, "2030-01-01T00:00:00Z")
    code, r = check(deploying, "2030-01-01T00:01:00Z")
    said = "\n".join(r["notes"])
    assert "按基础设施故障记录，不自动回滚" in said and log(deploying)[-1] != "rolled-back"
    assert sig(deploying, "SIG-0001")["change"] is None
    code, r = check(deploying, "2030-01-01T00:02:00Z")  # 事故持续期间不重复报
    assert "还没有恢复" in r["notes"][0] and not (deploying.state / "signals" / "SIG-0002.yaml").exists()
    break_production(deploying, False)
    code, r = check(deploying, "2030-01-01T00:06:00Z")
    assert code == 0 and "服务恢复可用" in r["notes"][0]
    r = report(deploying)
    assert r["incidents"][0]["kind"] == "infrastructure" and r["incidents"][0]["seconds_to_recover"] == 300
    assert r["downtime_seconds"]["infrastructure"] == 360 and r["availability_excluding_infrastructure_percent"] == 100.0
    assert r["met"] == {"availability": True, "recovery": None, "fix": None}  # 基础设施故障单独记录，不算引擎的
    f = r["fixes"]
    assert f["infrastructure"] == ["SIG-0001"] and f["items"][0]["outcome"] == "infrastructure" and f["items"][0]["fix_change"] is None
    assert not (deploying.state / "changes" / "CHG-0002").exists()  # 基础设施故障不发起修复


def test_rollback_that_does_not_restore_service_is_left_open(deploying):
    go_live(deploying, cache=True)
    released = deploying.status()["releases"][0]["at"][:10]
    set_config(deploying, f"    command: '{PROBE}'", "    command: 'test ! -f .aipm/broken'")  # 回滚了也好不了
    break_production(deploying)
    check(deploying, f"{released}T23:51:00Z")
    code, r = check(deploying, f"{released}T23:52:00Z")
    assert code == 1 and "回滚后服务仍不可用" in "\n".join(r["notes"]) and log(deploying)[-1] == "rolled-back"
    code, r = check(deploying, f"{released}T23:53:00Z")
    assert log(deploying).count("rolled-back") == 1  # 不反复回滚
    assert report(deploying)["met"]["recovery"] is False
