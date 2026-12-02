"""人的操作要有 agent 拿不到的凭据（审批人的 SSH 密钥签名），记录下来的审批之后每次过闸门、发布之前都重新核对。"""
from __future__ import annotations

import json

import pytest
import yaml

from aipm import agents
from aipm.repo import Project
from pathlib import Path
from conftest import register_approvers, signing_key
from test_develop import CHG, git, dev, started  # noqa: F401
from test_deploy import deploying, write_release_plan  # noqa: F401


def status_file(ws):
    return ws.state_dir / "status.yaml"


def edit_status(ws, fn) -> None:
    data = yaml.safe_load(status_file(ws).read_text(encoding="utf-8"))
    fn(data)
    status_file(ws).write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def test_approval_records_carry_a_signature_that_verifies(ws):
    ws.to_design()
    a = ws.status()["approvals"][-1]
    payload = json.loads(a["signed"]["payload"])
    assert a["by"] == "alice" and payload["action"] == "approve" and payload["change"] == CHG and payload["stage"] == "plan"
    assert payload["artifacts"]["intent.md"] == a["sha256"] and "BEGIN SSH SIGNATURE" in a["signed"]["signature"]
    assert ws.check()["G3"]["status"] == "pass"
    code, out = ws.run("verify")
    assert code == 0 and "没有发现问题" in out
    audit = (ws.state / "audit" / "human.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(audit) == 1 and json.loads(audit[0])["by"] == "alice"


def test_no_key_no_approval(ws, monkeypatch):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    monkeypatch.delenv("AIPM_SIGNING_KEY")
    code, out = ws.run("approve", "--by", "alice")
    assert code == 2 and "--key" in out and "AIPM_SIGNING_KEY" in out
    assert ws.status()["state"] == "awaiting_approval"
    # 在 agent 会话里一样拿不到：环境变量里没有角色也不行，没有密钥就做不了人的操作
    assert ws.run("approve", "--key", str(ws.root / "nope"))[0] == 2


def test_key_of_someone_not_registered_is_refused(ws, monkeypatch):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    other, _ = signing_key("stranger")
    code, out = ws.run("approve", "--key", str(other))
    assert code == 2 and "没有登记" in out and ws.status()["state"] == "awaiting_approval"
    code, out = ws.run("approve", "--by", "carol")  # 名字由密钥决定，--by 只能从登记的名字里选
    assert code == 2 and "和签名的密钥不符" in out


def test_approver_can_only_do_what_they_are_allowed(tmp_path, monkeypatch, capsys):
    from conftest import Workspace
    from aipm import cli
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIPM_ROLE", raising=False)
    assert cli.main(["init"]) == 0
    config = tmp_path / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    _, pub = signing_key()
    start = text.index("  approvers:")
    end = text.index("\n# ", start)
    config.write_text(text[:start] + f'  approvers:\n    - name: pm\n      key: "{pub}"\n      can: [approve:plan]\n' + text[end:],
                      encoding="utf-8")
    assert cli.main(["new", "--title", "x", "--by", "pm"]) == 0
    ws = Workspace(tmp_path, capsys)
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    assert ws.run("approve")[0] == 0 and ws.status()["approvals"][-1]["by"] == "pm"
    from conftest import SPEC_BODY, TRACE_AC
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0
    code, out = ws.run("approve")
    assert code == 2 and "没有被授权执行 approve" in out
    assert "没有被授权" in ws.run("reject", "--reason", "x")[1]


def test_forged_approval_written_into_the_state_file_does_not_count(ws):
    ws.to_design()
    # 直接往状态文件里写一条审批（例如有人绕过引擎改了状态分支）：没有签名
    edit_status(ws, lambda s: s["approvals"].append({**{k: v for k, v in s["approvals"][-1].items() if k != "signed"},
                                                     "stage": "design", "artifact": "spec.md", "by": "alice"}))
    result = ws.check()["G3"]
    assert result["status"] == "fail" and any("没有签名" in m for m in result["messages"])
    code, out = ws.run("verify")
    assert code == 1 and "不算数" in out
    assert "不算数" in ws.run("status")[1]


def test_changing_what_was_signed_breaks_the_signature(ws):
    ws.to_design()
    edit_status(ws, lambda s: s["approvals"][-1].update(sha256="0" * 64))  # 改记录里的文档版本
    assert any("签名里没有" in m for m in ws.check()["G3"]["messages"])
    edit_status(ws, lambda s: s["approvals"][-1].update(sha256=json.loads(s["approvals"][-1]["signed"]["payload"])["artifacts"]["intent.md"]))
    assert ws.check()["G3"]["status"] == "pass"

    def tamper(s):  # 改被签的内容本身
        signed = s["approvals"][-1]["signed"]
        signed["payload"] = signed["payload"].replace('"stage":"plan"', '"stage":"design"')
    edit_status(ws, tamper)
    assert any("签名和内容对不上" in m for m in ws.check()["G3"]["messages"])

    def other_name(s):
        s["approvals"][-1]["by"] = "mallory"
    edit_status(ws, other_name)
    assert any("不是 aipm.yaml 里登记的审批人" in m for m in ws.check()["G3"]["messages"])


@pytest.mark.tampers_state  # 直接改状态文件，模拟绕过引擎的改动
def test_skipping_a_human_gate_by_editing_the_state_is_caught(ws):
    ws.to_plan_filled()
    edit_status(ws, lambda s: s.update(stage="design"))  # 没有批准就把阶段改成 design
    result = ws.check()["G3"]
    assert result["status"] == "fail" and any("plan 阶段要人批准，但没有任何审批记录" in m for m in result["messages"])


@pytest.mark.tampers_state  # 直接改状态文件，模拟绕过引擎的改动
def test_a_forged_release_confirmation_is_not_deployed(deploying):
    d = deploying
    head = git(d.work, "rev-parse", "HEAD")
    edit_status(d, lambda s: s.update(state="awaiting_release", stage="deploy") or s["approvals"].append(
        {"stage": "deploy", "artifact": "release", "commit": head, "sha256": "a" * 64, "decision": "approved",
         "by": "alice", "at": "2026-01-01T00:00:00Z", "comment": ""}))
    code, out = d.run("deploy", "ready", "--change", CHG)
    assert code == 1 and "审批记录核对不过" in out, out
    code, out = d.run("deploy", "run", "--change", CHG, "--by", "alice")
    assert code == 2 and "不能发布" in out


def test_agent_sessions_cannot_do_human_things(ws, monkeypatch):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    monkeypatch.setenv("AIPM_ROLE", "planner")
    code, out = ws.run("approve", "--by", "alice")
    assert code == 2 and "只能由人执行" in out
    # 去掉角色也没用：没有角色就是在以人的身份行事，人的身份只认签名
    monkeypatch.delenv("AIPM_ROLE")
    monkeypatch.delenv("AIPM_SIGNING_KEY")
    for argv in (["approve"], ["reject", "--reason", "x"], ["resume", "--reason", "x"], ["cancel", "--reason", "x"],
                 ["regress", "--to", "plan", "--reason", "x"], ["lane", "set", "critical", "--reason", "x"]):
        code, out = ws.run(*argv)
        assert code == 2 and ("签名" in out or "--key" in out), (argv, out)


def test_mixed_commands_without_a_role_need_a_signature(started, monkeypatch):
    monkeypatch.delenv("AIPM_SIGNING_KEY")
    code, out = started.run("task", "done", "T-01")  # 人可以改任何角色的任务：要签名
    assert code == 2 and "--key" in out
    started.as_role(monkeypatch, "dev")
    assert started.run("task", "done", "T-01")[0] == 0  # 角色做自己的事不用签名


def test_unsigned_mode_is_explicit_and_loud(tmp_path, monkeypatch, capsys):
    from conftest import Workspace
    from aipm import cli
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIPM_ROLE", raising=False)
    monkeypatch.delenv("AIPM_SIGNING_KEY")
    assert cli.main(["init"]) == 0
    config = tmp_path / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("  signing: required", "  signing: off"), encoding="utf-8")
    assert cli.main(["new", "--title", "x", "--by", "alice"]) == 0
    ws = Workspace(tmp_path, capsys)
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    code, out = ws.run("approve", "--by", "alice")
    assert code == 0 and "没有签名" in out and "警告" in out
    assert "signed" not in ws.status()["approvals"][-1] and ws.check()["G3"]["status"] == "pass"
    assert "未启用签名" in ws.run("verify")[1]


def test_no_registered_approver_means_no_human_actions(tmp_path, monkeypatch, capsys):
    from aipm import cli
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIPM_ROLE", raising=False)
    assert cli.main(["init"]) == 0
    config = tmp_path / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    start = text.index("  approvers:")
    config.write_text(text[:start] + "  approvers: []\n" + text[text.index("\n# ", start) + 1:], encoding="utf-8")
    assert cli.main(["new", "--title", "x", "--by", "alice"]) == 0
    capsys.readouterr()
    assert cli.main(["cancel", "--reason", "x"]) == 2
    assert "还没有登记任何审批人" in capsys.readouterr().err


def test_outbox_never_runs_commands_as_a_human(started, monkeypatch):
    """待办箱在会话自己的目录里，会话写得到：没有角色的、人的命令、冒充别的角色的，一律不执行。"""
    outbox = started.wt("test") / ".aipm" / "outbox.jsonl"
    outbox.parent.mkdir(parents=True, exist_ok=True)
    entries = [{"argv": ["approve"], "role": None, "change": CHG}, {"argv": ["resume", "--reason", "x"], "role": "test", "change": CHG},
               {"argv": ["task", "done", "T-01"], "role": "dev", "change": CHG},
               {"argv": ["task", "done", "T-02", "--change", "CHG-0002"], "role": "test", "change": CHG}]
    outbox.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    done = agents.drain(Project(started.root), lambda argv: (0, "ran"))
    assert [d["ok"] for d in done] == [False, False, False, False]
    assert "人的命令不经过待办箱" in done[0]["output"] and "不是 agent 能运行的命令" in done[1]["output"]
    assert "不能代 dev" in done[2]["output"] and "只能对 CHG-0001" in done[3]["output"]


def test_test_results_reported_by_agents_are_not_verified_passes(started, monkeypatch):
    started.as_role(monkeypatch, "dev")
    assert started.run("test", "result", "TS-01", "pass")[0] == 0
    assert started.status()["tests"]["TS-01"]["status"] == "pending"  # 只有引擎在 V7 通过时记“已核对通过”


def test_register_helper_keeps_two_names_on_one_key(ws):
    text = (ws.root / "aipm.yaml").read_text(encoding="utf-8")
    assert "name: alice" in text and "name: bob" in text
    register_approvers(ws.root / "aipm.yaml")  # 已经登记过，不重复
    assert (ws.root / "aipm.yaml").read_text(encoding="utf-8") == text


# ---------- 第二轮 ----------

@pytest.mark.tampers_state  # 直接改状态文件，模拟绕过引擎的改动
def test_engine_marked_records_can_only_supersede(ws):
    """不带签名、标成引擎写的批准不算数：via: engine 只能是“作废”。"""
    ws.to_design_filled()
    ws.review_pass("spec")  # design 出口的独立审查（审查报告 C2）
    assert ws.run("submit")[0] == 0
    from aipm.repo import sha256
    digest = sha256(ws.dir / "spec.md")
    edit_status(ws, lambda s: (s["approvals"].append({"stage": "design", "artifact": "spec.md", "sha256": digest, "decision": "approved",
                                                       "by": "mallory", "at": "2026-01-01T00:00:00Z", "via": "engine"}),
                               s.update(stage="architect", state="in_progress")))
    checks = ws.check()
    assert checks["G0"]["status"] == "pass" and checks["G3"]["status"] == "fail"
    assert any("不会写“approved”" in m for m in checks["G3"]["messages"])
    # 没有 via 的“作废”同样不算数：只有引擎写作废
    edit_status(ws, lambda s: s["approvals"][-1].update(decision="superseded", via=None) or s["approvals"][-1].pop("via"))
    assert any("只能由引擎写" in m for m in ws.check()["G3"]["messages"])


def _applied_cr(ws, requires_human: bool, resolution_extra: dict | None = None) -> None:
    """一个已经落实、改了 tech-plan.md 的变更请求，和引擎因它记下的批准（via: cr）。"""
    from aipm.repo import sha256
    digest = sha256(ws.dir / "tech-plan.md")
    cr = {"id": "CR-001", "change_id": CHG, "raised_by": "dev", "raised_at": "2026-01-01T00:00:00Z", "blocking_tasks": [],
          "target": "contract", "claim": "x", "evidence": [{"ref": "spec.md", "quote": "y"}], "proposed_change": "z", "level": "L2",
          "breaking": True, "requires_human": requires_human, "status": "applied",
          "resolution": {"decision": "accepted", "decided_by": "reviewer", "decided_at": "2026-01-01T00:00:00Z", "reason": "r",
                         "applied_at": "2026-01-01T00:00:00Z", "applied_files": {f"changes/{CHG}/tech-plan.md": digest},
                         **(resolution_extra or {})}}
    folder = ws.state_dir / "change-requests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "CR-001.yaml").write_text(yaml.safe_dump(cr, allow_unicode=True), encoding="utf-8")
    edit_status(ws, lambda s: s["approvals"].append({"stage": "architect", "artifact": "tech-plan.md", "sha256": digest,
                                                     "decision": "approved", "by": "architect", "at": "2026-01-01T00:00:00Z",
                                                     "comment": "CR-001", "via": "cr"}))


def test_change_request_approvals_that_needed_a_human_must_trace_to_a_signature(ws):
    import argparse
    from aipm import signing
    ws.to_architect_filled()
    _applied_cr(ws, requires_human=False)  # L1、可兼容的 L2：按协议由 reviewer 裁决，不要签名
    assert ws.check()["G3"]["status"] == "pass"
    _applied_cr(ws, requires_human=True)   # 需要人裁决的：追不到签名就不算数
    assert any("追不到人的有效签名" in m for m in ws.check()["G3"]["messages"])
    project = Project(ws.root)
    _, signed = signing.human(project, argparse.Namespace(by="alice", key=None), "cr",
                              {"change": CHG, "cr": "CR-001", "op": "resolve", "accept": True})
    _applied_cr(ws, requires_human=True, resolution_extra={"decided_by": "alice", "signed": signed})
    assert ws.check()["G3"]["status"] == "pass"
    # 签名是别的请求的，或者把裁决人改成别人：不算数
    _applied_cr(ws, requires_human=True, resolution_extra={"decided_by": "bob", "signed": signed})
    assert ws.check()["G3"]["status"] == "pass"  # bob 和 alice 是同一把密钥登记的两个名字，签名对 bob 也成立
    _, other = signing.human(project, argparse.Namespace(by="alice", key=None), "cr",
                             {"change": CHG, "cr": "CR-002", "op": "resolve", "accept": True})
    _applied_cr(ws, requires_human=True, resolution_extra={"decided_by": "alice", "signed": other})
    assert any("追不到人的有效签名" in m for m in ws.check()["G3"]["messages"])


def test_approver_list_is_never_read_from_a_file_others_can_replace(ws, tmp_path):
    """审批人名单每次从主检出的 aipm.yaml 现写，经管道交给 ssh-keygen，不落在临时目录里给别人换。"""
    import tempfile
    ws.to_design()
    before = set(Path(tempfile.gettempdir()).glob("aipm-signers-*"))
    assert ws.check()["G3"]["status"] == "pass"
    assert set(Path(tempfile.gettempdir()).glob("aipm-signers-*")) == before
    # 用自己的密钥签一条批准，冒充 alice：签名人不在名单里，不算数
    from aipm import signing
    stranger, _ = signing_key("mallory")
    record = ws.status()["approvals"][-1]
    payload = record["signed"]["payload"]
    forged = signing._sign(str(stranger), payload)
    edit_status(ws, lambda s: s["approvals"][-1]["signed"].update(signature=forged))
    assert any("签名和内容对不上" in m for m in ws.check()["G3"]["messages"])
