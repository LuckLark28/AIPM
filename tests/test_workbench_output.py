"""给工作台客户端的输出（03-workbench.md 第 8 节；client/README.md“引擎输出的缺口”）：
status --json 里每个变更的通道走哪些阶段（lane_stages）、每个阶段的文档文件名和文档目录（docs）；
check --json 里现在批准会不会走“先签名、重新审查通过后生效”（approve_after_review，9.4）。客户端据此显示，不自己重复引擎的规则。"""
from __future__ import annotations

import json

from aipm import gates
from test_develop import CHG
from test_reapproval import design, edit  # noqa: F401


def status_row(ws) -> dict:
    code, out = ws.run("status", "--json", "--change", ws.change)
    assert code == 0, out
    [row] = json.loads(out)["changes"]
    return row


def check_json(ws) -> dict:
    _, out = ws.run("check", "--json", "--change", ws.change)
    return json.loads(out)


def test_status_gives_the_lane_stages_and_where_the_documents_are(ws):
    row = status_row(ws)
    assert row["lane"] == "feature"
    assert row["lane_stages"] == ["plan", "design", "architect", "develop", "deploy", "maintain"]
    # 不在 git 仓库里：没有工作区，文档就在项目目录的 changes/<变更>/ 下
    assert row["docs"]["dir"] == f"changes/{ws.change}" and (ws.root / row["docs"]["dir"] / "intent.md").is_file()
    assert row["docs"]["files"] == {stage: list(names) for stage, names in gates.STAGE_ARTIFACTS.items()}
    # 和 status --all 的一样
    code, out = ws.run("status", "--json", "--all")
    assert json.loads(out)["changes"][0]["docs"] == row["docs"]


def test_lane_stages_follow_the_projects_lanes_yaml(ws):
    lanes = ws.root / "lanes.yaml"
    text = lanes.read_text(encoding="utf-8")
    lanes.write_text(text.replace("stages: [plan, design, architect, develop, deploy, maintain]", "stages: [plan, design, develop]", 1),
                     encoding="utf-8")
    row = status_row(ws)
    assert row["lane_stages"] == ["plan", "design", "develop"]
    assert set(row["docs"]["files"]) == {"plan", "design"}  # 只列这条通道走的、有文档的阶段


def test_in_a_git_repository_the_documents_are_in_the_change_workspace(design):
    ws = design
    row = status_row(ws)
    assert row["docs"]["dir"] == f".aipm/worktrees/{CHG}/change/changes/{CHG}"
    assert (ws.root / row["docs"]["dir"] / "spec.md").is_file()
    code, out = ws.run("cancel", "--reason", "不做了", "--by", "alice")
    assert code == 0, out
    # 取消之后工作区收掉了，主检出里也没有：文档只在变更分支上
    assert status_row(ws)["docs"]["dir"] is None


def test_check_says_whether_approving_now_waits_for_a_rereview(design):
    ws = design
    data = check_json(ws)
    assert data["passed"] is True and data["approve_after_review"] is None
    edit(ws)  # 审查之后又改了 spec：唯一没通过的是 D4
    data = check_json(ws)
    assert data["passed"] is False and [c["id"] for c in data["checks"] if c["status"] == "fail"] == ["D4"]
    assert data["approve_after_review"] == "spec"
    code, out = ws.run("approve", "--by", "alice", "--json")
    assert code == 0 and json.loads(out)["rereview"]["state"] == "waiting"
    # 已经签名、在等重新审查：再批准会被拒绝，不说“批准后会重新审查”
    assert check_json(ws)["approve_after_review"] is None


def test_other_failing_checks_mean_approval_is_refused(design):
    ws = design
    edit(ws)
    path = ws.dir / "spec.md"
    path.write_text(path.read_text(encoding="utf-8").replace("- 预期结果：进入引导第一步\n", ""), encoding="utf-8")  # D2 不过
    ws.commit_all("改坏了")
    data = check_json(ws)
    assert data["passed"] is False and "D2" in {c["id"] for c in data["checks"] if c["status"] == "fail"}
    assert data["approve_after_review"] is None
