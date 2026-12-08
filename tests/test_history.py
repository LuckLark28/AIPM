"""流转记录（审查报告 F1、F2、F3）：一份完整、持久、只追加的记录，写在状态分支的 agents/events.jsonl。

逐条核对 02-engine.md 第 18 节的不变量：保存状态的地方产生记录、只追加、不是第二个事实来源、并发不丢不串、
能说清是谁、不破坏已有的使用者、agent 写不了、路径能串起来。每个测试之后的重放核对在 conftest.py 的 _record_matches_state。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

from aipm import cli, guard, history, permissions
from aipm.repo import AipmError, Project
from conftest import PLAN_BODY, SPEC_BODY, TRACE_AC, TRACE_REST, TRACE_SC, record_problems
from test_cr import as_agent, new_cr, widen_scope
from test_deploy import deploying, set_config, write_release_plan  # noqa: F401
from test_develop import CHG, DevWorkspace, ENV_VARS, commit_file, dev, git, started  # noqa: F401
from test_dispatch import dispatch
from test_incident import FIX, incident_and_rollback, merge, outage, releaser, scope_and_work  # noqa: F401

SRC = str(Path(__file__).resolve().parents[1] / "src")


def rows(ws) -> list[dict]:
    return history.read(Project(ws.root))


def new_rows(ws, before: int) -> list[dict]:
    return rows(ws)[before:]


def places(events: list[dict], cid: str) -> list[str]:
    """只用记录还原一个变更走过的位置。"""
    out = []
    for e in events:
        if e.get("change") == cid and e["type"] == "created":
            out.append(f"{e['to']['stage']}/{e['to']['state']}")
        elif e.get("change") == cid and e["type"] == "transition":
            out.append(f"{e['to']['stage']}/{e['to']['state']}")
    return out


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)


def history_json(ws, cid: str) -> dict:
    code, out = ws.run("history", "--change", cid, "--json")
    assert code == 0, out
    return json.loads(out)


@pytest.fixture
def git_project(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    """一个 git 仓库里的空项目（状态在状态分支上）。"""
    monkeypatch.chdir(tmp_path)
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    git(tmp_path, "init", "-q", "-b", "main")
    assert cli.main(["init"]) == 0
    config = tmp_path / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace('test: ""', 'test: "test -f src/onboarding/impl.txt"')
                      .replace("  skip: false", "  skip: true"), encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return DevWorkspace(tmp_path, capsys)


# ---------- 8. 路径能串起来 ----------

def test_signal_to_candidate_to_change_to_release_from_the_record_alone(git_project, monkeypatch):
    ws = git_project
    assert ws.run("signal", "ingest", "--type", "feedback", "--summary", "注册后不知道做什么", "--source", "工单")[0] == 0
    ws.as_role(monkeypatch, "triager")
    assert ws.run("candidate", "new", "--title", "新手引导", "--signal", "SIG-0001", "--problem", "p", "--proposal", "q")[0] == 0
    ws.as_role(monkeypatch, None)
    from test_candidate_docs import draft_candidate  # planner 起草候选的需求文档，人批准它：一次建变更并批准需求（第 28 节）
    from conftest import INTENT_BODY
    assert draft_candidate(ws, "CAND-0001", INTENT_BODY)[0] == 0
    code, out = ws.run("candidate", "approve", "CAND-0001", "--by", "alice", "--reason", "值得做")
    assert code == 0, out
    ws.write_body("spec.md", SPEC_BODY)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    ws.write_body("tech-plan.md", PLAN_BODY)
    ws.write_trace(**TRACE_REST)
    ws.review_clean()
    ws.commit_all("上游文档")
    assert ws.run("submit")[0] == 0 and ws.run("develop", "start")[0] == 0
    ws.finish_all_work(monkeypatch)
    assert ws.run("develop", "merge")[0] == 0
    ws.review_pass("code")  # develop 出口的独立代码审查（审查报告 C1）
    code, out = ws.run("submit")
    assert code == 0 and ws.status()["stage"] == "deploy", out
    write_release_plan(ws)
    ws.commit_all("发布方案")
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "bob")[0] == 0
    code, out = ws.run("deploy", "run", "--by", "alice")
    assert code == 0, out

    data = history_json(ws, CHG)
    events = data["events"]
    assert data["changes"] == [CHG] and {"SIG-0001", "CAND-0001"} <= set(data["objects"]) and data["unrecorded_before"] == {}
    kinds = [(e["type"], e.get("subject") or e.get("change")) for e in events]
    # 来源信号 → 候选（引用信号） → 候选被批准成了 CHG-0001 → 变更建立（引用信号）
    signal = kinds.index(("signal", "SIG-0001"))
    cand_created = next(i for i, e in enumerate(events) if e["type"] == "candidate" and e.get("created"))
    approved = next(i for i, e in enumerate(events) if e["type"] == "candidate" and CHG in (e.get("refs") or {}).get("changes", []))
    created = kinds.index(("created", CHG))
    drafted = next(i for i, e in enumerate(events) if e["type"] == "candidate" and not e.get("created")
                   and "'to': 'drafted'" in str((e.get("fields") or {}).get("doc")))
    assert signal < cand_created < drafted < created < approved
    assert events[cand_created]["refs"]["signals"] == ["SIG-0001"] and events[created]["refs"]["signals"] == ["SIG-0001"]
    # 每个阶段、每个状态：只靠记录还原
    assert places(events, CHG) == ["plan/in_progress", "plan/awaiting_approval", "design/in_progress", "design/awaiting_approval",
                                   "architect/in_progress", "develop/in_progress", "deploy/in_progress", "deploy/awaiting_approval",
                                   "deploy/awaiting_release", "maintain/in_progress"]
    assert places(events, CHG)[-1] == f"{ws.status()['stage']}/{ws.status()['state']}"
    # 人的每个审批都有时间和人；发布有提交
    # 批准候选就是批准它的需求文档：一次签名（落在候选上），不再单独批准一次需求
    humans = [(e["action"], e.get("subject"), e["actor"]["name"]) for e in events if e["type"] == "human"]
    assert humans == [("approve", "CAND-0001", "alice"), ("approve", None, "alice"), ("approve", None, "bob"), ("deploy", None, "alice")]
    release = next(e for e in events if e["type"] == "release")
    commit = ws.status()["releases"][0]["commit"]
    assert release["ok"] and release["actor"] == {"kind": "human", "name": "alice"}
    approval = next(e for e in events if e["type"] == "approval" and e["stage"] == "deploy")
    assert approval["commit"] == commit and approval["refs"]["commits"] == [commit] and approval["actor"]["name"] == "bob"
    last = next(e for e in reversed(events) if e["type"] == "transition")
    assert last["why"] == "发布命令成功、发布后检查通过" and last["actor"]["name"] == "alice"
    # 出阶段的每次闸门运行（F3）都有结果和当时的提交
    submits = [e for e in events if e["type"] == "gates" and e["purpose"] == "submit"]
    assert [e["stage"] for e in submits] == ["plan", "design", "architect", "develop", "deploy"]
    assert all(e["passed"] for e in submits) and all(len(e["commit"]) == 40 for e in submits)
    assert any(r["id"] == "V1" and r["status"] == "pass" for r in submits[3]["results"])
    # 给人看的文字版原样列出
    text = ws.run("history", "--change", CHG)[1]
    assert "feature plan/in_progress → feature plan/awaiting_approval" in text and "人 alice" in text and "SIG-0001" in text


def test_release_incident_rollback_fix_and_original_closed_from_the_record_alone(outage, monkeypatch):
    ws = outage
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    assert releaser(ws, monkeypatch)[0] == 0
    [result] = dispatch(ws, "--change", FIX)[0]["results"]
    assert result["ok"], result["note"]

    for start in (CHG, FIX):  # 从原变更或修复变更出发，串起来的是同一条路径
        data = history_json(ws, start)
        assert data["changes"] == [CHG, FIX] and "SIG-0001" in data["objects"]
    events = data["events"]
    # 原变更：发布 → 被回滚、回到 deploy 暂停 → 修复上线后由引擎收尾
    orig = places(events, CHG)
    assert orig[-3:] == ["maintain/in_progress", "deploy/blocked", "maintain/in_progress"]
    assert places(events, FIX) == ["develop/in_progress", "deploy/in_progress", "deploy/awaiting_release", "deploy/done"]
    i = lambda pred: next(n for n, e in enumerate(events) if pred(e))
    first_release = i(lambda e: e["type"] == "release" and e["change"] == CHG)
    incident = i(lambda e: e["type"] == "incident")
    reopened = i(lambda e: e["type"] == "transition" and e["change"] == CHG and e["to"]["state"] == "blocked")
    rollback = i(lambda e: e["type"] == "rollback")  # 回滚命令成功、变更回到 deploy 之后记下回滚
    fix_created = i(lambda e: e["type"] == "created" and e["change"] == FIX)
    fix_release = i(lambda e: e["type"] == "release" and e["change"] == FIX)
    closed = i(lambda e: e["type"] == "transition" and e["change"] == CHG and e["from"]["state"] == "blocked")
    assert first_release < incident < reopened < rollback < fix_created < fix_release < closed
    # 谁：健康探测和调度器是引擎；修复变更里的角色是角色
    assert events[rollback]["actor"] == {"kind": "engine"} and events[reopened]["actor"] == {"kind": "engine"}
    assert events[fix_created]["actor"] == {"kind": "engine"} and events[fix_created]["refs"]["changes"] == [CHG]
    assert events[closed]["actor"] == {"kind": "engine"} and FIX in events[closed]["why"]
    roles = {e["actor"].get("name") for e in events if e.get("change") == FIX and e["actor"]["kind"] == "role"}
    assert {"architect", "dev", "test", "releaser"} <= roles
    # 按策略的确认：审批记录是引擎的；发布之前的重新判定和合并后的提交都有闸门结果（F3）
    policy = next(e for e in events if e["type"] == "approval" and e.get("via") == "policy")
    assert policy["actor"] == {"kind": "engine"} and policy["change"] == FIX and policy["policy"]
    purposes = [(e["stage"], e["purpose"]) for e in events if e["type"] == "gates" and e["change"] == FIX]
    assert ("develop", "submit") in purposes and ("deploy", "submit") in purposes and ("deploy", "release_recheck") in purposes
    # 事故的后续记录：每次变化都有一条，结局是已修复
    followups = [e for e in events if e["type"] == "followup"]
    assert followups[0]["created"] and any("fixed" in json.dumps(e["fields"], ensure_ascii=False) for e in followups)
    assert ws.run("verify")[0] == 0


def test_chain_does_not_pull_in_unrelated_changes(git_project, monkeypatch):
    ws = git_project
    assert ws.run("new", "--title", "无关的变更", "--by", "alice")[0] == 0
    assert ws.run("signal", "ingest", "--type", "feedback", "--summary", "关于 CHG-0001 的反馈", "--source", "s", "--change", CHG)[0] == 0
    ws.as_role(monkeypatch, "triager")
    assert ws.run("candidate", "new", "--title", "t", "--signal", "SIG-0001", "--problem", "p", "--proposal", "q",
                  "--related-change", CHG)[0] == 0
    ws.as_role(monkeypatch, None)
    from test_candidate_docs import draft_candidate
    from conftest import INTENT_BODY
    assert draft_candidate(ws, "CAND-0001", INTENT_BODY)[0] == 0
    assert ws.run("candidate", "approve", "CAND-0001", "--by", "alice")[0] == 0
    data = history_json(ws, "CHG-0002")
    # 来源信号说的是 CHG-0001：信号本身在路径上，CHG-0001 的流转不在
    assert data["changes"] == ["CHG-0002"] and "SIG-0001" in data["objects"]
    assert not any(e.get("change") == CHG and e["type"] in ("created", "transition") for e in data["events"])


# ---------- 1. 不靠记性：保存状态的地方产生记录 ----------

def test_saving_the_status_is_what_records_the_transition(ws):
    change = Project(ws.root).change(CHG)
    before = len(rows(ws))
    with change.locked_status() as status:  # 任何代码路径，只要用 save_status 写，就有记录
        status["state"], status["blocked_reason"] = "blocked", "测试：从库里直接暂停"
    [e] = new_rows(ws, before)
    assert (e["type"], e["from"]["state"], e["to"]["state"], e["why"]) == ("transition", "in_progress", "blocked", "测试：从库里直接暂停")
    with change.locked_status() as status:  # 没有阶段变化的保存：记一条 update，写明哪些字段怎么变的
        status["blocked_reason"] = "换了个说法"
    [e] = new_rows(ws, before + 1)
    assert e["type"] == "update" and e["fields"] == {"blocked_reason": {"from": "测试：从库里直接暂停", "to": "换了个说法"}}
    with change.locked_status():  # 什么都没变：不记
        pass
    assert len(rows(ws)) == before + 2
    assert record_problems(ws.root) == []


@pytest.mark.tampers_state
def test_replay_catches_a_status_changed_behind_the_engines_back(ws):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    path = ws.state_dir / "status.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data.update(stage="design", state="in_progress")  # 绕过引擎把阶段往前改
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    code, out = ws.run("verify")
    assert code == 1 and "从记录重放到的是 feature plan/awaiting_approval，status.yaml 里是 feature design/in_progress" in out
    # 之后引擎照常写：记录如实从文件里的状态开始，中间那一段没有记录，重放时指出来
    assert ws.run("cancel", "--reason", "x", "--by", "alice")[0] == 0
    assert any("中间有没记下的变化" in p for p in history.replay_problems(Project(ws.root)))


# ---------- 2. 只追加 ----------

@pytest.mark.tampers_state  # 改了、删了记录
def test_verify_finds_committed_lines_rewritten_or_truncated(git_project):
    ws = git_project
    assert ws.run("new", "--title", "x", "--by", "alice")[0] == 0
    assert ws.run("cancel", "--reason", "不做了", "--by", "alice")[0] == 0
    code, out = ws.run("verify")
    assert code == 0 and "对照状态分支的" in out and "核对了只追加" in out
    events = ws.state / "agents" / "events.jsonl"
    original = events.read_bytes()

    events.write_bytes(original[: len(original) // 2])  # 截断（还没提交）
    code, out = ws.run("verify")
    assert code == 1 and "已提交的记录被改过、删过或截断了" in out

    lines = original.decode().splitlines(keepends=True)
    lines[0] = lines[0].replace("x", "y")  # 改一行已有的，并提交到状态分支（绕过引擎）
    events.write_text("".join(lines), encoding="utf-8")
    git(ws.state, "commit", "-qam", "改记录")
    code, out = ws.run("verify")
    assert code == 1 and "改动了已有的记录（原来第 1 行起的 1 行）" in out

    events.write_text("".join(lines[1:]), encoding="utf-8")  # 删掉第一行，提交
    git(ws.state, "commit", "-qam", "删记录")
    assert "不是只在末尾追加" in ws.run("verify")[1]


def test_appending_after_a_half_written_line_starts_a_new_line(git_project):
    ws = git_project
    assert ws.run("new", "--title", "x", "--by", "alice")[0] == 0
    events = ws.state / "agents" / "events.jsonl"
    with events.open("a", encoding="utf-8") as f:
        f.write('{"type": "写到一半')  # 进程在写到一半时被杀
    assert ws.run("cancel", "--reason", "x", "--by", "alice")[0] == 0
    data = events.read_text(encoding="utf-8").splitlines()
    half = data.index('{"type": "写到一半') + 1  # 半行原样保留，后面的记录另起一行
    assert json.loads(data[half])["type"] == "human" and data[half:] and all(json.loads(line) for line in data[half:])
    problems, _ = history.append_only_problems(Project(ws.root))
    assert problems == [f"第 {half} 行不是一条完整的记录"]


# ---------- 3. 不是第二个事实来源；和状态一起写 ----------

def test_record_and_status_are_written_together_or_not_at_all(git_project, monkeypatch):
    ws = git_project
    assert ws.run("new", "--title", "x", "--by", "alice")[0] == 0
    before_status, before_rows = ws.status(), len(rows(ws))

    def broken(project, entries):
        raise AipmError("模拟：写不了流转记录")

    with monkeypatch.context() as m:
        m.setattr(history, "append", broken)
        code, out = ws.run("cancel", "--reason", "不做了", "--by", "alice")
    assert code == 2 and "写不了流转记录" in out
    assert ws.status() == before_status and len(rows(ws)) == before_rows  # 状态没变，命令失败，没有悄悄继续
    assert not list(ws.state_dir.glob(".*.tmp"))

    assert ws.run("cancel", "--reason", "不做了", "--by", "alice")[0] == 0
    files = git(ws.state, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert "agents/events.jsonl" in files and f"changes/{CHG}/status.yaml" in files  # 同一次状态提交
    assert git(ws.state, "status", "--porcelain") == ""


def test_a_command_that_fails_after_writing_says_so(ws, monkeypatch):
    original = cli.cmd_signal_ingest

    def write_then_fail(args):
        original(args)
        raise AipmError("模拟：写完状态之后出错")

    monkeypatch.setattr(cli, "cmd_signal_ingest", write_then_fail)
    before = len(rows(ws))
    assert ws.run("signal", "ingest", "--type", "feedback", "--summary", "x", "--source", "s")[0] == 2
    created, failed = new_rows(ws, before)
    assert created["type"] == "signal" and created["subject"] == "SIG-0001"
    assert failed["type"] == "command_failed" and failed["op"] == created["op"] and "模拟" in failed["why"]


def test_a_command_that_finished_with_a_negative_result_is_not_recorded_as_an_error(ws, monkeypatch):
    """2026-12-03 的演练里：designer 的 aipm submit 因为独立审查还没做（D4）没有通过，记录里写的是“意料之外的错误”。"""
    original = cli.cmd_signal_ingest

    def write_then_say_no(args):
        original(args)
        return cli.EXIT_NO

    monkeypatch.setattr(cli, "cmd_signal_ingest", write_then_say_no)
    before = len(rows(ws))
    assert ws.run("signal", "ingest", "--type", "feedback", "--summary", "x", "--source", "s")[0] == 1
    created, failed = new_rows(ws, before)
    assert failed["type"] == "command_failed" and failed["op"] == created["op"] and failed["code"] == 1
    assert "结果是否定的" in failed["why"] and "意料之外" not in failed["why"]


@pytest.mark.tampers_state  # 清空了记录
def test_engine_decisions_do_not_read_the_record(ws):
    """记录被清空也不影响引擎的判断：状态文件才是依据。"""
    ws.to_plan_filled()
    (ws.state / "agents" / "events.jsonl").write_text("", encoding="utf-8")
    code, out = ws.run("submit")
    assert code == 0 and ws.status()["state"] == "awaiting_approval"
    assert ws.run("approve", "--by", "alice")[0] == 0 and ws.status()["stage"] == "design"


# ---------- 4. 并发不丢、不串 ----------

WRITER = """
import os, sys
sys.path.insert(0, {src!r})
from aipm import history
from aipm.repo import Project
project = Project(__import__("pathlib").Path({root!r}))
for n in range({count}):
    history.record(project, "probe", writer=sys.argv[1], n=n, padding="x" * (n * 97 % 5000))
"""

FLIPPER = """
import sys
sys.path.insert(0, {src!r})
from aipm.repo import Project
change = Project(__import__("pathlib").Path({root!r})).change("CHG-0001")
for n in range({count}):
    with change.locked_status() as s:
        s["state"], s["blocked_reason"] = ("blocked", f"{{sys.argv[1]}} 第 {{n}} 次") if s["state"] == "in_progress" else ("in_progress", None)
"""


def test_concurrent_writers_lose_nothing_and_do_not_interleave(ws):
    root, count = str(ws.root), 40
    before = len(rows(ws))
    procs = [subprocess.Popen([sys.executable, "-c", WRITER.format(src=SRC, root=root, count=count), f"p{i}"]) for i in range(6)]
    threads = [threading.Thread(target=lambda i=i: [history.record(Project(ws.root), "probe", writer=f"t{i}", n=n)
                                                    for n in range(count)]) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(p.wait(timeout=120) == 0 for p in procs)
    raw = (ws.state / "agents" / "events.jsonl").read_text(encoding="utf-8").splitlines()
    parsed = [json.loads(line) for line in raw]  # 每一行都完整
    got = sorted((e["writer"], e["n"]) for e in parsed[before:])
    assert got == sorted((w, n) for w in [*(f"p{i}" for i in range(6)), *(f"t{i}" for i in range(4))] for n in range(count))


def test_concurrent_status_updates_are_recorded_in_order(ws):
    root, count = str(ws.root), 25
    procs = [subprocess.Popen([sys.executable, "-c", FLIPPER.format(src=SRC, root=root, count=count), f"p{i}"]) for i in range(4)]
    assert all(p.wait(timeout=120) == 0 for p in procs)
    transitions = [e for e in rows(ws) if e["type"] == "transition"]
    assert len(transitions) == 4 * count
    assert record_problems(ws.root) == []  # 重放每一步都接得上，最后等于 status.yaml


# ---------- 5. 能说清是谁 ----------

def test_who_is_the_engine_assigned_role_the_signer_or_unsigned(ws, monkeypatch):
    ws.to_plan_filled()
    before = len(rows(ws))
    assert ws.run("new", "--title", "人建的", "--by", "mallory")[0] == 0  # 没有签名：--by 写什么都只是“没有签名的命令”
    created = next(e for e in new_rows(ws, before) if e["type"] == "created")
    assert created["actor"] == {"kind": "unsigned"} and "mallory" not in json.dumps(created, ensure_ascii=False)

    monkeypatch.setenv("AIPM_ROLE", "planner")
    monkeypatch.setenv("AIPM_CHANGE", CHG)
    before = len(rows(ws))
    assert ws.run("submit", "--change", CHG)[0] == 0
    assert {e["actor"]["name"] for e in new_rows(ws, before)} == {"planner"}
    before = len(rows(ws))
    code, out = ws.run("approve", "--change", CHG, "--by", "alice")  # 角色冒充不了人
    assert code == 2 and len(rows(ws)) == before
    monkeypatch.delenv("AIPM_ROLE")
    monkeypatch.delenv("AIPM_CHANGE")

    before = len(rows(ws))
    assert ws.run("approve", "--change", CHG, "--by", "bob")[0] == 0  # 同一把密钥登记了 alice 和 bob：--by 从中选
    fresh = new_rows(ws, before)
    assert {json.dumps(e["actor"]) for e in fresh} == {json.dumps({"kind": "human", "name": "bob"})}
    human = next(e for e in fresh if e["type"] == "human")
    audit = [json.loads(line) for line in (ws.state / "audit" / "human.jsonl").read_text(encoding="utf-8").splitlines()]
    import hashlib
    assert human["audit"] == hashlib.sha256(audit[-1]["signature"].encode()).hexdigest()[:16]  # 只存摘要，对照人的动作日志
    text = (ws.state / "agents" / "events.jsonl").read_text(encoding="utf-8")
    assert "BEGIN SSH SIGNATURE" not in text and os.environ["AIPM_SIGNING_KEY"] not in text and '"payload"' not in text


def test_long_outputs_are_clipped(started, monkeypatch):
    set_config(started, 'test: "test -f src/onboarding/impl.txt && test -f tests/unit/onboarding/case.txt"',
               "test: \"python3 -c 'print(\\\"错\\\" * 5000); raise SystemExit(1)'\"")
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    assert started.run("submit")[0] == 1
    gate = [e for e in rows(started) if e["type"] == "gates"][-1]
    v2 = next(r for r in gate["results"] if r["id"] == "V2")
    assert v2["status"] == "fail" and "截断" in v2["note"] and len(v2["note"]) < 260
    assert max(len(s) for e in rows(started) for s in strings(e)) < 400


# ---------- 6. 不破坏已有的使用者 ----------

@pytest.mark.legacy_record
def test_old_format_records_are_read_as_they_are_and_nothing_is_made_up(ws):
    old = [{"at": "2026-01-01T00:00:00Z", "type": "session", "change": CHG, "role": "planner", "ok": True, "progressed": True},
           {"at": "2026-01-01T00:01:00Z", "type": "pause", "change": CHG, "why": "旧的暂停"}]
    (ws.state / "agents" / "events.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in old), encoding="utf-8")
    data = history_json(ws, CHG)
    assert data["unrecorded_before"] == {CHG: "2026-01-01T00:00:00Z"} and data["events"] == old
    text = ws.run("history", "--change", CHG)[1]
    assert "2026-01-01T00:00:00Z 之前的流转没有记录" in text and "—（旧格式）" in text
    assert ws.run("cancel", "--reason", "x", "--by", "alice")[0] == 0
    events = history_json(ws, CHG)["events"]
    assert not any(e["type"] == "created" for e in events)  # 不补造
    assert events[:2] == old and events[-1]["type"] in ("transition", "human")
    assert ws.run("verify")[0] == 0  # 从第一条有记录的流转开始重放
    assert json.loads(ws.run("stats", "--json")[1])["events"] == len(events)
    assert "旧的暂停" in "\n".join(json.loads(ws.run("stats", "--json")[1])["attention"])


def test_history_of_everything_and_of_an_unknown_change(ws):
    code, out = ws.run("history", "--json")
    assert code == 0 and json.loads(out)["events"][0]["type"] == "created"
    assert ws.run("history", "--change", "CHG-0099")[0] == 2


# ---------- 7. agent 写不了它 ----------

def test_no_role_can_touch_the_record(started):
    project = Project(started.root)
    target = started.state / "agents" / "events.jsonl"
    roles = yaml.safe_load((started.root / "aipm.yaml").read_text(encoding="utf-8"))["roles"]
    for role in roles:
        work = started.wt(role) if role in ("dev", "test", "e2e") else started.work
        d = permissions.decide(project, work, role, CHG, None, target)
        assert not d.allowed and "引擎状态" in d.reason, role
        w = guard.Who(project, role, CHG, None, work, work)
        for command in (f"echo x >> {target}", f"cat {target}", f"git -C {started.state} log", f"cd {started.state} && git status",
                        "aipm history", f"cp /dev/null {target}"):
            assert guard.decide_bash(w, command) is not None, (role, command)
        assert guard.decide_read(w, "Read", {"file_path": str(target)}) is not None, role


# ---------- F3：闸门的每次运行 ----------

def test_gate_runs_the_engine_acts_on_are_recorded_and_looks_are_not(started, monkeypatch):
    before = len(rows(started))
    started.check()  # 只是看一眼
    assert dispatch(started, "--dry-run") is not None  # 调度器决定启动谁时也跑闸门：不记，也不写任何状态
    assert len(rows(started)) == before
    # 落实变更请求时的核对
    as_agent(started, monkeypatch, "dev", "task", "start", "T-01")
    assert new_cr(started, monkeypatch)[0] == 0
    assert as_agent(started, monkeypatch, "reviewer", "cr", "resolve", "CR-001", "--accept", "--reason", "合理")[0] == 0
    widen_scope(started)
    assert as_agent(started, monkeypatch, "architect", "cr", "apply", "CR-001")[0] == 0
    gate = next(e for e in new_rows(started, before) if e["type"] == "gates")
    assert (gate["stage"], gate["purpose"], gate["passed"], gate["actor"]) == ("architect", "cr_apply", True, {"kind": "role", "name": "architect"})
    assert gate["commit"] == git(started.work, "rev-parse", "HEAD")
    crs = [e for e in new_rows(started, before) if e["type"] == "cr"]
    assert crs[0]["created"] and crs[0]["subject"] == f"{CHG}/CR-001" and crs[0]["actor"]["name"] == "dev"
    assert [e["actor"]["name"] for e in crs[1:]] == ["reviewer", "architect"]


# ---------- 交互：回滚、作废、重试 ----------

def test_rollback_of_a_done_change_and_a_withdrawn_release_are_recorded(deploying):
    ws = deploying
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    before = len(rows(ws))
    assert ws.run("reject", "--reason", "先不发", "--by", "bob")[0] == 0  # 撤回一次已确认、还没执行的发布
    fresh = new_rows(ws, before)
    t = next(e for e in fresh if e["type"] == "transition")
    assert (t["from"]["state"], t["to"]["state"], t["actor"]["name"], t["why"]) == ("awaiting_release", "in_progress", "bob", "bob 驳回 deploy：先不发")
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    assert ws.run("deploy", "run", "--by", "alice")[0] == 0
    before = len(rows(ws))
    assert ws.run("rollback", "run", "--reason", "线上报错", "--by", "alice")[0] == 0
    t = next(e for e in new_rows(ws, before) if e["type"] == "transition")
    assert (t["from"]["stage"], t["to"]["stage"], t["to"]["state"]) == ("maintain", "deploy", "blocked") and "已回滚" in t["why"]
    assert ws.run("resume", "--reason", "查过了，再发一次", "--by", "alice")[0] == 0
    t = [e for e in rows(ws) if e["type"] == "transition"][-1]
    assert (t["to"]["state"], t["why"]) == ("awaiting_release", "发布确认仍然有效，回到等待发布")


# ---------- 人的每个动作都有时间和人 ----------

def test_every_human_action_is_recorded_with_who_and_when(ws):
    from aipm import agents
    from conftest import INTENT_BODY
    ws.write_body("intent.md", INTENT_BODY.replace("- [x] 引导能否跳过？可以", "- [ ] 引导能否跳过？"))
    ws.write_trace(success_criteria=TRACE_SC)
    assert ws.run("submit")[0] == 0
    assert any("待定问题要由人回答" in r for r in ws.status()["approval_reasons"])
    ws.write_body("intent.md", INTENT_BODY)  # 人回答了问题，再批准
    before = len(rows(ws))
    assert ws.run("approve", "--by", "alice")[0] == 0
    t = next(e for e in new_rows(ws, before) if e["type"] == "transition")
    assert any("待定问题要由人回答" in r for r in t["settled"]) and t["actor"]["name"] == "alice"

    assert ws.run("regress", "--to", "plan", "--reason", "需求要重写", "--by", "bob")[0] == 0
    assert ws.run("lane", "set", "critical", "--reason", "影响支付", "--by", "alice")[0] == 0
    agents.pause(Project(ws.root), CHG, "测试：引擎暂停", "看看")
    assert ws.run("resume", "--reason", "看过了", "--by", "bob")[0] == 0
    assert ws.run("cancel", "--reason", "不做了", "--by", "alice")[0] == 0
    events = rows(ws)
    humans = [(e["action"], e["actor"]["name"], e.get("why")) for e in events if e["type"] == "human"]
    assert humans[-5:] == [("approve", "alice", None), ("regress", "bob", "需求要重写"), ("lane", "alice", "影响支付"),
                           ("resume", "bob", "看过了"), ("cancel", "alice", "不做了")]
    assert all(e["at"] for e in events)
    fmt = lambda p: f"{p['lane']} {p['stage']}/{p['state']}"
    moves = [(fmt(e["from"]), fmt(e["to"]), e["actor"].get("name", e["actor"]["kind"]), e["why"])
             for e in events if e["type"] == "transition"]
    i = next(n for n, m in enumerate(moves) if m[0] == "feature plan/awaiting_approval")
    assert moves[i][1:3] == ("feature design/in_progress", "alice")
    assert moves[i + 1:] == [
        ("feature design/in_progress", "feature plan/in_progress", "bob", "需求要重写"),
        ("feature plan/in_progress", "critical plan/in_progress", "alice", "通道 feature → critical：影响支付"),
        ("critical plan/in_progress", "critical plan/blocked", "engine", "测试：引擎暂停"),
        ("critical plan/blocked", "critical plan/in_progress", "bob", "看过了"),
        ("critical plan/in_progress", "critical plan/cancelled", "alice", "alice 取消：不做了")]
