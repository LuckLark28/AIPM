"""批准时重新审查（03-workbench.md 9.4，02-engine.md 16.1）：先签名，独立审查通过之后才生效。

等人审批时，被独立审查过的内容（design 的 spec、architect 的技术方案）又改过：唯一没通过的闸门是“审查之后内容变了”时，
人仍然可以 aipm approve，签名绑定这时的内容；引擎只请审查者重新审查；审查通过、内容逐字节没变、签名仍然有效时，引擎用这次签名批准；
不通过或用不了就作废，回到等人处理。在临时目录的真实 git 仓库里跑。
"""
from __future__ import annotations

import json

import pytest
import yaml

from aipm import agents, cli, gates, guard, history, metrics, rereview, review
from aipm.repo import Project, sha256
from conftest import cached_state
from test_develop import CHG, ENV_VARS, DevWorkspace, git
from test_lanes import INVARIANT_AC, LITE_BODY, LITE_SC, MINOR_PLAN, MINOR_REST, repo
from test_signing import edit_status

# 三种情况：design（spec 审查，D4）；architect 的条件审批（feature 通道命中“方案规模较大”，A4）；
# minor 通道配成在技术方案出口审批（A4，这次批准同时绑定 intent.md 和 tech-plan.md）
EDITS = {
    "design": ("spec.md", "共三步", "共五步"),
    "architect": ("tech-plan.md", "新增引导页和跳转逻辑。", "新增引导页和跳转逻辑，跳转放在登录之后。"),
    "minor": ("tech-plan.md", "新增引导页和跳转逻辑。", "新增引导页和跳转逻辑，跳转放在登录之后。"),
}
STAGE = {"design": "design", "architect": "architect", "minor": "architect"}
KIND = {"design": "spec", "architect": "plan", "minor": "plan"}
GATE = {"design": "D4", "architect": "A4", "minor": "A4"}
EVIDENCE = {"spec": "spec.md", "plan": "tech-plan.md"}


def _build(ws: DevWorkspace, monkeypatch, case: str) -> None:
    repo(ws.root, monkeypatch)
    if case == "architect":  # feature 通道：任务数超过 1 就要人审批技术方案（条件审批）
        lanes = ws.root / "lanes.yaml"
        lanes.write_text(lanes.read_text(encoding="utf-8").replace("tasks_over: 8", "tasks_over: 1"), encoding="utf-8")
        git(ws.root, "commit", "-q", "-am", "方案超过 1 个任务就要人审批")
    if case == "minor":  # minor 配成在技术方案出口审批（[architect, deploy]）
        lanes = ws.root / "lanes.yaml"
        lanes.write_text(lanes.read_text(encoding="utf-8").replace("human_gates: [plan, deploy]", "human_gates: [architect, deploy]", 1),
                         encoding="utf-8")
        git(ws.root, "commit", "-q", "-am", "minor 在技术方案出口审批")
        assert cli.main(["new", "--title", "修正引导页跳转", "--lane", "minor", "--by", "alice"]) == 0
        ws.write_body("intent.md", LITE_BODY)
        ws.write_trace(success_criteria=LITE_SC)
        assert ws.run("submit")[0] == 0
        ws.write_body("tech-plan.md", MINOR_PLAN)
        ws.write_trace(acceptance_criteria=INVARIANT_AC, **MINOR_REST)
        ws.review_clean()
    else:
        assert cli.main(["new", "--title", "新手引导", "--by", "alice"]) == 0
        if case == "design":
            ws.to_design_filled()
            ws.review_pass("spec")
        else:
            ws.to_architect_filled()
    ws.commit_all("方案")
    code, out = ws.run("submit")
    assert code == 0, out
    assert (ws.status()["stage"], ws.status()["state"]) == (STAGE[case], "awaiting_approval"), out


def awaiting(tmp_path, monkeypatch, capsys, case: str) -> DevWorkspace:
    """等人审批的变更，独立审查已经通过。"""
    monkeypatch.chdir(tmp_path)
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    ws = DevWorkspace(tmp_path, capsys)
    cached_state(f"reapproval-{case}", tmp_path, lambda: _build(ws, monkeypatch, case))
    ws.case = case
    return ws


@pytest.fixture(params=["design", "architect", "minor"])
def any_stage(request, tmp_path, monkeypatch, capsys) -> DevWorkspace:
    return awaiting(tmp_path, monkeypatch, capsys, request.param)


@pytest.fixture
def design(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    return awaiting(tmp_path, monkeypatch, capsys, "design")


def edit(ws, case: str | None = None, new: str | None = None) -> None:
    """AI 在讨论里改了被审查的内容（并提交）。"""
    name, old, replacement = EDITS[case or ws.case]
    path = ws.dir / name
    text = path.read_text(encoding="utf-8")
    source = old if old in text else replacement
    path.write_text(text.replace(source, new or replacement), encoding="utf-8")
    ws.commit_all("讨论里改了方案")


def approve(ws, *extra) -> tuple[int, dict | str]:
    code, out = ws.run("approve", "--by", "alice", "--json", *extra)
    try:
        return code, json.loads(out)
    except ValueError:
        return code, out


def sign_after_edit(ws) -> dict:
    edit(ws)
    code, data = approve(ws)
    assert code == 0, data
    return data


def reviewer(ws, verdict: str = "pass") -> None:
    """审查者重新审查一轮：逐条给结论，结束这一轮。"""
    kind = KIND[ws.case]
    change = Project(ws.root).change(CHG)
    for item, _ in review.items(change, kind):
        extra = ("--note", "跳转放在登录之后和 intent 的场景不符") if verdict == "fail" else ()
        code, out = ws.run_as("reviewer", "review", "verdict", item, verdict, "--kind", kind, "--evidence", EVIDENCE[kind], *extra)
        assert code == 0, out
    code, out = ws.run_as("reviewer", "review", "done", "--kind", kind)
    assert code == 0, out


def dispatch(ws) -> list[dict]:
    code, out = ws.run("dispatch", "--json")
    assert code == 0, out
    return json.loads(out)["rounds"]


def planned(ws) -> list[dict]:
    code, out = ws.run("dispatch", "--dry-run", "--json")
    assert code == 0, out
    return json.loads(out)["rounds"][0]["jobs"]


def rereview_events(ws) -> list[dict]:
    return [e for e in history.read(Project(ws.root)) if e["type"] == "rereview"]


def audit_lines(ws) -> int:
    path = ws.state / "audit" / "human.jsonl"
    return len(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else 0


def inbox_types(ws) -> list[str]:
    code, out = ws.run("inbox", "--json")
    assert code == 0, out
    return [i["type"] for i in json.loads(out)["items"] if i.get("change_id") == CHG]


# ---------- 签名、等重新审查 ----------

def test_a_change_after_review_is_signed_and_waits_for_the_reviewer(any_stage):
    ws = any_stage
    stage, kind = STAGE[ws.case], KIND[ws.case]
    before = list(ws.status()["approvals"])
    edit(ws)
    assert ws.check()[GATE[ws.case]]["status"] == "fail"  # 审查之后内容变了：只有这一个闸门不过
    code, data = approve(ws)
    assert code == 0, data
    s = ws.status()
    # 状态仍是等审批，没有新的审批记录；另记一条“已签名，等重新审查”
    assert (s["stage"], s["state"], s["approvals"]) == (stage, "awaiting_approval", before)
    r = s["rereview"]
    assert (r["state"], r["stage"], r["review"], r["by"]) == ("waiting", stage, kind, "alice")
    names = ["intent.md", "tech-plan.md"] if ws.case == "minor" else [EDITS[ws.case][0]]  # minor 一次批两份
    assert r["artifacts"] == {n: sha256(ws.dir / n) for n in names}  # 签名绑定这时文档的内容
    payload = json.loads(r["signed"]["payload"])
    assert payload["action"] == "approve" and payload["artifacts"] == r["artifacts"] and payload["at"] == r["signed_at"]
    assert payload["after_review"] == {"review": kind, "fingerprint": review.fingerprint(Project(ws.root).change(CHG), kind)}
    assert data["state"] == "awaiting_approval" and data["rereview"]["by"] == "alice" and "signed" not in data["rereview"]
    # 引擎请了重新审查，标明是签名之后的那一次
    rec = review.load(Project(ws.root).change(CHG), kind)
    assert rec["status"] == "待审查" and rec["requested"]["rereview"] is True and rec["requested"]["by"] == "engine"
    [e] = rereview_events(ws)
    assert (e["event"], e["by"], e["stage"], e["review"], e["signed_at"]) == ("signed", "alice", stage, kind, r["signed_at"])


def test_other_failing_gates_refuse_as_before_and_record_no_signature(design):
    ws = design
    edit(ws)
    (ws.dir / "trace.yaml").write_text((ws.dir / "trace.yaml").read_text(encoding="utf-8").replace("注册后进入引导", "注册后进入引导页"),
                                       encoding="utf-8")
    spec = (ws.dir / "spec.md").read_text(encoding="utf-8").replace("- 预期结果：进入引导第一步\n", "")
    (ws.dir / "spec.md").write_text(spec, encoding="utf-8")  # 验收标准缺了预期结果：D2 不过
    ws.commit_all("改坏了")
    assert ws.check()["D2"]["status"] == "fail"
    lines = audit_lines(ws)
    code, out = ws.run("approve", "--by", "alice")
    assert code == 1 and "D2" in out and "D4" in out
    assert "rereview" not in ws.status() and audit_lines(ws) == lines  # 没有签名
    assert review.load(Project(ws.root).change(CHG), "spec")["status"] == "已完成"  # 也没有请审查


def test_never_reviewed_is_not_a_case_for_signing_first(design):
    """从来没审过（不是“审查之后又改了”）：照旧拒绝，不先签名。"""
    ws = design
    change = Project(ws.root).change(CHG)
    data = review.load(change, "spec")
    data.update(status="未开始", rounds=[], counted_from=0)
    review.save(change, data, "spec")
    code, out = ws.run("approve", "--by", "alice")
    assert code == 1 and "D4" in out and "rereview" not in ws.status()


def test_answering_open_questions_alone_still_approves_directly(tmp_path, monkeypatch, capsys):
    from test_open_questions import QID, SPEC_Q
    repo(tmp_path, monkeypatch)
    assert cli.main(["new", "--title", "新手引导", "--by", "alice"]) == 0
    ws = DevWorkspace(tmp_path, capsys)
    ws.to_design_filled()
    ws.write_body("spec.md", SPEC_Q)
    ws.review_pass("spec")  # 审查过带问题的版本
    ws.commit_all("spec")
    assert ws.run("submit")[0] == 0 and ws.status()["state"] == "awaiting_approval"
    code, out = ws.run("open-question", "resolve", QID, "--text", "要", "--change", CHG)
    assert code == 0, out
    assert ws.check()["D4"]["status"] == "pass"
    code, data = approve(ws)
    assert code == 0 and ws.status()["stage"] == "architect" and "rereview" not in ws.status()
    assert not rereview_events(ws)


def test_only_the_reviewer_is_launched_and_its_brief_does_not_mention_the_signature(any_stage):
    ws = any_stage
    sign_after_edit(ws)
    jobs = planned(ws)
    assert [(j["role"], j["kind"]) for j in jobs] == [("reviewer", "agent")]  # 不启动 designer、architect
    brief = "\n".join(jobs[0]["details"])
    assert "签名" not in brief and "alice" not in brief  # 审查者照常独立地审
    assert CHG not in inbox_types(ws) and "approval" not in inbox_types(ws)  # 不是在等人


def waited_for_rereview(ws) -> bool:
    """流转记录还原出的时间段里有“已签名、等重新审查”的一段（metrics.timeline）。"""
    return any(seg["rereview"] and seg["place"]["state"] == "awaiting_approval"
               for seg in metrics.timeline(history.read(Project(ws.root)), CHG)[0])


def test_review_passes_and_the_engine_approves_with_the_recorded_signature(any_stage):
    ws = any_stage
    stage, kind = STAGE[ws.case], KIND[ws.case]
    sign_after_edit(ws)
    waiting = ws.status()["rereview"]
    reviewer(ws, "pass")
    assert ws.status()["state"] == "awaiting_approval"  # 审查者结束一轮不触发批准
    [job] = planned(ws)
    assert (job["kind"], job["action"]) == ("engine", "rereview")
    dispatch(ws)
    s = ws.status()
    assert s["stage"] == ("develop" if stage == "architect" else "architect") and "rereview" not in s
    added = [a for a in s["approvals"] if a["stage"] == stage and a.get("after_review")]
    assert {a["artifact"]: a["sha256"] for a in added} == waiting["artifacts"]
    rounds = review.load(Project(ws.root).change(CHG), kind)["rounds"]
    for a in added:  # 签名就是那时记下的那一次，时间是签名的时间
        assert (a["by"], a["at"], a["signed"], a["decision"]) == ("alice", waiting["signed_at"], waiting["signed"], "approved")
        assert a["after_review"]["review"] == kind and a["after_review"]["round"] == len(rounds)
        assert a["after_review"]["fingerprint"] == waiting["fingerprint"] == rounds[-1]["fingerprint"]
    assert [e["event"] for e in rereview_events(ws)] == ["signed", "effective"]
    assert waited_for_rereview(ws)  # 指标从真实的流转记录里认出这段（27.3 的 rereview_wait_seconds）
    approvals = [e for e in history.read(Project(ws.root)) if e["type"] == "approval" and e.get("after_review")]
    assert approvals and approvals[-1]["actor"] == {"kind": "human", "name": "alice"}
    # G1、G3 在下一阶段照样核对它；aipm verify 的签名核对和流转记录的重放都通过
    checks = ws.check()
    assert checks["G1"]["status"] == "pass" and checks["G3"]["status"] == "pass", checks["G3"]
    code, out = ws.run("verify")
    assert code == 0, out


def test_review_fails_voids_the_signature_and_goes_back_to_the_human(any_stage):
    ws = any_stage
    stage, kind = STAGE[ws.case], KIND[ws.case]
    sign_after_edit(ws)
    before = list(ws.status()["approvals"])
    reviewer(ws, "fail")
    dispatch(ws)
    s = ws.status()
    assert (s["stage"], s["state"], s["approvals"]) == (stage, "awaiting_approval", before)
    r = s["rereview"]
    assert (r["state"], r["void_reason"]) == ("voided", "review_failed") and "signed" not in r
    assert "跳转放在登录之后和 intent 的场景不符" in r["void_detail"]
    assert planned(ws) == []  # 不启动起草的角色，等人
    items = [i for i in json.loads(ws.run("inbox", "--json")[1])["items"] if i.get("change_id") == CHG]
    [item] = [i for i in items if i["type"] == "approval"]
    assert item["detail"]["rereview"]["void_reason"] == "review_failed" and "不符" in item["detail"]["rereview"]["void_detail"]
    assert "不符" in "\n".join(review.lines(Project(ws.root).change(CHG), kind))  # 审查意见留着
    code, out = ws.run("approve", "--by", "alice")  # 现在没通过的是不满足的条目，不是“内容变了”：批准不了
    assert code == 1 and GATE[ws.case] in out and ws.status()["rereview"]["state"] == "voided"
    assert [e["event"] for e in rereview_events(ws)] == ["signed", "voided"] and rereview_events(ws)[-1]["reason"] == "review_failed"
    assert waited_for_rereview(ws)  # 指标从真实的流转记录里认出这段，作废之后又算等人（27.3）
    code, out = ws.run("status", "--change", CHG)
    assert "上一次签名已作废" in out and "重新审查没有通过" in out


# ---------- 签名之后到审查有结论之前 ----------

def test_a_document_change_while_waiting_voids_the_signature(design):
    ws = design
    sign_after_edit(ws)
    reviewer(ws, "pass")
    edit(ws, new="共七步")  # 审查结束之后、引擎处理之前又改了
    [job] = planned(ws)
    assert job["action"] == "rereview"
    dispatch(ws)
    s = ws.status()
    assert (s["stage"], s["state"], s["rereview"]["void_reason"]) == ("design", "awaiting_approval", "content_changed")
    assert not any(a["stage"] == "design" and a.get("after_review") for a in s["approvals"])


def test_a_change_before_the_review_ends_also_voids_it(design):
    ws = design
    sign_after_edit(ws)
    edit(ws, new="共七步")
    [job] = planned(ws)  # 内容已经和签名时不同：不再请审查者，引擎直接作废
    assert job["action"] == "rereview"
    dispatch(ws)
    assert ws.status()["rereview"]["void_reason"] == "content_changed"
    assert review.load(Project(ws.root).change(CHG), "spec")["status"] == "已完成"  # 引擎请的那次审查撤回了


@pytest.mark.tampers_state  # 直接改状态文件，模拟绕过引擎的改动
def test_the_waiting_signature_cannot_be_moved_to_other_content(design):
    """改了文档，再把等着的记录里的哈希、指纹改成新的内容（绕过引擎）：签名里写的是原来的内容，引擎核对不过，作废，不批准。"""
    ws = design
    sign_after_edit(ws)
    edit(ws, new="共七步")
    change = Project(ws.root).change(CHG)
    edit_status(ws, lambda s: s["rereview"].update(artifacts={"spec.md": sha256(ws.dir / "spec.md")},
                                                   fingerprint=review.fingerprint(change, "spec")))
    reviewer(ws, "pass")
    dispatch(ws)
    s = ws.status()
    assert s["stage"] == "design" and s["rereview"]["void_reason"] == "signature_invalid"
    assert not any(a.get("after_review") for a in s["approvals"])


@pytest.mark.tampers_state  # 直接改状态文件，模拟绕过引擎的改动
def test_g3_rejects_records_that_disagree_with_the_signed_after_review(design):
    ws = design
    sign_after_edit(ws)
    reviewer(ws, "pass")
    dispatch(ws)
    assert ws.check()["G3"]["status"] == "pass"
    # 去掉审查结论：签名说要等重新审查，记录里没有结论
    edit_status(ws, lambda s: [a.pop("after_review") for a in s["approvals"] if a.get("after_review")])
    g3 = ws.check()["G3"]
    assert g3["status"] == "fail" and any("要等重新审查通过才生效" in m for m in g3["messages"])
    code, out = ws.run("verify")
    assert code == 1 and "要等重新审查通过才生效" in out


@pytest.mark.tampers_state  # 直接改状态文件，模拟绕过引擎的改动
def test_g3_rejects_a_claimed_rereview_that_did_not_pass(design):
    ws = design
    sign_after_edit(ws)
    reviewer(ws, "pass")
    dispatch(ws)
    # 记录里的轮次指向一轮不是对这份内容的审查（第 1 轮审的是改之前的 spec）
    edit_status(ws, lambda s: [a["after_review"].update(round=1) for a in s["approvals"] if a.get("after_review")])
    g3 = ws.check()["G3"]
    assert g3["status"] == "fail" and any("重新审查的结论核对不过" in m for m in g3["messages"])
    # 一条普通的批准被加上审查结论：签名里没有
    def forge(s):
        for a in s["approvals"]:
            a.pop("after_review", None)
        s["approvals"][0]["after_review"] = {"review": "spec", "fingerprint": "x", "round": 2, "effective_at": "2026-01-01T00:00:00Z"}
    edit_status(ws, forge)
    g3 = ws.check()["G3"]
    assert any("签名里没有要等重新审查的内容" in m for m in g3["messages"])


def test_agents_cannot_approve_withdraw_or_settle(design, monkeypatch):
    ws = design
    sign_after_edit(ws)
    for argv in (("approve",), ("approve", "--withdraw", "--reason", "x")):
        code, out = ws.run_as("reviewer", *argv)
        assert code == 2 and "只能由人执行" in out
    who = guard.Who(Project(ws.root), "reviewer", CHG, None, ws.work, ws.work)
    for command in ("aipm approve", "aipm approve --withdraw --reason x", "aipm dispatch", "aipm reject --reason x"):
        assert guard.decide_bash(who, command) is not None, command
    # 起草的角色这时不能动审查记录（不能回应、不能请求），文档只读
    code, out = ws.run_as("designer", "review", "request", "--kind", "spec")
    assert code == 2 and "只有审查者" in out
    assert ws.status()["rereview"]["state"] == "waiting"


def test_a_second_approve_is_refused(design):
    ws = design
    sign_after_edit(ws)
    lines = audit_lines(ws)
    code, out = ws.run("approve", "--by", "bob")
    assert code == 2 and "正在等重新审查" in out and "--withdraw" in out
    assert ws.status()["rereview"]["by"] == "alice" and audit_lines(ws) == lines


def test_withdrawing_only_goes_back_to_waiting_for_approval(design):
    ws = design
    sign_after_edit(ws)
    code, out = ws.run("approve", "--withdraw", "--by", "alice")
    assert code == 2 and "--reason" in out
    code, data = approve(ws, "--withdraw", "--reason", "还要再讨论一下")
    assert code == 0 and data["withdrawn"] is True and data["state"] == "awaiting_approval", data
    s = ws.status()
    assert (s["state"], s["rereview"]["state"], s["rereview"]["void_reason"]) == ("awaiting_approval", "voided", "withdrawn")
    assert review.load(Project(ws.root).change(CHG), "spec")["status"] == "已完成"  # 请的重新审查撤回了
    assert planned(ws) == [] and "approval" in inbox_types(ws)  # 回到等人
    code, out = ws.run("approve", "--withdraw", "--reason", "再撤一次", "--by", "alice")
    assert code == 2 and "没有可撤回的" in out
    code, data = approve(ws)  # 讨论完了可以再签
    assert code == 0 and ws.status()["rereview"]["state"] == "waiting"
    assert [e.get("reason") for e in rereview_events(ws) if e["event"] == "voided"] == ["withdrawn"]


def test_reject_withdraws_the_signature_and_restarts_the_drafter(any_stage):
    ws = any_stage
    sign_after_edit(ws)
    code, out = ws.run("reject", "--by", "alice", "--reason", "方向不对，重写", "--json")
    data = json.loads(out)
    assert code == 0 and data["withdrew_signature"] is True
    s = ws.status()
    assert (s["state"], s["rereview"]["void_reason"]) == ("in_progress", "rejected")
    assert s["approvals"][-1]["decision"] == "rejected"
    assert review.load(Project(ws.root).change(CHG), KIND[ws.case])["status"] == "已完成"
    [job] = planned(ws)
    assert job["role"] == ("designer" if ws.case == "design" else "architect")
    assert any("方向不对，重写" in d for d in job["details"])


@pytest.mark.parametrize("how", ["suspend", "regress", "cancel", "lane", "stall"])
def test_leaving_the_wait_voids_the_signature(design, how):
    ws = design
    sign_after_edit(ws)
    if how == "suspend":
        assert ws.run("suspend", "--reason", "先放一放", "--by", "alice")[0] == 0
    elif how == "regress":
        assert ws.run("regress", "--to", "plan", "--reason", "需求要改", "--by", "alice")[0] == 0
    elif how == "cancel":
        assert ws.run("cancel", "--reason", "不做了", "--by", "alice")[0] == 0
    elif how == "lane":
        code, out = ws.run("lane", "set", "critical", "--reason", "影响面大", "--by", "alice")
        assert code == 0, out
    else:  # 审查者连续没有进展：暂停交给人
        job = agents.Job(f"{CHG}:reviewer:review-spec", "agent", "reviewer", CHG, ws.work, "独立审查：spec 对照 intent")
        agents.stall(Project(ws.root), job, 2)
    s = ws.status()
    reason = {"suspend": "suspended", "regress": "stage_changed", "cancel": "cancelled", "lane": "lane_changed", "stall": "paused"}[how]
    [e] = [e for e in rereview_events(ws) if e["event"] == "voided"]
    assert e["reason"] == reason
    if how in ("regress", "cancel"):
        assert "rereview" not in s  # 离开了这个阶段（或结束了）：记录一起去掉
    else:
        assert s["rereview"]["state"] == "voided" and s["rereview"]["void_reason"] == reason and "signed" not in s["rereview"]
    assert not any(a.get("after_review") for a in s["approvals"])


def test_resuming_a_suspension_lets_the_human_sign_again(design):
    ws = design
    sign_after_edit(ws)
    assert ws.run("suspend", "--reason", "先放一放", "--by", "alice")[0] == 0
    assert ws.run("resume", "--reason", "继续", "--by", "alice")[0] == 0
    s = ws.status()
    assert s["state"] == "awaiting_approval" and "rereview" not in s  # 新的一次等审批：作废的记录去掉
    # 引擎之前请的重新审查还没结束：人可以再签，接着用那次请求
    code, data = approve(ws)
    assert code == 0 and ws.status()["rereview"]["state"] == "waiting"
    reviewer(ws, "pass")
    dispatch(ws)
    assert ws.status()["stage"] == "architect"


def test_status_shows_who_signed_and_when(design):
    ws = design
    sign_after_edit(ws)
    code, out = ws.run("status", "--json", "--change", CHG)
    [row] = json.loads(out)["changes"]
    assert row["rereview"]["state"] == "waiting" and row["rereview"]["by"] == "alice" and row["rereview"]["signed_at"]
    code, out = ws.run("status", "--change", CHG)
    assert "已签名，等重新审查：alice" in out and "aipm approve --withdraw" in out


def test_open_questions_cannot_be_answered_while_waiting(design):
    ws = design
    sign_after_edit(ws)
    code, out = ws.run("open-question", "list", "--json")
    listed = json.loads(out)
    assert listed["can_resolve"] is False and "只读" in listed["why_not"]


def test_the_rereview_counts_as_a_review_round_and_is_not_blocked_by_the_limit(design):
    """重新审查算一轮。轮数已经用完时人签了名，照样请审查（是人要求的）；不通过时本来就回到人手里，不另外暂停。"""
    ws = design
    config = ws.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("max_review_rounds: 3", "max_review_rounds: 1"), encoding="utf-8")
    change = Project(ws.root).change(CHG)
    assert review.rounds(change, "spec") == 1
    sign_after_edit(ws)
    assert review.load(change, "spec")["status"] == "待审查"
    reviewer(ws, "fail")
    assert review.rounds(change, "spec") == 2
    dispatch(ws)
    s = ws.status()
    assert (s["state"], s["rereview"]["void_reason"]) == ("awaiting_approval", "review_failed")


def test_a_failing_rereview_with_rounds_left_is_counted_too(design):
    ws = design
    change = Project(ws.root).change(CHG)
    sign_after_edit(ws)
    reviewer(ws, "pass")
    assert review.rounds(change, "spec") == 2


# ---------- 其余阶段不变 ----------

def test_plan_and_deploy_approvals_are_unchanged(tmp_path, monkeypatch, capsys):
    """plan 的 intent 没有独立审查，deploy 批准的是提交：闸门不过照旧拒绝，不先签名。"""
    monkeypatch.chdir(tmp_path)
    repo(tmp_path, monkeypatch)
    assert cli.main(["new", "--title", "新手引导", "--by", "alice"]) == 0
    ws = DevWorkspace(tmp_path, capsys)
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0 and ws.status()["state"] == "awaiting_approval"
    intent = (ws.dir / "intent.md").read_text(encoding="utf-8").replace("注册后一分钟内完成第一次有效操作。", "")
    (ws.dir / "intent.md").write_text(intent, encoding="utf-8")
    code, out = ws.run("approve", "--by", "alice")
    assert code == 1 and "P1" in out and "rereview" not in ws.status(), out
    for stage in ("plan", "develop", "deploy", "maintain"):
        assert rereview.kind_for(stage) is None
    results = [gates.Result("R5", "发布方案", "fail", ["x"], owned={"review": ["x"]})]
    assert cli._rereview_kind(Project(ws.root).change(CHG), "deploy", results) is None


def test_forge_approvals_keep_the_old_rule(design):
    """代码托管平台上的批准（经桥接签名）不走先签名后审查：照旧拒绝。"""
    ws = design
    edit(ws)
    change = Project(ws.root).change(CHG)
    calls = []

    def signer(action, payload, stage):
        calls.append(action)
        raise AssertionError("不该签名")

    code, data, text = cli._approve(change, change.status, cli._forge_args("平台批准"), signer)
    assert code == 1 and "D4" in text and not calls and "rereview" not in ws.status()


def test_yaml_status_stays_valid_through_the_whole_cycle(design):
    """作废、去掉、再签：status.yaml 每次都符合 schema（save_status 核对），流转记录每行符合格式（conftest 核对）。"""
    ws = design
    sign_after_edit(ws)
    approve(ws, "--withdraw", "--reason", "再想想")
    approve(ws)
    reviewer(ws, "pass")
    dispatch(ws)
    s = yaml.safe_load((ws.state_dir / "status.yaml").read_text(encoding="utf-8"))
    assert s["stage"] == "architect"
    assert [e["event"] for e in rereview_events(ws)] == ["signed", "voided", "signed", "effective"]
