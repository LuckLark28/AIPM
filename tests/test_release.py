"""发布方案、发布和回滚、回滚失败后的紧急处理，以及不可度量成功标准的人工评估。"""
from __future__ import annotations

import json

import pytest
import yaml

from aipm.release import script_path
from conftest import TRACE_SC
from test_deploy import PLAN, deploying, set_config, write_release_plan  # noqa: F401
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_maintain import RELEASED, cand, live, metric, monitor, sig  # noqa: F401


def log(ws) -> list[str]:
    path = ws.root / ".aipm" / "release.log"
    return path.read_text(encoding="utf-8").split() if path.is_file() else []


def fail(ws, what: str, on: bool = True) -> None:
    marker = ws.root / ".aipm" / f"fail-{what}"
    marker.write_text("x", encoding="utf-8") if on else marker.unlink()


def release(ws) -> None:
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0


def r5(ws) -> str:
    return "\n".join(ws.check("deploy")["R5"]["messages"])


# ---------- 发布方案是 deploy 的必要条件 ----------

def test_deploy_stage_starts_with_an_empty_plan_that_blocks_release(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    started.review_pass("code")  # develop 出口的独立代码审查（审查报告 C1）
    code, out = started.run("submit")
    assert code == 0 and "已创建 deploy-plan.yaml" in out
    assert "deploy/steps" in r5(started) or "不能为空" in r5(started)  # 模板没填
    assert started.run("submit")[0] == 1


def test_plan_must_reference_committed_scripts_and_have_rollback(deploying):
    assert deploying.check()["R5"]["status"] == "pass"

    write_release_plan(deploying, rollback={"command": "", "steps": ["切回"], "data_loss": "无"})
    assert "回滚命令不能为空" in r5(deploying)
    write_release_plan(deploying, rollback={"command": "scripts/release/undo.sh", "steps": ["切回"], "data_loss": "无"})
    assert "回滚命令引用的脚本不存在：scripts/release/undo.sh" in r5(deploying)
    write_release_plan(deploying, rollback={"command": "scripts/release/rollback.sh", "steps": [], "data_loss": "无"})
    assert "回滚方案没有写步骤说明" in r5(deploying)

    write_release_plan(deploying)
    (deploying.work / "scripts/release/rollback.sh").write_text("#!/bin/sh\necho 改过但没提交\n", encoding="utf-8")
    assert "回滚脚本还没有提交：scripts/release/rollback.sh" in r5(deploying)
    git(deploying.work, "checkout", "--", "scripts/release/rollback.sh")

    rehearse = dict(PLAN["rollback"], rehearsal_command="echo 演练时发现回不去 && exit 4")
    write_release_plan(deploying, rollback=rehearse)
    assert "回滚演练失败（退出码 4）" in r5(deploying) and "演练时发现回不去" in r5(deploying)
    write_release_plan(deploying, rollback=dict(rehearse, rehearsal_command="true"))
    assert deploying.check()["R5"]["status"] == "pass"


def test_releaser_writes_the_plan_and_scripts_only_in_deploy(deploying, monkeypatch):
    def guard(role, rel, where=None):
        deploying.as_role(monkeypatch, role)
        monkeypatch.chdir(deploying.work)  # releaser 在变更的工作区里工作
        result = deploying.run("guard", "write", "--path", str((where or deploying.work) / rel))
        monkeypatch.chdir(deploying.root)
        deploying.as_role(monkeypatch, None)
        return result

    assert guard("releaser", f"changes/{CHG}/deploy-plan.yaml")[0] == 0
    # 主检出里的同一个文件不行：角色只写自己的工作区，主检出里的配置和文档都够不着
    code, out = guard("releaser", f"changes/{CHG}/deploy-plan.yaml", where=deploying.root)
    assert code == 2 and "在主检出里" in out
    assert guard("releaser", "scripts/release/rollback.sh")[0] == 0
    assert guard("releaser", "src/onboarding/impl.txt")[0] == 2
    assert guard("dev", "scripts/release/rollback.sh")[0] == 2
    release(deploying)
    assert deploying.run("deploy", "run", "--by", "alice")[0] == 0  # 确认之后还在 deploy；发布命令成功才离开
    assert "只在 deploy 阶段工作" in guard("releaser", "scripts/release/rollback.sh")[1]


def test_approved_plan_is_what_gets_executed(deploying, monkeypatch):
    assert "不在等待发布的状态" in deploying.run("deploy", "run", "--by", "alice")[1]
    assert "还没有发布确认" in deploying.run("deploy", "ready")[1]
    release(deploying)
    assert [a["artifact"] for a in deploying.status()["approvals"]][-2:] == ["deploy-plan.yaml", "release"]

    deploying.as_role(monkeypatch, "releaser")
    assert "只能由人" in deploying.run("deploy", "run")[1]
    deploying.as_role(monkeypatch, None)

    # 批准之后偷改方案：闸门能发现，而且实际执行的仍是被批准的那一版
    write_release_plan(deploying, deploy={"command": "echo hacked >> .aipm/release.log", "steps": ["x"]})
    assert "批准后又被修改" in "\n".join(deploying.check("deploy")["G1"]["messages"])
    code, out = deploying.run("deploy", "run", "--by", "alice")
    assert code == 0 and "发布成功" in out and "发布后检查通过" in out
    assert log(deploying) == ["deployed"]
    releases = deploying.status()["releases"]
    assert [(r["action"], r["ok"], r["by"]) for r in releases] == [("deploy", True, "alice"), ("verify", True, "alice")]


def test_failed_health_check_rolls_back_immediately(deploying):
    release(deploying)
    fail(deploying, "health")
    code, out = deploying.run("deploy", "run", "--by", "alice")
    assert code == 1 and "发布后检查失败" in out and f"{CHG} 已回滚" in out
    assert log(deploying) == ["deployed", "rolled-back"]
    s = deploying.status()
    assert [(r["action"], r["ok"]) for r in s["releases"]] == [("deploy", True), ("verify", False), ("rollback", True)]
    assert s["releases"][-1]["reason"] == "发布失败"
    assert (s["stage"], s["state"]) == ("deploy", "blocked") and s["blocked_reason"].startswith("已回滚：发布失败。")
    assert "不再算已发布" in s["blocked_reason"] and "aipm resume" in s["blocked_reason"]  # 写明下一步、谁来处理
    signals = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in deploying.state.glob("signals/SIG-*.yaml")]
    assert [x["type"] for x in signals] == ["reminder"]  # 回滚成功，不需要紧急处理；暂停交给人，和别的暂停一样发一条提醒
    assert "aipm resume" in signals[0]["summary"] and s["paused"]["gate"] == "回滚"
    # 人看过之后恢复：发布确认仍然有效，回到等待发布，可以再发布一次
    fail(deploying, "health", False)
    code, out = deploying.run("resume", "--reason", "检查脚本的问题已排除", "--by", "alice")
    assert code == 0 and "回到等待发布" in out and deploying.status()["state"] == "awaiting_release"
    assert deploying.run("deploy", "run", "--by", "alice")[0] == 0
    assert (deploying.status()["stage"], deploying.status()["state"]) == ("maintain", "in_progress")


def test_manual_rollback_pauses_the_change(live, monkeypatch):
    live.as_role(monkeypatch, "dev")
    assert "只能由人" in live.run("rollback", "run", "--reason", "x")[1]
    live.as_role(monkeypatch, None)
    code, out = live.run("rollback", "run", "--reason", "客服反馈大量报错", "--by", "alice")
    assert code == 0 and "已回滚" in out
    s = live.status()
    assert (s["stage"], s["state"]) == ("deploy", "blocked") and s["blocked_reason"].startswith("已回滚：客服反馈大量报错。")
    # 已回滚的变更不再被当成线上版本监控
    assert live.run("monitor", "run")[1].strip() == "没有处于 maintain 阶段的变更。"


# ---------- 回滚失败：立即发起紧急处理 ----------

def test_failed_rollback_opens_an_urgent_hotfix(live):
    set_config(live, 'on_urgent: ""', 'on_urgent: "echo $AIPM_URGENT_CHANGE $AIPM_URGENT_SIGNAL >> .aipm/urgent.log"')
    fail(live, "rollback")
    code, out = live.run("rollback", "run", "--reason", "支付失败率飙升", "--by", "alice")
    assert code == 1 and "回滚失败" in out and "已记录事故 SIG-0001，并建立紧急变更 CHG-0002" in out
    assert "aipm hotfix scope --change CHG-0002" in out

    s = sig(live, "SIG-0001")
    assert (s["type"], s["severity"], s["status"], s["change"]) == ("incident", "high", "triaged", "CHG-0002")
    assert "回滚失败" in s["summary"] and "支付失败率飙升" in s["summary"]
    urgent = yaml.safe_load((live.state / "changes" / "CHG-0002" / "status.yaml").read_text(encoding="utf-8"))
    assert (urgent["lane"], urgent["stage"], urgent["state"]) == ("hotfix", "develop", "in_progress")
    assert urgent["origin"] == {"type": "incident", "refs": ["SIG-0001"]} and urgent["tasks"] == {}
    assert urgent["lane_history"][0]["by"] == "engine" and "回滚失败" in urgent["title"]
    assert (live.root / ".aipm" / "urgent.log").read_text(encoding="utf-8").split() == ["CHG-0002", "SIG-0001"]
    assert live.status()["releases"][-1] == {**live.status()["releases"][-1], "action": "rollback", "ok": False}
    assert live.status()["state"] == "in_progress"  # 没回滚成，线上仍是这个版本


def test_urgent_hotfix_needs_a_scope_before_work_starts(live, monkeypatch):
    fail(live, "rollback")
    code, out = live.run("rollback", "run", "--reason", "故障", "--by", "alice")
    assert "没有配置 monitoring.on_urgent，需要人来启动处理" in out
    hot = ["--change", "CHG-0002"]
    assert "要先划定范围" in live.run("develop", "start", *hot)[1]

    live.as_role(monkeypatch, "dev")
    monkeypatch.setenv("AIPM_CHANGE", "CHG-0002")  # 会话只能处理自己的变更：这里是被派来处理紧急 hotfix 的会话
    assert "architect 或人" in live.run("hotfix", "scope", *hot, "--scope", "src/**", "--test-path", "tests/unit/x.test.ts")[1]
    live.as_role(monkeypatch, "architect")
    assert "不能对 CHG-0002" in live.run("hotfix", "scope", *hot, "--scope", "src/**", "--test-path", "t")[1]
    monkeypatch.setenv("AIPM_CHANGE", "CHG-0002")
    code, out = live.run("hotfix", "scope", *hot, "--scope", "src/payments/**", "--test-path", "tests/unit/payments/charge.test.ts")
    live.as_role(monkeypatch, None)
    assert code == 0, out
    urgent = live.root / ".aipm" / "worktrees" / "CHG-0002" / "change"  # 紧急 hotfix 也有自己的工作区，从主干切出
    trace = yaml.safe_load((urgent / "changes" / "CHG-0002" / "trace.yaml").read_text(encoding="utf-8"))
    assert trace["tasks"][0]["scope"] == ["src/payments/**"] and trace["tests"][0]["path"] == "tests/unit/payments/charge.test.ts"
    assert "已经划定过范围" in live.run("hotfix", "scope", *hot, "--scope", "src/**", "--test-path", "t")[1]
    assert "不是处于 develop 阶段的 hotfix" in live.run("hotfix", "scope", "--change", CHG, "--scope", "src/**", "--test-path", "t")[1]


def test_urgent_hotfix_is_not_blocked_by_an_overdue_postmortem(live):
    from aipm import maintain
    project = maintain.Project(live.root)
    s = maintain.ingest(project, type="postmortem", summary="旧的复盘", source="engine")
    maintain.new_candidate(project, title="复盘：旧故障", signal_ids=[s["id"]], problem="p", proposal="q", lane="minor",
                           users="unknown", severity="high", confidence="high", related_changes=[], previously_rejected=[],
                           created_by="engine", due_at="2020-01-01T00:00:00Z")
    assert maintain.overdue_postmortems(project)
    fail(live, "rollback")
    code, out = live.run("rollback", "run", "--reason", "故障", "--by", "alice")
    assert "建立紧急变更 CHG-0002" in out  # 紧急情况不受复盘冻结的限制


def test_monitor_rolls_back_on_incident_and_escalates_if_that_fails(live):
    metric(live, 0.15)
    code, out = live.run("monitor", "run", "--at", "2026-03-05T00:00:00Z")
    assert code == 1 and f"{CHG} 已回滚" in out
    assert log(live)[-1] == "rolled-back"
    s = live.status()
    assert s["releases"][-1]["by"] == "monitor"
    # 监控项判定的事故同样由引擎发起修复：变更停在 deploy，暂停原因里写明修复变更
    assert (s["stage"], s["state"]) == ("deploy", "blocked") and "引擎已建立修复变更 CHG-0002" in s["blocked_reason"]
    assert "已建立修复变更 CHG-0002" in out
    fix = yaml.safe_load((live.state / "changes" / "CHG-0002" / "status.yaml").read_text(encoding="utf-8"))
    assert (fix["lane"], fix["stage"], fix["incident"]["signal"], fix["incident"]["responsible"]["change"]) == ("hotfix", "develop", "SIG-0001", CHG)
    assert sig(live, "SIG-0001")["change"] == CHG  # 信号仍指向引起它的变更


def test_monitor_incident_without_auto_fix_is_handed_to_a_human(live):
    set_config(live, "  incident_fix:\n    enabled: true", "  incident_fix:\n    enabled: false")
    metric(live, 0.15)
    live.run("monitor", "run", "--at", "2026-03-05T00:00:00Z")
    s = live.status()
    assert s["state"] == "blocked" and s["blocked_reason"].startswith("已回滚（事故 SIG-0001），自动修复交给人：没有开启自动修复")
    assert not (live.state / "changes" / "CHG-0002").exists()
    r = json.loads(live.run("health", "report", "--json")[1])
    assert r["fixes"]["handed_to_human"] == ["SIG-0001"] and r["met"]["fix"] is False


def test_monitor_escalates_when_automatic_rollback_fails(live):
    metric(live, 0.15)
    fail(live, "rollback")
    code, out = live.run("monitor", "run", "--at", "2026-03-05T00:00:00Z")
    assert code == 1 and "回滚失败" in out and "建立紧急变更 CHG-0002" in out
    assert sig(live, "SIG-0002")["type"] == "incident" and "回滚失败" in sig(live, "SIG-0002")["summary"]
    # 事故持续期间不会反复回滚、反复建紧急变更
    code, out = live.run("monitor", "run", "--at", "2026-03-05T01:00:00Z")
    assert "CHG-0003" not in out and not (live.state / "changes" / "CHG-0003").exists()


# ---------- 不可度量的成功标准由人评估 ----------

SUBJECTIVE = {"id": "SC-2", "statement": "运营人员认为流程比原来顺手", "measurable": False,
              "reason": "主观感受，访谈三位运营人员判断", "evaluation": {"by": "产品负责人", "when": "上线两周后"}}


def test_plan_gate_requires_an_evaluator_for_subjective_criteria(ws):
    ws.to_plan_filled()
    body = (ws.dir / "intent.md").read_text(encoding="utf-8").replace("## 5. 不做什么", "### SC-2 运营觉得顺手\n\n- 表述：x\n\n## 5. 不做什么")
    (ws.dir / "intent.md").write_text(body, encoding="utf-8")
    ws.write_trace(success_criteria=TRACE_SC + [{k: v for k, v in SUBJECTIVE.items() if k != "evaluation"}])
    msg = "\n".join(ws.check()["P2"]["messages"])
    assert "SC-2 不可度量，必须在 trace.yaml 里写明 evaluation.by" in msg
    assert ws.run("submit")[0] == 1
    ws.write_trace(success_criteria=TRACE_SC + [SUBJECTIVE])
    assert ws.check()["P2"]["status"] == "pass"


def with_subjective(live) -> None:
    live.write_trace(success_criteria=TRACE_SC + [SUBJECTIVE])


def test_change_waits_for_human_evaluation_after_the_window(live, monkeypatch):
    with_subjective(live)
    metric(live, 0.4)
    code, r = monitor(live, "2026-03-31T00:00:00Z")
    assert r["closed"] is False and r["outcome"] == {"SC-1": "met", "SC-2": "not_evaluated"}
    assert r["awaiting"] == [{"id": "SC-2", "statement": SUBJECTIVE["statement"], "how": SUBJECTIVE["reason"], "by": "产品负责人", "when": "上线两周后"}]
    s = live.status()
    assert s["state"] == "awaiting_evaluation" and s["outcome"]["evaluate_by"] == "2026-04-14T00:00:00Z"

    out = live.run("outcome", "show")[1]
    assert "访谈三位运营人员判断" in out and "产品负责人" in out and "aipm outcome set SC-2 met|not_met" in out

    live.as_role(monkeypatch, "planner")
    assert "只能由人" in live.run("outcome", "set", "SC-2", "met", "--note", "x")[1]
    live.as_role(monkeypatch, None)
    assert "可度量的标准由监控判定" in live.run("outcome", "set", "SC-1", "not_met", "--note", "x", "--by", "alice")[1]
    assert "没有成功标准 SC-9" in live.run("outcome", "set", "SC-9", "met", "--note", "x", "--by", "alice")[1]

    code, out = live.run("outcome", "set", "SC-2", "met", "--note", "访谈了三位运营，都认为更顺手", "--by", "alice")
    assert code == 0 and "变更已关闭" in out
    s = live.status()
    assert s["state"] == "done" and s["outcome"]["criteria"] == {"SC-1": "met", "SC-2": "met"}
    assert s["outcome"]["evaluations"]["SC-2"]["note"] == "访谈了三位运营，都认为更顺手" and s["outcome"]["evaluations"]["SC-2"]["by"] == "alice"
    assert "不在等待评估的状态" in live.run("outcome", "set", "SC-2", "not_met", "--note", "x", "--by", "alice", "--change", CHG)[1]


def test_human_verdict_of_not_met_feeds_the_candidate_pool(live):
    with_subjective(live)
    metric(live, 0.4)
    monitor(live, "2026-03-31T00:00:00Z")
    code, out = live.run("outcome", "set", "SC-2", "not_met", "--note", "三位里有两位认为步骤更多了", "--by", "alice")
    assert code == 0 and "已生成信号 SIG-0001" in out
    s = sig(live, "SIG-0001")
    assert (s["type"], s["source"], s["change"]) == ("metrics", "human-evaluation", CHG)
    assert "SC-2 经人工评估未达成：三位里有两位认为步骤更多了" in s["summary"]
    assert live.status()["state"] == "done"
    assert "SIG-0001" in live.run("candidate", "brief")[1]


def test_overdue_evaluation_raises_one_reminder(live):
    with_subjective(live)
    metric(live, 0.4)
    monitor(live, "2026-03-31T00:00:00Z")
    code, r = monitor(live, "2026-04-10T00:00:00Z")  # 时限之内
    assert r["signals"] == [] and r["awaiting"][0]["id"] == "SC-2"
    code, r = monitor(live, "2026-04-15T00:00:00Z")  # 超过 14 天
    assert r["signals"] == ["SIG-0001"]
    s = sig(live, "SIG-0001")
    assert s["type"] == "reminder" and "SC-2 等待人工评估，已超过时限 2026-04-14T00:00:00Z" in s["summary"] and "产品负责人" in s["summary"]
    assert monitor(live, "2026-04-20T00:00:00Z")[1]["signals"] == []  # 只提醒一次
    assert live.status()["state"] == "awaiting_evaluation"  # 提醒不会替人下结论
    out = live.run("monitor", "run", "--at", "2026-04-20T00:00:00Z")[1]
    assert "等待人工评估 SC-2" in out and "aipm outcome set" in out


def test_all_measurable_criteria_still_close_automatically(live):
    metric(live, 0.4)
    code, r = monitor(live, "2026-03-31T00:00:00Z")
    assert r["closed"] is True and live.status()["state"] == "done"


# ---------- 经解释器调用的脚本同样要核对 ----------

@pytest.mark.parametrize("command, expected", [
    ("scripts/release/deploy.sh CHG-0001", "scripts/release/deploy.sh"),
    ("./scripts/release/deploy.sh", "scripts/release/deploy.sh"),
    ("bash scripts/release/deploy.sh CHG-0001", "scripts/release/deploy.sh"),
    ("bash -euo pipefail scripts/release/deploy.sh", "scripts/release/deploy.sh"),
    ("sh deploy.sh", "deploy.sh"),
    ("DRY_RUN=1 env bash scripts/release/deploy.sh", "scripts/release/deploy.sh"),
    ("/usr/bin/env python3 -u scripts/release/check.py", "scripts/release/check.py"),
    (".venv/bin/python3.12 scripts/release/check.py", "scripts/release/check.py"),
    ("bash -c 'echo ok'", None),
    ("bash -lc scripts/x.sh", None),
    ("python -m pytest tests", None),
    ("node -e 'process.exit(0)'", None),
    ("echo deployed", None),
    ("kubectl rollout undo deploy/web", None),
    ("/opt/deploy/run.sh", None),
    ('bash "$SCRIPT"', None),
    ("bash", None),
    ("", None),
])
def test_script_path_in_a_command(command, expected):
    assert script_path(command) == expected


def test_scripts_run_through_an_interpreter_must_exist_and_be_committed(deploying):
    bash = {key: dict(PLAN[key], command=f"bash {PLAN[key]['command']}") for key in ("deploy", "verify", "rollback")}
    write_release_plan(deploying, **bash)
    assert deploying.check()["R5"]["status"] == "pass"
    write_release_plan(deploying, **dict(bash, rollback=dict(bash["rollback"], command="bash scripts/release/undo.sh")))
    assert "回滚命令引用的脚本不存在：scripts/release/undo.sh" in r5(deploying)
    write_release_plan(deploying, **bash)
    (deploying.work / "scripts/release/rollback.sh").write_text("#!/bin/sh\necho 改过但没提交\n", encoding="utf-8")
    assert "回滚脚本还没有提交：scripts/release/rollback.sh" in r5(deploying)


# ---------- 发布正在执行、中断（aipm status --json 的 release_run，aipm deploy show） ----------

def _change(ws):
    from aipm.repo import Project
    return Project(ws.root).change(CHG)


def _row(ws) -> dict:
    code, out = ws.run("status", "--change", CHG, "--json")
    assert code == 0, out
    found = json.loads(out)
    return found["changes"][0] if "changes" in found else found[0] if isinstance(found, list) else found


def test_only_one_release_runs_at_a_time_and_nothing_else_moves_the_change(deploying):
    """发布可能要几小时，期间状态一直是 awaiting_release：再运行一次、撤回、暂缓、退回、取消、回滚都被拒绝，什么都不改。"""
    from aipm import release as rel
    release(deploying)
    change = _change(deploying)
    with rel.executing(change, "bob"):
        row = _row(deploying)["release_run"]
        assert (row["action"], row["running"], row["by"]) == ("deploy", True, "bob") and row["commit"]
        before = deploying.status()
        for args in (("deploy", "run"), ("reject", "--reason", "x"), ("suspend", "--reason", "x"), ("cancel", "--reason", "x"),
                     ("regress", "--to", "design", "--reason", "x"), ("rollback", "run", "--reason", "x")):
            code, out = deploying.run(*args, "--by", "alice")
            assert code == 2 and "正在发布（bob" in out, (args, out)
        assert deploying.status() == before and log(deploying) == []
    assert _row(deploying)["release_run"] is None
    assert deploying.run("deploy", "run", "--by", "alice")[0] == 0 and log(deploying) == ["deployed"]
    assert _row(deploying)["release_run"] is None


def test_an_interrupted_release_is_reported_until_the_change_moves_on(deploying):
    from aipm import release as rel
    release(deploying)
    change = _change(deploying)
    with pytest.raises(RuntimeError):
        with rel.executing(change, "bob"):
            raise RuntimeError("进程没了")
    row = _row(deploying)["release_run"]
    assert (row["action"], row["running"], row["by"]) == ("deploy", False, "bob")
    assert deploying.run("reject", "--reason", "先查清楚", "--by", "alice")[0] == 0  # 中断了不挡人：撤回、再发布都由人决定
    assert _row(deploying)["release_run"] is None


def test_a_release_that_finished_while_waiting_for_the_lock_is_not_run_again(deploying):
    from aipm import release as rel
    from aipm.repo import AipmError
    release(deploying)
    change = _change(deploying)
    assert deploying.run("deploy", "run", "--by", "alice")[0] == 0
    with pytest.raises(AipmError, match="没有执行发布命令"):
        with rel.executing(change, "bob"):
            pytest.fail("不该执行")


def test_deploy_show_gives_the_plan_that_will_run_without_changing_anything(deploying):
    def show():
        code, out = deploying.run("deploy", "show", "--json")
        assert code == 0, out
        return json.loads(out)

    assert deploying.run("submit")[0] == 0
    before = deploying.status()
    found = show()
    assert found["confirmation"] is None and found["live"] is None and found["plan"]["deploy"]["command"]
    assert found["commit"] == git(deploying.work, "rev-parse", "HEAD").strip() and found["size"]["files"] > 0
    assert deploying.status() == before
    assert deploying.run("approve", "--by", "alice")[0] == 0
    confirmed = show()["plan"]
    write_release_plan(deploying, deploy={"command": "echo hacked", "steps": ["x"]})  # 确认之后再改：执行的、显示的都还是被确认的
    found = show()
    assert found["plan"] == confirmed and found["confirmation"]["by"] == "alice"
    git(deploying.work, "reset", "--hard", found["commit"])
    assert deploying.run("deploy", "run", "--by", "alice")[0] == 0
    assert show()["live"]["commit"] == found["commit"] and show()["size"] is None
    assert deploying.run("rollback", "run", "--reason", "不对", "--by", "alice")[0] == 0
    assert show()["live"] is None


# ---------- 调度器顺带检查上线了的变更 ----------

def release_time(ws, at: str) -> None:
    path = ws.state_dir / "status.yaml"
    status = yaml.safe_load(path.read_text(encoding="utf-8"))
    for r in status["releases"]:
        r["at"] = at
    path.write_text(yaml.safe_dump(status, allow_unicode=True, sort_keys=False), encoding="utf-8")


def test_without_anything_to_measure_the_dispatcher_asks_the_person_right_after_the_release(live):
    """没有可度量的标准、没有监控项：不等默认的 30 天，下一次调度就转为等人评估；评估完关闭。"""
    from aipm.repo import now
    live.write_trace(success_criteria=[{**SUBJECTIVE, "id": "SC-1"}], monitors=[])
    release_time(live, now())
    assert live.run("dispatch", "--dry-run")[0] == 0 and live.status()["state"] == "in_progress"  # 只看计划，不改
    assert live.run("dispatch", "--no-release")[0] == 0 and live.status()["state"] == "in_progress"
    code, out = live.run("dispatch")
    assert code == 0 and "等待人工评估 SC-1" in out
    assert live.status()["state"] == "awaiting_evaluation"
    assert live.run("outcome", "set", "SC-1", "met", "--note", "试过了", "--by", "alice")[0] == 0
    assert live.status()["state"] == "done"


def test_the_dispatcher_checks_monitors_once_per_interval(live):
    from datetime import timedelta

    from aipm import maintain
    from aipm.repo import Project, now
    release_time(live, now())
    metric(live, 0.4)
    assert "M-1" in live.run("dispatch")[1] and live.status()["state"] == "in_progress"  # 有指标的照旧等观察期
    assert "M-1" not in live.run("dispatch")[1]  # 刚查过
    later = (maintain.parse_time(now()) + timedelta(minutes=61)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert maintain.due(Project(live.root), now()) == [] and maintain.due(Project(live.root), later) == [CHG]


def test_the_overdue_reminder_closes_with_the_evaluation(live):
    with_subjective(live)
    metric(live, 0.4)
    monitor(live, "2026-03-31T00:00:00Z")
    monitor(live, "2026-04-20T00:00:00Z")
    reminder = live.status()["outcome"]["reminder_signal"]
    assert sig(live, reminder)["status"] == "new"
    assert live.run("outcome", "set", "SC-2", "met", "--note", "顺手", "--by", "alice")[0] == 0
    assert sig(live, reminder)["status"] == "dismissed"
