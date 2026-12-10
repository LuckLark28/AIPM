"""信号、候选池、线上监控，以及 hotfix 的复盘义务。"""
from __future__ import annotations

import json

import pytest
import yaml

from aipm import cli, maintain

from conftest import cached_state
from test_deploy import deploying, set_config, write_release_plan  # noqa: F401
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_lanes import HOTFIX, hotfix, repo  # noqa: F401

RELEASED = "2026-03-01T00:00:00Z"


def sig(ws, sid: str) -> dict:
    return yaml.safe_load((ws.state / "signals" / f"{sid}.yaml").read_text(encoding="utf-8"))


def cand(ws, cid: str) -> dict:
    return yaml.safe_load((ws.state / "candidates" / f"{cid}.yaml").read_text(encoding="utf-8"))


def ingest(ws, summary: str, type: str = "feedback", severity: str = "medium") -> str:
    code, out = ws.run("signal", "ingest", "--type", type, "--summary", summary, "--source", "support", "--severity", severity, "--json")
    assert code == 0, out
    return json.loads(out)["id"]


def new_candidate(ws, *signals: str, title: str = "引导流程太长", extra=()) -> tuple[int, str]:
    args = ["candidate", "new", "--title", title, "--problem", "多位用户反馈引导步骤太多", "--proposal", "缩短到两步", "--by", "alice"]
    for s in signals:
        args += ["--signal", s]
    return ws.run(*args, *extra)


# ---------- 信号和候选 ----------

def test_signals_are_recorded_and_listed(ws):
    a = ingest(ws, "引导第三步看不懂")
    b = ingest(ws, "支付页面加载慢", type="ticket", severity="high")
    assert (a, b) == ("SIG-0001", "SIG-0002")
    assert sig(ws, b) == {**sig(ws, b), "type": "ticket", "severity": "high", "status": "new", "candidate": None, "source": "support"}
    out = ws.run("signal", "list")[1]
    assert "SIG-0001" in out and "SIG-0002" in out
    assert ws.run("signal", "dismiss", a, "--reason", "重复反馈", "--by", "alice")[0] == 0
    assert sig(ws, a)["status"] == "dismissed" and sig(ws, a)["dismissed"]["reason"] == "重复反馈"
    assert "SIG-0001" not in ws.run("signal", "list")[1] and "SIG-0001" in ws.run("signal", "list", "--all")[1]
    assert ws.run("signal", "ingest", "--type", "feedback", "--summary", "x", "--source", "s", "--change", "CHG-0099")[0] == 2


def test_candidate_groups_signals_and_scores_deterministically(ws):
    a, b = ingest(ws, "引导第三步看不懂"), ingest(ws, "引导太长了")
    assert "至少一条信号" in new_candidate(ws)[1]
    code, out = new_candidate(ws, a, b, extra=("--users-affected", "most", "--severity", "high", "--confidence", "medium"))
    assert code == 0, out
    c = cand(ws, "CAND-0001")
    assert c["priority"] == {"score": 68, "users_affected": "most", "severity": "high", "confidence": "medium"}  # 3×3×0.75×10
    assert [s["signal"] for s in c["sources"]] == [a, b] and c["status"] == "pending"
    assert sig(ws, a)["status"] == "triaged" and sig(ws, a)["candidate"] == "CAND-0001"
    # 同一条信号不能再建一个候选
    code, out = new_candidate(ws, a)
    assert code == 2 and "已经归入 CAND-0001" in out and "aipm candidate merge" in out
    assert ws.run("signal", "list")[1].strip() == "没有未处理的信号。"


def test_candidates_are_listed_by_priority_and_can_be_merged(ws):
    a, b, c = ingest(ws, "引导太长"), ingest(ws, "支付慢"), ingest(ws, "引导第三步看不懂")
    new_candidate(ws, a, title="缩短引导", extra=("--users-affected", "few", "--severity", "low"))
    new_candidate(ws, b, title="支付提速", extra=("--users-affected", "most", "--severity", "high", "--confidence", "high"))
    new_candidate(ws, c, title="引导文案", extra=("--users-affected", "some", "--severity", "medium"))
    order = [line.split()[0] for line in ws.run("candidate", "list")[1].strip().splitlines()]
    assert order == ["CAND-0002", "CAND-0003", "CAND-0001"]

    code, out = ws.run("candidate", "merge", "CAND-0001", "CAND-0003", "--by", "alice")
    assert code == 0, out
    kept, absorbed = cand(ws, "CAND-0001"), cand(ws, "CAND-0003")
    assert [s["signal"] for s in kept["sources"]] == [a, c] and kept["related"]["candidates"] == ["CAND-0003"]
    assert kept["priority"]["users_affected"] == "some" and kept["priority"]["score"] == 30  # 取两者里更高的评估
    assert absorbed["status"] == "merged" and sig(ws, c)["candidate"] == "CAND-0001"
    assert ws.run("candidate", "merge", "CAND-0001", "CAND-0003", "--by", "alice")[0] == 2


def test_approving_a_candidate_starts_a_change_and_closes_the_loop(ws):
    """批准的是候选的需求文档（第 28 节）：建变更、放进起草好的文档、批准需求一次做完，进入 design。"""
    from test_candidate_docs import draft_candidate
    a = ingest(ws, "引导太长", type="metrics")
    new_candidate(ws, a, extra=("--lane", "feature"))
    assert draft_candidate(ws, "CAND-0001")[0] == 0
    code, out = ws.run("candidate", "approve", "CAND-0001", "--by", "alice")
    assert code == 0 and "CAND-0001：已批准" in out and "CHG-0002" in out
    c = cand(ws, "CAND-0001")
    assert c["status"] == "approved" and c["decision"]["change_id"] == "CHG-0002"
    status = yaml.safe_load((ws.state / "changes" / "CHG-0002" / "status.yaml").read_text(encoding="utf-8"))
    assert status["origin"] == {"type": "metrics", "refs": [a]} and (status["stage"], status["lane"]) == ("design", "feature")
    intent = (ws.root / "changes" / "CHG-0002" / "intent.md").read_text(encoding="utf-8")
    assert "origin: metrics" in intent and "首周留存" in intent and "origin_refs: [SIG-0001]" in intent
    code, out = ws.run("candidate", "approve", "CAND-0001", "--by", "alice")
    assert code == 1 and "状态是 approved" in out


def test_rejection_needs_a_reason_and_is_shown_to_the_triager(ws):
    a, b = ingest(ws, "引导太长"), ingest(ws, "引导还是太长")
    new_candidate(ws, a)
    assert ws.run("candidate", "reject", "CAND-0001", "--reason", "引导长度是有意设计的", "--by", "alice")[0] == 0
    assert cand(ws, "CAND-0001")["decision"]["reason"] == "引导长度是有意设计的"
    brief = ws.run("candidate", "brief")[1]
    assert "SIG-0002" in brief and "CAND-0001  引导流程太长  否决理由：引导长度是有意设计的" in brief and "CHG-0001" in brief
    # 新候选可以注明相似的问题被否决过，审批的人能看到
    code, out = new_candidate(ws, b, extra=("--previously-rejected", "CAND-0001"))
    assert code == 0, out
    assert "相似的候选曾被否决：CAND-0001" in ws.run("candidate", "show", "CAND-0002")[1]
    assert "没有被否决过" in new_candidate(ws, ingest(ws, "x"), extra=("--previously-rejected", "CAND-0002"))[1]


def test_only_humans_decide_and_only_triager_or_humans_curate(ws, monkeypatch):
    a = ingest(ws, "引导太长")
    monkeypatch.setenv("AIPM_ROLE", "dev")
    assert "triager 或人" in new_candidate(ws, a)[1]
    monkeypatch.setenv("AIPM_ROLE", "triager")
    assert new_candidate(ws, a)[0] == 0
    assert cand(ws, "CAND-0001")["created_by"] == "triager"
    assert "只能由人" in ws.run("candidate", "approve", "CAND-0001")[1]
    assert "只能由人" in ws.run("candidate", "reject", "CAND-0001", "--reason", "x")[1]
    b = ingest(ws, "事故", type="incident")
    assert "只能由人忽略" in ws.run("signal", "dismiss", b, "--reason", "x")[1]


def test_signal_and_candidate_files_are_engine_only(ws, monkeypatch):
    monkeypatch.setenv("AIPM_ROLE", "triager")
    for rel in ("signals/SIG-0001.yaml", "candidates/CAND-0001.yaml"):
        code, out = ws.run("guard", "write", "--path", str(ws.root / rel))
        assert code == 2 and "只由引擎写" in out and "aipm candidate new" in out


# ---------- 监控 ----------

@pytest.fixture
def live(deploying):
    """已发布、处于 maintain 阶段的变更。指标来源是一个文件，方便改数。"""
    def build():
        set_config(deploying, 'command: ""                # 例如 "scripts/metric.sh {query}"', 'command: "cat metrics/{query}"')
        deploying.commit_all("指标来源")
        assert deploying.run("submit")[0] == 0 and deploying.run("approve", "--by", "alice")[0] == 0
        assert (deploying.status()["stage"], deploying.status()["state"]) == ("deploy", "awaiting_release")  # 确认不等于已发布
        assert deploying.run("deploy", "run", "--by", "alice")[0] == 0
        assert deploying.status()["stage"] == "maintain"
        status_file = deploying.state_dir / "status.yaml"  # 把发布时间固定下来，方便算观察期（从发布命令成功的时间算）
        status = yaml.safe_load(status_file.read_text(encoding="utf-8"))
        for r in status["releases"]:
            r["at"] = RELEASED
        status_file.write_text(yaml.safe_dump(status, allow_unicode=True, sort_keys=False), encoding="utf-8")
        (deploying.root / "metrics").mkdir()

    cached_state("live", deploying.root, build)
    return deploying


def metric(ws, value) -> None:
    (ws.root / "metrics" / "d7_retention").write_text(f"{value}\n", encoding="utf-8")


def monitor(ws, at: str) -> tuple[int, dict]:
    code, out = ws.run("monitor", "run", "--at", at, "--json")
    return code, json.loads(out)["reports"][0]


def test_monitor_reports_during_the_window_without_concluding(live):
    metric(live, 0.31)
    code, r = monitor(live, "2026-03-10T00:00:00Z")
    assert code == 0 and r["closed"] is False and r["window_ends_at"] == "2026-03-31T00:00:00Z"
    assert r["monitors"] == [{"id": "M-1", "measures": "SC-1", "value": 0.31, "target": ">= 0.35", "met": False, "breach": False}]
    assert r["signals"] == [] and live.status()["state"] == "in_progress"
    assert "未达标" in live.run("monitor", "run", "--at", "2026-03-10T00:00:00Z")[1]
    report = yaml.safe_load((live.state / "signals" / "reports" / f"{CHG}.yaml").read_text(encoding="utf-8"))
    assert report["monitors"][0]["value"] == 0.31
    assert "由 aipm monitor run" in live.run("submit")[1]


def test_unmet_criterion_at_window_end_becomes_a_signal(live):
    metric(live, 0.31)
    code, r = monitor(live, "2026-03-31T00:00:00Z")
    assert r["closed"] and r["outcome"] == {"SC-1": "not_met"}
    s = live.status()
    assert s["state"] == "done" and s["outcome"]["evaluated_at"] == "2026-03-31T00:00:00Z"
    assert s["outcome"]["criteria"] == {"SC-1": "not_met"}
    signal = sig(live, r["signals"][0])
    assert signal["type"] == "metrics" and signal["change"] == CHG
    assert "未达成功标准 SC-1" in signal["summary"] and "当前 0.31，目标 >= 0.35" in signal["summary"]
    # 关闭之后不再监控；这条信号进入候选池，循环闭合
    assert live.run("monitor", "run", "--at", "2026-04-02T00:00:00Z")[1].strip() == "没有处于 maintain 阶段的变更。"
    assert new_candidate(live, signal["id"], title="留存没有达标", extra=("--related-change", CHG))[0] == 0
    from test_candidate_docs import draft_candidate
    assert draft_candidate(live, "CAND-0001")[0] == 0
    code, out = live.run("candidate", "approve", "CAND-0001", "--by", "alice")
    assert code == 0 and "CHG-0002" in out


def test_met_criterion_closes_the_change_quietly(live):
    metric(live, 0.4)
    code, r = monitor(live, "2026-04-05T00:00:00Z")
    assert code == 0 and r["outcome"] == {"SC-1": "met"} and r["signals"] == []
    assert not (live.state / "signals" / "SIG-0001.yaml").exists()


def test_slo_breach_raises_one_incident_and_runs_the_hook(live):
    set_config(live, 'on_incident: ""', 'on_incident: "echo $AIPM_INCIDENT_SIGNALS >> incidents.log"')
    set_config(live, "auto_rollback: true", "auto_rollback: false")
    metric(live, 0.15)
    code, r = monitor(live, "2026-03-05T00:00:00Z")
    assert code == 1 and r["incidents"] == ["SIG-0001"] and r["monitors"][0]["breach"] is True
    s = sig(live, "SIG-0001")
    assert (s["type"], s["severity"], s["monitor"]) == ("incident", "high", "M-1") and "阈值 < 0.20" in s["summary"]
    assert "aipm rollback run" in live.run("monitor", "run", "--at", "2026-03-05T01:00:00Z")[1]
    # 同一个事故持续期间不重复报，处置脚本也只触发一次
    assert sorted(p.name for p in (live.state / "signals").glob("SIG-*.yaml")) == ["SIG-0001.yaml"]
    assert (live.root / "incidents.log").read_text(encoding="utf-8").split() == ["SIG-0001"]


def test_monitor_does_not_conclude_when_metrics_are_unavailable(live):
    code, r = monitor(live, "2026-04-05T00:00:00Z")  # 指标文件不存在
    assert code == 1 and r["closed"] is False and "取数失败" in r["errors"][0]
    assert live.status()["state"] == "in_progress"
    (live.root / "metrics" / "d7_retention").write_text("不是数字\n", encoding="utf-8")
    assert "不是一个数" in monitor(live, "2026-04-05T00:00:00Z")[1]["errors"][0]
    set_config(live, 'command: "cat metrics/{query}"', 'command: ""')
    assert "没有配置 analytics 的 command" in monitor(live, "2026-04-05T00:00:00Z")[1]["errors"][0]


@pytest.mark.parametrize("value, expr, expected", [(0.35, ">= 0.35", True), (0.34, ">= 0.35", False), (0.2, "< 0.20", False),
                                                    (5, "> 3", True), (3, "<=3", True), (-1, "== -1", True)])
def test_compare(value, expr, expected):
    assert maintain.compare(value, expr) is expected


# ---------- hotfix：事故发起，发布后复盘 ----------

def release_hotfix(ws, monkeypatch) -> None:
    ws.commit_all("hotfix 文档")
    assert ws.run("develop", "start")[0] == 0
    commit_file(ws.wt("dev"), "src/orders/page.ts", "T-01 修复分页")
    commit_file(ws.wt("test"), "tests/unit/orders/page.test.ts", "T-02 回归测试")
    for role, task in (("dev", "T-01"), ("test", "T-02")):
        ws.as_role(monkeypatch, role)
        assert ws.run("task", "done", task)[0] == 0
    ws.as_role(monkeypatch, None)
    assert ws.run("develop", "merge")[0] == 0
    ws.review_pass("code")  # develop 出口的独立代码审查（审查报告 C1）
    assert ws.run("submit")[0] == 0
    write_release_plan(ws)
    ws.commit_all("状态和发布方案")
    assert ws.run("submit")[0] == 0


def test_hotfix_release_opens_a_postmortem_with_a_deadline(hotfix, monkeypatch):
    release_hotfix(hotfix, monkeypatch)
    code, out = hotfix.run("approve", "--by", "alice")
    assert code == 0 and "复盘" not in out  # 确认发布不等于已发布：复盘在上线之后起草
    assert (hotfix.status()["stage"], hotfix.status()["state"]) == ("deploy", "awaiting_release")
    code, out = hotfix.run("deploy", "run", "--by", "alice")
    assert code == 0 and "已起草复盘 CAND-0001" in out
    assert hotfix.status()["state"] == "done"  # hotfix 没有 maintain 阶段：发布命令成功后才完成
    c = cand(hotfix, "CAND-0001")
    assert c["title"] == "复盘：订单列表重复返回一条" and c["due_at"] and c["sources"][0]["type"] == "postmortem"
    assert c["related"]["changes"] == [CHG] and "SIG-9" in c["problem"]

    # 时限之内还能开 hotfix
    assert maintain.overdue_postmortems(maintain.Project(hotfix.root)) == []
    later = "2099-01-01T00:00:00Z"
    assert [x["id"] for x in maintain.overdue_postmortems(maintain.Project(hotfix.root), later)] == ["CAND-0001"]


def test_overdue_postmortem_freezes_new_hotfixes_until_handled(hotfix, monkeypatch):
    release_hotfix(hotfix, monkeypatch)
    assert hotfix.run("approve", "--by", "alice")[0] == 0 and hotfix.run("deploy", "run", "--by", "alice")[0] == 0
    path = hotfix.state / "candidates" / "CAND-0001.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace(cand(hotfix, "CAND-0001")["due_at"], "2020-01-01T00:00:00Z"), encoding="utf-8")

    code, out = hotfix.run(*HOTFIX)
    assert code == 2 and "复盘超过时限" in out and "CAND-0001" in out
    assert hotfix.run("new", "--title", "普通需求", "--by", "alice")[0] == 0  # 其他通道不受影响
    # 处理复盘之后解除：planner 在引擎的初稿上补全，人批准它的需求文档（第 28 节）
    from test_candidate_docs import LITE_CONFIRMED, draft_candidate
    from test_lanes import LITE_SC
    assert draft_candidate(hotfix, "CAND-0001", LITE_CONFIRMED, LITE_SC, lane="minor")[0] == 0
    assert hotfix.run("candidate", "approve", "CAND-0001", "--by", "alice")[0] == 0
    created = cand(hotfix, "CAND-0001")["decision"]["change_id"]
    status = yaml.safe_load((hotfix.state / "changes" / created / "status.yaml").read_text(encoding="utf-8"))
    assert status["origin"]["type"] == "postmortem" and status["lane"] == "minor" and status["title"] == "订单列表重复返回一条"
    assert hotfix.run(*HOTFIX)[0] == 0


def test_hotfix_started_from_an_incident_marks_the_signal_handled(tmp_path, monkeypatch, capsys):
    from test_develop import DevWorkspace

    repo(tmp_path, monkeypatch)
    ws = DevWorkspace(tmp_path, capsys)
    sid = ingest(ws, "订单接口 500", type="incident", severity="high")
    args = [a if a != "SIG-9" else sid for a in HOTFIX]
    assert ws.run(*args)[0] == 0
    s = sig(ws, sid)
    assert (s["status"], s["change"]) == ("triaged", "CHG-0001")
