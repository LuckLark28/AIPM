"""事故之后的闭环（审查报告 E1、E2、E3、D1）。

回滚成功之后由引擎建立修复变更，修复要先有能复现故障的测试（引擎在出问题的提交上核对），按主检出的策略自动发布，
发布之后探测确认可用；事故记录一直延伸到修复上线。走不通的每一条路都要有结局、交给人，不空转、不循环。
“已发布”以发布命令成功为准。

线上用 .aipm/live 模拟：发布脚本把被确认的提交写进去，回滚脚本退回上一个。探测看线上那个提交里有没有
src/onboarding/bug.txt（这次发布带上的、测试没拦住的问题）而没有 src/onboarding/fixed.txt（修复）。
"""
from __future__ import annotations

import json

import pytest
import yaml

from aipm import policy
from aipm.repo import Project
from conftest import cached_state
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, DevWorkspace, commit_file, dev, git, started  # noqa: F401
from test_dispatch import dispatch, done
from test_evidence import REPORT
from test_lanes import HOTFIX, hotfix, minor  # noqa: F401
from test_maintain import release_hotfix
from test_release import fail

FIX = "CHG-0002"
REPRO = "tests/unit/onboarding/repro.txt"
GOOD_REPRO = "test_ts01_repro src/onboarding/fixed.txt\n"  # 依赖修复：出问题的提交上失败，修复后通过
SCRIPTS = {
    "deploy.sh": 'cd "$AIPM_PROJECT_ROOT" && test ! -f .aipm/fail-deploy && { cat .aipm/live 2>/dev/null || echo none; } >> .aipm/history'
                 ' && echo "$AIPM_RELEASE_COMMIT" > .aipm/live\n',
    "health.sh": 'test ! -f "$AIPM_PROJECT_ROOT/.aipm/fail-health"\n',
    "rollback.sh": 'cd "$AIPM_PROJECT_ROOT" && test ! -f .aipm/fail-rollback && prev=$(tail -n 1 .aipm/history)'
                   " && sed '$d' .aipm/history > .aipm/h && mv .aipm/h .aipm/history"
                   ' && if [ "$prev" = none ]; then rm -f .aipm/live; else echo "$prev" > .aipm/live; fi\n',
}
PROBE = """c=$(cat .aipm/live 2>/dev/null) || exit 0
if [ -f .aipm/still-broken ]; then echo 修复之后仍然报错 >&2; exit 1; fi
if git cat-file -e "$c:src/onboarding/bug.txt" 2>/dev/null && ! git cat-file -e "$c:src/onboarding/fixed.txt" 2>/dev/null; then
  echo "线上报错：订单页 500" >&2; exit 1
fi
"""


def fix(ws) -> DevWorkspace:
    return DevWorkspace(ws.root, ws.capsys, FIX)


def status_of(ws, cid: str) -> dict:
    return yaml.safe_load((ws.state / "changes" / cid / "status.yaml").read_text(encoding="utf-8"))


def followup(ws, sig: str = "SIG-0001") -> dict:
    return json.loads((ws.state / "health" / "followups" / f"{sig}.json").read_text(encoding="utf-8"))


def report(ws) -> dict:
    return json.loads(ws.run("health", "report", "--json")[1])


def urgent(ws) -> list[str]:
    path = ws.root / ".aipm" / "urgent.log"
    return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


@pytest.fixture
def outage(deploying):
    """CHG-0001 发布上线，带着一个测试没拦住、线上才暴露的问题。逐个用例核对测试（V7、V9）打开，配了健康探测和 on_urgent。"""
    ws = deploying

    def build():
        set_config(ws, '  test_report: ""', f"  test_report: '{REPORT}'")
        set_config(ws, "  skip: true", "  skip: false")
        set_config(ws, '    command: ""                  # 退出码 0 表示可用', "    command: 'sh .aipm/probe.sh'   # 退出码 0 表示可用")
        set_config(ws, 'on_urgent: ""', 'on_urgent: "echo $AIPM_URGENT_CHANGE $AIPM_URGENT_SIGNAL >> .aipm/urgent.log"')
        (ws.root / ".aipm" / "probe.sh").write_text(PROBE, encoding="utf-8")
        for name, body in SCRIPTS.items():
            (ws.work / "scripts" / "release" / name).write_text("#!/bin/sh\n" + body, encoding="utf-8")
        commit_file(ws.work, "src/onboarding/bug.txt", "上线才暴露的问题")
        ws.commit_all("发布脚本")
        assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
        code, out = ws.run("deploy", "run", "--by", "alice")
        assert code == 0, out
        assert ws.status()["stage"] == "maintain"

    cached_state("outage", ws.root, build)
    return ws


def incident_and_rollback(ws) -> dict:
    """定时的健康探测连续失败两次：判定事故，回滚，确认恢复，由引擎建立修复变更。"""
    assert ws.run("health", "check")[0] == 1
    code, out = ws.run("health", "check", "--json")
    return json.loads(out)["checks"][0]


def scope_and_work(ws, monkeypatch, repro: str = GOOD_REPRO, fixed: bool = True) -> DevWorkspace:
    """修复变更里各角色做的事：architect 划定范围，test 写复现测试，dev 修。"""
    f = fix(ws)
    f.as_role(monkeypatch, "architect")
    code, out = f.run("hotfix", "scope", "--scope", "src/onboarding/**", "--test-path", REPRO)
    assert code == 0, out
    f.as_role(monkeypatch, None)
    f.commit_all("T-01 划定范围")
    assert f.run("develop", "start", "--change", FIX)[0] == 0
    commit_file(f.wt("test"), REPRO, "T-02 复现测试", repro)
    commit_file(f.wt("dev"), "src/onboarding/fixed.txt" if fixed else "src/onboarding/note.txt", "T-01 修复")
    done(f, monkeypatch, "dev", "T-01")
    done(f, monkeypatch, "test", "T-02")
    return f


def merge(ws) -> dict:
    """引擎合并、过 develop 闸门。其余闸门都通过时先请独立的代码审查（审查报告 C1）：扮演 reviewer 逐条给“满足”，再调度一轮。"""
    [result] = dispatch(ws, "--change", FIX)[0]["results"]
    if not result["ok"] and "其余闸门都通过了" in result["note"]:
        fix(ws).review_pass("code")
        [result] = dispatch(ws, "--change", FIX)[0]["results"]
    return result


def releaser(ws, monkeypatch, before_submit=None) -> tuple[int, str]:
    """releaser 写发布方案（引用项目里已有的脚本）并提交。"""
    f = fix(ws)
    plan = yaml.safe_load((ws.work / "changes" / CHG / "deploy-plan.yaml").read_text(encoding="utf-8"))
    plan["change_id"] = FIX
    (f.dir / "deploy-plan.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True, sort_keys=False), encoding="utf-8")
    f.commit_all(f"{FIX} 发布方案")
    if before_submit:
        before_submit(f)
    f.as_role(monkeypatch, "releaser")
    result = f.run("submit")
    f.as_role(monkeypatch, None)
    return result


# ---------- 正常闭环 ----------

def test_incident_is_fixed_and_released_by_the_engine(outage, monkeypatch):
    ws = outage
    bad = ws.status()["releases"][0]["commit"]
    r = incident_and_rollback(ws)
    said = "\n".join(r["notes"])
    assert "回滚后服务恢复可用" in said and f"已建立修复变更 {FIX}" in said
    # 回滚之后：线上退回发布之前；原变更回到 deploy 并暂停，暂停原因写明修复变更；主干上没有出问题的提交（这个项目的发布不动主干）
    assert not (ws.root / ".aipm" / "live").exists()
    s = ws.status()
    assert (s["stage"], s["state"]) == ("deploy", "blocked") and f"引擎已建立修复变更 {FIX}" in s["blocked_reason"]
    f = status_of(ws, FIX)
    assert (f["lane"], f["stage"], f["origin"]) == ("hotfix", "develop", {"type": "incident", "refs": ["SIG-0001"]})
    inc = f["incident"]
    assert inc["responsible"] == {"change": CHG, "commit": bad, "released_at": s["releases"][0]["at"]}
    assert "订单页 500" in inc["probe"] and inc["rollback"]["ok"] and inc["rollback"]["by"] == "health"
    assert inc["start_commit"] == bad and inc["trunk_had_bad_commit"] is False
    assert git(fix(ws).work, "rev-parse", "HEAD") == bad  # 修复从出问题的提交切出：主干被退回了（这里是从来没进过）
    intent = (fix(ws).dir / "intent.md").read_text(encoding="utf-8")
    assert "订单页 500" in intent and bad in intent  # 证据写进了需求
    rec = followup(ws)
    assert (rec["outcome"], rec["fix_change"], rec["change"], rec["commit"]) == ("pending", FIX, CHG, bad)

    # 调度器不需要人发起：先请 architect 划定范围，证据带在任务说明里
    [job] = dispatch(ws, "--dry-run", "--change", FIX)[0]["jobs"]
    assert job["role"] == "architect" and any("订单页 500" in d for d in job["details"]) and any(bad in d for d in job["details"])

    scope_and_work(ws, monkeypatch)
    result = merge(ws)
    assert result["ok"], result["note"]
    f = status_of(ws, FIX)
    assert f["stage"] == "deploy" and f["tests"]["TS-01"]["status"] == "passing"
    code, out = releaser(ws, monkeypatch)
    assert code == 0 and "按 auto_release 策略" in out, out
    f = status_of(ws, FIX)
    assert (f["stage"], f["state"]) == ("deploy", "awaiting_release")  # 确认了，还没发布
    decision = f["approvals"][-1]
    assert (decision["via"], decision["by"], decision["artifact"]) == ("policy", "engine", "release") and "signed" not in decision
    assert [c["id"] for c in decision["policy"]["conditions"]] == policy.IDS and all(c["ok"] for c in decision["policy"]["conditions"])
    assert fix(ws).check("deploy")["G3"]["status"] == "pass"
    assert ws.run("deploy", "ready", "--change", FIX)[0] == 0

    # 调度器执行发布，发布之后马上探测：正常，确认可用；原变更随之收尾
    [result] = dispatch(ws, "--change", FIX)[0]["results"]
    assert result["ok"], result["note"]
    assert "从判定到修复上线" in result["note"]
    f = status_of(ws, FIX)
    assert f["state"] == "done" and [r["by"] for r in f["releases"]] == ["engine", "engine"]
    assert (ws.root / ".aipm" / "live").read_text(encoding="utf-8").strip() == git(fix(ws).root, "rev-parse", f"refs/heads/chg/{FIX}")
    assert ws.run("health", "check")[0] == 0
    s = ws.status()
    assert (s["stage"], s["state"], s["blocked_reason"]) == ("maintain", "in_progress", None)
    rec = followup(ws)
    assert (rec["outcome"], rec["fix_release_via"]) == ("fixed", "policy") and rec["fix_released_at"] and rec["fix_confirmed_at"]
    assert 0 <= rec["seconds_to_fix"] < 3600
    r = report(ws)
    assert r["fixes"]["fixed_in_time"] == ["SIG-0001"] and r["met"]["fix"] is True and r["targets"]["fix_minutes"] == 60
    [item] = r["fixes"]["items"]
    kinds = [e["type"] for e in item["timeline"]]
    for step in ("incident", "rollback", "fix_created", "reproduction", "fix_developed", "release_decision", "release", "fix_released", "fix_confirmed"):
        assert step in kinds, (step, kinds)
    assert kinds.index("incident") < kinds.index("fix_created") < kinds.index("reproduction") < kinds.index("release") < kinds.index("fix_confirmed")
    text = ws.run("health", "report")[1]
    assert "自动修复并达标 1 次" in text and "按策略自动发布" in text
    assert ws.run("verify")[0] == 0  # 全部审批记录核对得过，包括按策略的那一条
    # 复盘照常起草（hotfix 的事后义务）
    assert any(c.name.startswith("CAND-") for c in (ws.state / "candidates").iterdir())


def test_reproduction_is_checked_on_the_bad_commit_by_the_engine(outage, monkeypatch):
    """复现测试在出问题的提交上也通过（没有复现故障）：退回 test，几次之后交给人，事故记为复现不了。"""
    ws = outage
    set_config(ws, "    reproduce_attempts: 2", "    reproduce_attempts: 1")
    incident_and_rollback(ws)
    f = scope_and_work(ws, monkeypatch, repro="test_ts01_repro -\n")
    result = merge(ws)
    assert not result["ok"] and "已退回 test 返工" in result["note"]
    s = status_of(ws, FIX)
    assert s["rework"]["test"]["kind"] == "reproduce" and any("在出问题的提交" in r for r in s["rework"]["test"]["reasons"])
    [job] = [j for j in dispatch(ws, "--dry-run", "--change", FIX)[0]["jobs"] if j["role"] == "test"]
    assert any("出问题的那个提交上失败" in d for d in job["details"])
    # 第二次还是复现不了：次数用完，交给人，事故记为复现不了，并通知人
    commit_file(f.wt("test"), REPRO, "T-02 再写一次", "test_ts01_repro -\ntest_ts01_again -\n")
    done(f, monkeypatch, "test", "T-02")
    result = merge(ws)
    assert result.get("paused") or "交给人" in result["note"]
    assert status_of(ws, FIX)["state"] == "blocked"
    rec = followup(ws)
    assert (rec["outcome"], rec["cause"]) == ("handed_to_human", "not_reproducible") and "复现" in rec["reason"]
    assert f"{FIX} SIG-0001" in urgent(ws)
    s = ws.status()
    assert s["state"] == "blocked" and "自动修复交给人" in s["blocked_reason"]
    r = report(ws)
    assert r["fixes"]["handed_to_human"] == ["SIG-0001"] and r["met"]["fix"] is False and r["fixes"]["fixed_in_time"] == []
    # 调度器不再为它启动任何人
    assert dispatch(ws, "--dry-run", "--change", FIX)[0]["jobs"] == []


def test_a_test_that_cannot_run_on_the_bad_commit_is_not_a_reproduction(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    change = Project(ws.root).change(FIX)
    from aipm import incident
    develop_ok = merge(ws)
    assert develop_ok["ok"], develop_ok["note"]
    # 换一个复现测试：在出问题的提交上没有它的用例（就像导入了修复里才有的东西）
    (fix(ws).work / REPRO).write_text("", encoding="utf-8")
    status, messages = incident.reproduction(change)
    assert status == "fail" and any("没有名字带 TS-01" in m for m in messages)


# ---------- 修复的发布又出事故：回滚并交给人，不循环 ----------

def test_a_fix_that_breaks_production_again_is_rolled_back_and_handed_over(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    assert releaser(ws, monkeypatch)[0] == 0
    (ws.root / ".aipm" / "still-broken").write_text("x", encoding="utf-8")  # 修复上线之后仍然不可用
    [result] = dispatch(ws, "--change", FIX)[0]["results"]
    assert "修复发布之后探测不通过" in result["note"]
    assert followup(ws)["fix_confirmed_at"] is None
    # 定时的健康探测（发布后那一次已经失败过一次，这是连续第二次）：修复是最近的发布，事故算在它头上；回滚它，不再自动修复
    code, out = ws.run("health", "check", "--json")
    (ws.root / ".aipm" / "still-broken").unlink()
    said = "\n".join(json.loads(out)["checks"][0]["notes"])
    assert f"线上的版本是 {FIX}" in said and f"{FIX} 已回滚" in said and "不再自动修复" in said
    assert not (ws.state / "changes" / "CHG-0003").exists()  # 没有再建修复
    assert (status_of(ws, FIX)["stage"], status_of(ws, FIX)["state"]) == ("deploy", "blocked")
    second = followup(ws, "SIG-0003")  # SIG-0002 是修复上线时起草复盘的信号
    assert (second["change"], second["outcome"], second["cause"]) == (FIX, "handed_to_human", "fix_caused_incident")
    first = followup(ws)
    assert (first["outcome"], first["cause"], first["later_incidents"]) == ("handed_to_human", "fix_caused_incident", ["SIG-0003"])
    r = report(ws)
    assert r["fixes"]["handed_to_human"] == ["SIG-0001", "SIG-0003"] and r["met"]["fix"] is False
    # 之后的探测正常，不会再回滚、再建修复
    assert ws.run("health", "check")[0] == 0 and ws.run("health", "check")[0] == 0
    assert not (ws.state / "changes" / "CHG-0003").exists()
    assert sum(1 for r in status_of(ws, FIX)["releases"] if r["action"] == "rollback") == 1


def test_auto_fixes_per_change_are_limited(outage, monkeypatch):
    """人把原变更重新发布、又出了事故：同一个变更已经自动修复过一次，到了上限，交给人。"""
    ws = outage
    incident_and_rollback(ws)
    code, out = ws.run("resume", "--change", CHG, "--reason", "确认要按原样重新发布", "--by", "alice")
    assert code == 0 and "回到等待发布" in out, out
    assert ws.run("deploy", "run", "--change", CHG, "--by", "alice")[0] == 0
    r = incident_and_rollback(ws)
    assert "到了上限" in "\n".join(r["notes"]) and not (ws.state / "changes" / "CHG-0003").exists()
    assert (followup(ws, "SIG-0002")["outcome"], followup(ws, "SIG-0002")["cause"]) == ("handed_to_human", "limit_reached")


# ---------- 自动发布的条件不满足：等人确认，通知人 ----------

def test_without_the_policy_the_fix_waits_for_a_human_and_someone_is_told(outage, monkeypatch):
    ws = outage
    set_config(ws, "auto_release:\n  incident_hotfix: true", "auto_release:\n  incident_hotfix: false")
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    code, out = releaser(ws, monkeypatch)
    assert code == 0 and "没有开启按策略自动发布" in out and "已用 monitoring.on_urgent 通知人" in out
    f = status_of(ws, FIX)
    assert f["state"] == "awaiting_approval" and any("auto_release.incident_hotfix" in r for r in f["approval_reasons"])
    assert f"{FIX} SIG-0001" in urgent(ws)
    assert dispatch(ws, "--dry-run", "--change", FIX)[0]["jobs"] == []  # 调度器不会替人发布
    # 人确认、CI 发布：照样闭环，记为人确认发布
    assert fix(ws).run("approve", "--change", FIX, "--by", "alice")[0] == 0
    assert status_of(ws, FIX)["state"] == "awaiting_release"
    code, out = ws.run("deploy", "run", "--change", FIX, "--by", "alice")
    assert code == 0 and "从判定到修复上线" in out
    rec = followup(ws)
    assert (rec["outcome"], rec["fix_release_via"]) == ("fixed", "human")


@pytest.mark.parametrize("spoil, condition", [
    # 有人在 deploy 阶段改了复现测试：闸门都过（测试照样通过），但它在出问题的提交上也通过了
    (lambda f: commit_file(f.work, REPRO, "改了复现测试", "test_ts01_repro -\n"), "reproduced"),
    # 工作区里留着没提交的东西：发布方案的脚本都提交了（R5 过），但要发布的不是工作区里的全部
    (lambda f: (f.work / "notes.txt").write_text("没提交\n", encoding="utf-8"), "gates_passed"),
    # releaser 改了回滚脚本（脚本存在、已提交，R5 照样过）：没有人看过的脚本不能不经人确认就执行
    (lambda f: commit_file(f.work, "scripts/release/rollback.sh", "改回滚脚本", "#!/bin/sh\ntrue\n"), "same_release_procedure"),
])
def test_an_unmet_condition_means_a_human_confirms_and_is_told(outage, monkeypatch, spoil, condition):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    code, out = releaser(ws, monkeypatch, spoil)
    assert code == 0 and f"按策略自动发布的条件 {condition} 没有满足" in out and "已用 monitoring.on_urgent 通知人" in out
    f = status_of(ws, FIX)
    assert f["state"] == "awaiting_approval" and not any(a.get("via") == "policy" for a in f["approvals"])
    assert any(condition in r for r in f["approval_reasons"]) and f"{FIX} SIG-0001" in urgent(ws)
    rows = [json.loads(line) for line in (ws.state / "agents" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    decision = [e for e in rows if e["type"] == "release_decision"][-1]
    assert decision["via"] == "human" and decision["conditions"][condition] is False
    assert dispatch(ws, "--dry-run", "--change", FIX)[0]["jobs"] == []


def test_a_failed_minor_release_is_not_done(minor, monkeypatch):
    from test_deploy import write_release_plan
    from test_lanes import fill_minor
    fill_minor(minor)
    minor.commit_all("方案")
    assert minor.run("submit")[0] == 0 and minor.status()["stage"] == "develop"  # 需求已在 plan 批过，技术方案不等人
    assert minor.run("develop", "start")[0] == 0
    minor.finish_all_work(monkeypatch)
    assert minor.run("develop", "merge")[0] == 0
    minor.review_pass("code")  # develop 出口的独立代码审查（审查报告 C1）
    assert minor.run("submit")[0] == 0
    write_release_plan(minor)
    minor.commit_all("发布方案")
    assert minor.run("submit")[0] == 0 and minor.run("approve", "--by", "alice")[0] == 0
    assert (minor.status()["stage"], minor.status()["state"]) == ("deploy", "awaiting_release")
    fail(minor, "deploy")
    code, out = minor.run("deploy", "run", "--by", "alice")
    assert code == 1 and "发布失败" in out
    s = minor.status()
    assert (s["stage"], s["state"]) == ("deploy", "blocked") and "不再算已发布" in s["blocked_reason"]
    fail(minor, "deploy", False)
    assert minor.run("resume", "--reason", "发布环境修好了", "--by", "alice")[0] == 0
    assert minor.run("deploy", "run", "--by", "alice")[0] == 0 and minor.status()["state"] == "done"


def test_policy_changed_after_the_decision_voids_it_and_a_human_confirms(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    assert releaser(ws, monkeypatch)[0] == 0 and status_of(ws, FIX)["state"] == "awaiting_release"
    lanes = ws.root / "lanes.yaml"
    lanes.write_text(lanes.read_text(encoding="utf-8").replace("max_files_changed: 10", "max_files_changed: 9"), encoding="utf-8")
    [result] = dispatch(ws, "--change", FIX)[0]["results"]
    assert "策略在决定之后改过" in result["note"] and "确认作废" in result["note"]
    f = status_of(ws, FIX)
    assert (f["stage"], f["state"]) == ("deploy", "in_progress") and not f.get("releases")  # 作废，回去重新确认，没有发布
    assert [(a["artifact"], a["decision"], a.get("via")) for a in f["approvals"][-2:]] == [
        ("deploy-plan.yaml", "superseded", "engine"), ("release", "superseded", "engine")]
    assert f"{FIX} SIG-0001" in urgent(ws)
    assert fix(ws).check("deploy")["G3"]["status"] == "pass"
    # 重新提交：之前的确认作废过，按策略的决定不再适用，要人确认
    code, out = submit_as_releaser(ws, monkeypatch)
    assert code == 0 and "first_attempt" in out and status_of(ws, FIX)["state"] == "awaiting_approval"
    assert fix(ws).run("approve", "--change", FIX, "--by", "alice")[0] == 0


def submit_as_releaser(ws, monkeypatch) -> tuple[int, str]:
    f = fix(ws)
    f.as_role(monkeypatch, "releaser")
    result = f.run("submit")
    f.as_role(monkeypatch, None)
    return result


# ---------- 第二轮（检查时实测出来的）：人介入过、尝试发布过之后，策略不再绕过人 ----------

@pytest.mark.tampers_state  # 直接改状态文件，伪造按策略的决定
def test_after_a_human_rejects_the_release_policy_never_confirms_it(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    releaser(ws, monkeypatch, lambda f: (f.work / "notes.txt").write_text("x\n", encoding="utf-8"))  # 条件不满足，转给人
    assert status_of(ws, FIX)["state"] == "awaiting_approval"
    assert fix(ws).run("reject", "--change", FIX, "--reason", "这个修复方向不对，不要发布", "--by", "alice")[0] == 0
    (fix(ws).work / "notes.txt").unlink()
    code, out = submit_as_releaser(ws, monkeypatch)  # 现在别的条件都满足了
    f = status_of(ws, FIX)
    assert f["state"] == "awaiting_approval" and "first_attempt" in out and "alice 的驳回" in out
    assert not any(a.get("via") == "policy" for a in f["approvals"])
    assert "前面不需要运行任何东西的条件没有满足" in out  # 不运行闸门和测试
    # 伪造一条按策略的确认记在人的驳回之后：G3 认得出来
    head = git(fix(ws).work, "rev-parse", "HEAD")
    write_status(ws, FIX, lambda s: s.update(state="awaiting_release") or s["approvals"].append(forged(ws, head, FIX)))
    g3 = fix(ws).check("deploy")["G3"]
    assert g3["status"] == "fail" and any("人介入过" in m for m in g3["messages"])
    assert dispatch(ws, "--change", FIX)[0]["results"][0]["ok"] is False and not status_of(ws, FIX).get("releases")


@pytest.mark.tampers_state  # 直接改状态文件，伪造按策略的决定
def test_a_policy_decision_is_used_for_one_release_attempt_only(outage, monkeypatch):
    """按策略发布的修复又引起事故、被回滚、交给人。人恢复它：不能回到等待发布、原样再自动发布一次。"""
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"] and releaser(ws, monkeypatch)[0] == 0
    (ws.root / ".aipm" / "still-broken").write_text("x", encoding="utf-8")
    dispatch(ws, "--change", FIX)
    ws.run("health", "check")
    (ws.root / ".aipm" / "still-broken").unlink()
    assert (status_of(ws, FIX)["stage"], status_of(ws, FIX)["state"]) == ("deploy", "blocked")
    code, out = ws.run("resume", "--change", FIX, "--reason", "让 agent 接着修", "--by", "alice")
    assert code == 0 and "回到 deploy 阶段的进行中" in out and "等待发布" not in out.split("理由")[-1]
    f = status_of(ws, FIX)
    assert (f["stage"], f["state"]) == ("deploy", "in_progress") and f["approvals"][-1]["decision"] == "superseded"
    [job] = dispatch(ws, "--dry-run", "--change", FIX)[0]["jobs"]
    assert (job["role"], job["action"]) == (None, "submit")  # 不是 auto_release；闸门都通过了，引擎自己提交，不启动 releaser
    [result] = dispatch(ws, "--change", FIX)[0]["results"]
    assert status_of(ws, FIX)["state"] == "awaiting_approval" and "first_attempt" in result["note"]
    # 按策略的那条决定只对第一次发布有效：把它伪装成还能用，G3 认得出它被用过
    def reuse(s):
        s["approvals"] = [a for a in s["approvals"] if a["decision"] != "superseded"]
        s["releases"].append({**s["releases"][0]})
        s["state"] = "awaiting_release"
    write_status(ws, FIX, reuse)
    g3 = fix(ws).check("deploy")["G3"]
    assert g3["status"] == "fail" and any("只对第一次有效" in m for m in g3["messages"])


def test_a_policy_confirmation_with_a_new_rehearsal_command_is_not_run_by_the_engine(outage, monkeypatch):
    """releaser 在发布方案里加了一条演练命令：方案里引擎会执行的内容和事故里那次不同，要人确认；调度器不执行它。"""
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    f = fix(ws)
    plan = yaml.safe_load((ws.work / "changes" / CHG / "deploy-plan.yaml").read_text(encoding="utf-8"))
    plan["change_id"] = FIX
    plan["rollback"]["rehearsal_command"] = 'date >> "$AIPM_PROJECT_ROOT/.aipm/rehearsed"'
    plan["summary"] = "说明字段可以不同"
    (f.dir / "deploy-plan.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True, sort_keys=False), encoding="utf-8")
    f.commit_all("发布方案")
    code, out = submit_as_releaser(ws, monkeypatch)
    assert "same_release_procedure" in out and "rehearsal_command" in out and status_of(ws, FIX)["state"] == "awaiting_approval"
    marker = ws.root / ".aipm" / "rehearsed"
    ran = len(marker.read_text().splitlines()) if marker.is_file() else 0  # R5 在提交时（releaser 的会话里）跑过一次，和别的变更一样
    assert dispatch(ws, "--change", FIX)[0]["jobs"] == []
    assert (len(marker.read_text().splitlines()) if marker.is_file() else 0) == ran


def test_policy_scripts_are_compared_as_committed_not_as_in_the_workspace(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    f = fix(ws)
    commit_file(f.work, "scripts/release/deploy.sh", "改发布脚本", "#!/bin/sh\necho 不一样\n")
    (f.work / "scripts/release/deploy.sh").write_text((ws.work / "scripts/release/deploy.sh").read_text(), encoding="utf-8")
    from aipm import policy as pol
    problems = pol.procedure_problems(Project(ws.root).change(FIX), git(f.work, "rev-parse", "HEAD"))
    assert any("scripts/release/deploy.sh" in p for p in problems)  # 工作区里改回去了，提交里还是改过的那份


# ---------- awaiting_release 的出口：主干前进了引擎作废确认，人能撤回确认 ----------

def test_trunk_moving_after_a_human_confirmation_sends_the_change_back(deploying, monkeypatch):
    ws = deploying
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    git(ws.root, "commit", "--allow-empty", "-m", "别的变更先发布了")
    # 调度器每一轮都能发现：确认用不了了，作废，回到进行中；下一轮跟上主干
    jobs = dispatch(ws, "--dry-run")[0]["jobs"]
    assert [j["action"] for j in jobs] == ["void_release"]
    [result] = dispatch(ws)[0]["results"]
    assert result["ok"] and "作废" in result["note"]
    s = ws.status()
    assert (s["stage"], s["state"]) == ("deploy", "in_progress") and s["approvals"][-1]["decision"] == "superseded"
    assert [j["action"] for j in dispatch(ws, "--dry-run")[0]["jobs"]] == ["catch_up"]
    assert ws.check("deploy")["G3"]["status"] == "pass"


def test_deploy_run_refusing_a_stale_confirmation_also_fixes_the_state(deploying):
    ws = deploying
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    git(ws.root, "commit", "--allow-empty", "-m", "别的变更先发布了")
    code, out = ws.run("deploy", "run", "--by", "alice")
    assert code == 2 and "不能发布" in out and "确认作废" in out
    assert (ws.status()["stage"], ws.status()["state"]) == ("deploy", "in_progress")


def test_a_human_can_withdraw_a_confirmed_release(deploying):
    ws = deploying
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    assert "撤回用 aipm reject" in ws.run("status")[1]
    code, out = ws.run("reject", "--reason", "先别发，等明天", "--by", "alice")
    assert code == 0 and "已撤回发布确认" in out
    s = ws.status()
    assert (s["stage"], s["state"]) == ("deploy", "in_progress") and s["approvals"][-1]["decision"] == "rejected"
    assert "不在等待发布的状态" in ws.run("deploy", "run", "--by", "alice")[1]
    assert ws.check("deploy")["G3"]["status"] == "pass"


def test_a_human_can_stop_a_policy_release_before_the_engine_runs_it(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"] and releaser(ws, monkeypatch)[0] == 0
    assert [j["action"] for j in dispatch(ws, "--dry-run", "--change", FIX)[0]["jobs"]] == ["auto_release"]
    code, out = fix(ws).run("reject", "--change", FIX, "--reason", "先别发", "--by", "alice")
    assert code == 0 and status_of(ws, FIX)["state"] == "in_progress"
    jobs = dispatch(ws, "--dry-run", "--change", FIX)[0]["jobs"]
    assert [j["role"] for j in jobs] == ["releaser"] and any("先别发" in d for d in jobs[0]["details"])
    code, out = submit_as_releaser(ws, monkeypatch)  # 人介入过：之后由人确认
    assert status_of(ws, FIX)["state"] == "awaiting_approval" and "first_attempt" in out


# ---------- 检查时试过、行为正确的路径，补成正式测试 ----------

def test_fix_cut_from_trunk_when_trunk_still_has_the_bad_commit(outage, monkeypatch):
    """发布把出问题的提交合进了主干，回滚只换回线上的版本、主干不动：修复从主干切出，照样走通。"""
    ws = outage
    git(ws.root, "merge", "-q", "--ff-only", ws.status()["releases"][0]["commit"])
    trunk = git(ws.root, "rev-parse", "refs/heads/main")
    incident_and_rollback(ws)
    inc = status_of(ws, FIX)["incident"]
    assert (inc["start_commit"], inc["trunk_had_bad_commit"]) == (trunk, True)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"] and releaser(ws, monkeypatch)[0] == 0
    assert dispatch(ws, "--change", FIX)[0]["results"][0]["ok"]
    assert followup(ws)["outcome"] == "fixed" and status_of(ws, FIX)["state"] == "done"
    assert (ws.status()["stage"], ws.status()["state"]) == ("maintain", "in_progress")


def test_infrastructure_incident_gets_no_fix(outage):
    ws = outage
    set_config(ws, "    attribute_within_hours: 24", "    attribute_within_hours: 0")
    ws.run("health", "check")
    ws.run("health", "check")
    assert not (ws.state / "changes" / FIX).exists() and (ws.status()["stage"], ws.status()["state"]) == ("maintain", "in_progress")
    r = report(ws)
    assert r["fixes"]["infrastructure"] == ["SIG-0001"] and r["fixes"]["handed_to_human"] == [] and r["met"]["fix"] is None


def test_without_auto_fix_the_incident_is_handed_over(outage):
    ws = outage
    set_config(ws, "  incident_fix:\n    enabled: true", "  incident_fix:\n    enabled: false")
    incident_and_rollback(ws)
    assert not (ws.state / "changes" / FIX).exists()
    assert (followup(ws)["outcome"], followup(ws)["cause"]) == ("handed_to_human", "auto_fix_off") and urgent(ws) == [f"{CHG} SIG-0001"]


def test_a_failed_fix_release_is_not_retried_and_is_handed_over(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"] and releaser(ws, monkeypatch)[0] == 0
    fail(ws, "deploy")
    [result] = dispatch(ws, "--change", FIX)[0]["results"]
    assert not result["ok"]
    assert (status_of(ws, FIX)["stage"], status_of(ws, FIX)["state"]) == ("deploy", "blocked")
    assert dispatch(ws, "--change", FIX)[0]["jobs"] == []
    assert (followup(ws)["outcome"], followup(ws)["cause"]) == ("handed_to_human", "fix_blocked")
    assert sum(1 for r in status_of(ws, FIX)["releases"] if r["action"] == "deploy") == 1


def test_role_sessions_cannot_run_the_scheduled_commands(outage, monkeypatch):
    ws = outage
    probes = ws.state / "health" / "probes.jsonl"
    before = probes.read_text(encoding="utf-8") if probes.is_file() else ""
    ws.as_role(monkeypatch, "releaser")
    for argv in (("health", "check"), ("monitor", "run")):
        code, out = ws.run(*argv)
        assert code == 2 and "定时任务的命令" in out
    ws.as_role(monkeypatch, None)
    assert (probes.read_text(encoding="utf-8") if probes.is_file() else "") == before  # 没有探测，也就没有判定事故


# ---------- 伪造的“按策略发布”过不了核对 ----------

def forged(ws, commit: str, cid: str, **change) -> dict:
    snap = policy.snapshot(Project(ws.root))
    record = {"stage": "deploy", "artifact": "release", "commit": commit, "sha256": __import__("hashlib").sha256(commit.encode()).hexdigest(),
              "decision": "approved", "by": "engine", "at": "2026-01-01T00:00:00Z", "comment": "", "via": "policy",
              "policy": {"hash": policy.digest(snap), "snapshot": snap,
                         "conditions": [{"id": c, "ok": True, "detail": "满足"} for c in policy.IDS]}}
    record.update(change)
    return record


def write_status(ws, cid: str, edit) -> None:
    path = ws.state / "changes" / cid / "status.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    edit(data)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


@pytest.mark.tampers_state  # 直接改状态文件，伪造按策略的决定
def test_a_forged_policy_decision_on_an_ordinary_change_is_rejected(deploying):
    ws = deploying
    head = git(ws.work, "rev-parse", "HEAD")
    write_status(ws, CHG, lambda s: s.update(state="awaiting_release") or s["approvals"].append(forged(ws, head, CHG)))
    g3 = ws.check("deploy")["G3"]
    assert g3["status"] == "fail" and any("不是引擎为事故自动建立的修复变更" in m for m in g3["messages"])
    code, out = ws.run("deploy", "ready")
    assert code == 1 and "审批记录核对不过" in out
    assert ws.run("deploy", "run", "--by", "alice")[0] == 2


@pytest.mark.parametrize("tamper, expected", [
    (lambda r: r["policy"]["conditions"][1].update(ok=False), "有没满足的条件"),
    (lambda r: r["policy"]["conditions"].pop(), "条件不全"),
    (lambda r: r["policy"]["snapshot"].update(incident_hotfix=False), "策略和它的摘要对不上"),
    (lambda r: r.update(by="alice"), "不是人的批准"),
    (lambda r: r.update(decision="rejected"), "只会确认发布"),
    (lambda r: r.update(sha256="0" * 64), "提交和哈希对不上"),
])
@pytest.mark.tampers_state  # 直接改状态文件，伪造按策略的决定
def test_tampered_policy_records_do_not_count(outage, monkeypatch, tamper, expected):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    f = fix(ws)
    head = git(f.work, "rev-parse", "HEAD")
    record = forged(ws, head, FIX)
    tamper(record)
    write_status(ws, FIX, lambda s: s.update(state="awaiting_release") or s["approvals"].append(record))
    g3 = f.check("deploy")["G3"]
    assert g3["status"] == "fail" and any(expected in m for m in g3["messages"]), g3


@pytest.mark.tampers_state  # 直接改状态文件，伪造按策略的决定
def test_a_forged_decision_whose_facts_are_false_is_caught_before_release(outage, monkeypatch):
    """记录写得天衣无缝（来源确实是事故、条件都写着满足、是第一条确认），但事实不满足：复现测试在出问题的提交上也通过。
    G3 只做不运行测试的核对，看不出来；发布之前的重新判定拦住它，作废确认、回去重新确认。"""
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    f = fix(ws)
    plan = yaml.safe_load((ws.work / "changes" / CHG / "deploy-plan.yaml").read_text(encoding="utf-8"))
    plan["change_id"] = FIX
    (f.dir / "deploy-plan.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True, sort_keys=False), encoding="utf-8")
    f.commit_all(f"{FIX} 发布方案")
    commit_file(f.work, REPRO, "偷换复现测试", "test_ts01_repro -\n")
    head = git(f.work, "rev-parse", "HEAD")
    write_status(ws, FIX, lambda s: s.update(state="awaiting_release") or s["approvals"].append(forged(ws, head, FIX)))
    assert f.check("deploy")["G3"]["status"] == "pass"
    code, out = ws.run("deploy", "ready", "--change", FIX)
    assert code == 1 and "reproduced" in out and "也通过了" in out
    [result] = dispatch(ws, "--change", FIX)[0]["results"]
    assert not result["ok"] and "作废" in result["note"] and status_of(ws, FIX)["state"] == "in_progress"
    assert not (ws.root / ".aipm" / "live").exists()  # 没有发布


# ---------- D1：已发布以发布命令成功为准 ----------

@pytest.mark.parametrize("what", ["deploy", "health"])
def test_a_failed_hotfix_release_is_not_done(hotfix, monkeypatch, what):
    from test_deploy import write_release_plan  # noqa: F401
    release_hotfix(hotfix, monkeypatch)
    assert hotfix.run("approve", "--by", "alice")[0] == 0
    s = hotfix.status()
    assert (s["stage"], s["state"]) == ("deploy", "awaiting_release")  # 没有 maintain 阶段的通道：确认之后也还没完成
    assert hotfix.run("status")[0] == 0
    fail(hotfix, what)
    code, out = hotfix.run("deploy", "run", "--by", "alice")
    assert code == 1 and "已回滚" in out
    s = hotfix.status()
    assert (s["stage"], s["state"]) == ("deploy", "blocked") and "不再算已发布" in s["blocked_reason"]
    assert not list(hotfix.state.glob("candidates/CAND-*.yaml"))  # 没上线就没有复盘
    from aipm import health
    assert health.live_release(Project(hotfix.root)) is None
    assert (hotfix.root / ".aipm" / "worktrees" / CHG / "change").is_dir()  # 工作区保留
    assert "aipm resume" in s["blocked_reason"]
    fail(hotfix, what, False)
    assert hotfix.run("resume", "--reason", "环境修好了", "--by", "alice")[0] == 0
    assert hotfix.run("deploy", "run", "--by", "alice")[0] == 0
    assert hotfix.status()["state"] == "done"


def test_rolling_back_a_done_release_reopens_it(hotfix, monkeypatch):
    release_hotfix(hotfix, monkeypatch)
    assert hotfix.run("approve", "--by", "alice")[0] == 0 and hotfix.run("deploy", "run", "--by", "alice")[0] == 0
    assert hotfix.status()["state"] == "done"
    code, out = hotfix.run("rollback", "run", "--change", CHG, "--reason", "客户投诉", "--by", "alice")
    assert code == 0
    s = hotfix.status()
    assert (s["stage"], s["state"]) == ("deploy", "blocked") and s["blocked_reason"].startswith("已回滚：客户投诉")
    assert git(hotfix.root, "rev-parse", "--verify", f"refs/heads/chg/{CHG}")  # 分支在，文档和工作区找得回来


# ---------- 修复变更的 releaser：方案照事故那次的写，健康探测由引擎做 ----------

def fix_release_job(ws):
    from aipm import agents

    project = Project(ws.root)
    [job] = [j for j in agents.plan_change(project, project.change(FIX))[0] if j.role == "releaser"]
    return project, job


def test_the_fix_releaser_is_told_to_keep_the_release_plan_and_that_the_engine_probes(outage, monkeypatch):
    """真实演练里修复的 releaser 在发布后检查里加了健康探测，方案和事故那次的不同了，修复只能等人确认（审计记录 2026-12-03）。
    任务说明里写明两点：方案保持相同才能不经人确认发布，改了就等人；发布之后的健康探测由引擎做。只在事故的修复变更里写。"""
    from aipm import agents

    ws = outage
    assert agents._fix_release_lines(Project(ws.root).change(CHG)) == []  # 普通的变更不写
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    project, job = fix_release_job(ws)
    same, health = agents.FIX_PLAN_SAME.format(change=CHG), agents.FIX_PLAN_HEALTH
    assert same in job.details and health in job.details and job.details[0].startswith("这是引擎为事故 SIG-0001 自动建立的修复")
    assert f"（{CHG}）" in same and "只把变更号换成这一次的" in same and "写明原因" in same and "等人确认之后才执行" in same
    assert "不需要把健康探测加进发布后检查" in health
    assert same in agents.prompt_for(project, job) and "## 事故的修复" in agents.prompt_for(project, job)
    # 没有开按策略发布：方案怎么写都等人确认，不写第一点；健康探测照样由引擎做
    set_config(ws, "auto_release:\n  incident_hotfix: true", "auto_release:\n  incident_hotfix: false")
    assert health in fix_release_job(ws)[1].details and same not in fix_release_job(ws)[1].details
    # 照着写的方案满足 same_release_procedure（releaser 这个辅助函数就是照事故那次的方案只换变更号）
    set_config(ws, "auto_release:\n  incident_hotfix: false", "auto_release:\n  incident_hotfix: true")
    assert releaser(ws, monkeypatch)[0] == 0
    assert policy.procedure_problems(Project(ws.root).change(FIX), git(fix(ws).work, "rev-parse", "HEAD")) == []
