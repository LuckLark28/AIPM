"""需求候选带需求文档（03-workbench.md 9.10，02-engine.md 第 28 节）。

- 调度器为每个候选启动 planner，它在 .aipm/candidates/<候选>/ 里起草，用 aipm candidate draft 交给引擎，引擎存到状态分支上候选的旁边。
- planner 只能写这一个候选的两份文件；主检出只读。
- 候选的需求文档起草好之前不能批准；批准一次签名建变更并批准需求，之后不再启动 planner，起草的费用转到变更上。
- 批量批准各自独立；否决留着文档、不再起草；合并后留下的重写、被合并的丢弃；hotfix 的复盘沿用引擎的初稿。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from aipm import agents, cli, guard, history, md, permissions, reqdoc
from aipm.repo import Project
from conftest import INTENT_BODY, TRACE_SC
from test_develop import DevWorkspace, commit_file, git  # noqa: F401
from test_dispatch import AIPM, calls, dispatch, planned, use_agents
from test_lanes import HOTFIX, LITE_BODY, LITE_SC, hotfix, repo  # noqa: F401
from test_maintain import cand, ingest, new_candidate, release_hotfix

OPEN_QUESTION = INTENT_BODY.replace("- [x] 引导能否跳过？可以", "- [ ] 引导能否跳过？\n  - 候选：可以\n  - 候选：不可以\n  - AI 的建议：可以")
LITE_CONFIRMED = LITE_BODY.replace("## 5. AI 做的假设", """## 4. 确认不触及

- [x] 不修改 `contracts/`
- [x] 不新增验收标准
- [x] 不涉及认证、支付、数据迁移、合规相关路径

## 5. AI 做的假设""")
# 冒充 planner：把测试准备好的两份文件放进起草的目录，交给引擎
PLANNER = ('cp "$AIPM_STATE_ROOT/.aipm/fake/intent.md" intent.md && cp "$AIPM_STATE_ROOT/.aipm/fake/trace.yaml" trace.yaml && '
           f'{AIPM} candidate draft "$AIPM_CANDIDATE" --lane feature --reason "按来源信号，影响面中等"')


def draft_candidate(ws, cid: str, body: str = INTENT_BODY, sc=None, lane: str = "feature", reason: str = "按来源信号") -> tuple[int, str]:
    """不经过调度器，像 planner 那样起草并交给引擎（角色、候选的身份在 finally 里恢复）。"""
    folder = reqdoc.prepare_work_dir(Project(ws.root), cid)
    text = (folder / "intent.md").read_text(encoding="utf-8")
    front = text[: len(text) - len(md.split_front_matter(text)[1])]
    (folder / "intent.md").write_text(front + body, encoding="utf-8")
    (folder / "trace.yaml").write_text(reqdoc.TRACE_HEADER + yaml.safe_dump({"success_criteria": TRACE_SC if sc is None else sc},
                                                                            allow_unicode=True, sort_keys=False), encoding="utf-8")
    return as_planner(ws, cid, "candidate", "draft", cid, "--lane", lane, "--reason", reason)


def as_planner(ws, cid: str | None, *argv: str) -> tuple[int, str]:
    saved = {k: os.environ.get(k) for k in ("AIPM_ROLE", "AIPM_CANDIDATE")}
    os.environ["AIPM_ROLE"] = "planner"
    os.environ.pop("AIPM_CANDIDATE", None) if cid is None else os.environ.__setitem__("AIPM_CANDIDATE", cid)
    try:
        return ws.run(*argv)
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def run_json(ws, *argv) -> tuple[int, dict]:
    ws.capsys.readouterr()
    code = cli.main([*argv, "--json"])
    out = ws.capsys.readouterr()
    assert out.out.strip(), out.err
    return code, json.loads(out.out)


def a_candidate(ws, summary: str = "引导太长", title: str = "引导流程太长", extra=()) -> str:
    code, out = new_candidate(ws, ingest(ws, summary, type="metrics"), title=title, extra=extra)
    assert code == 0, out
    return out.split("已创建 ", 1)[1].split()[0]


def fake_doc(ws, body: str = INTENT_BODY, sc=None) -> None:
    fake = ws.root / ".aipm" / "fake"
    fake.mkdir(parents=True, exist_ok=True)
    (fake / "intent.md").write_text(body, encoding="utf-8")
    (fake / "trace.yaml").write_text(yaml.safe_dump({"success_criteria": TRACE_SC if sc is None else sc}, allow_unicode=True), encoding="utf-8")


def doc(ws, cid: str) -> dict:
    return run_json(ws, "candidate", "show", cid)[1]["doc"]


def inbox_item(ws, cid: str) -> dict:
    items = run_json(ws, "inbox")[1]["items"]
    return next(i for i in items if i["key"].endswith(f":{cid}"))


@pytest.fixture
def proj(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    repo(tmp_path, monkeypatch)
    return DevWorkspace(tmp_path, capsys)


# ---------- 起草 ----------

def test_dispatcher_starts_a_planner_per_candidate_and_stores_the_doc_next_to_it(ws):
    cid = a_candidate(ws)
    assert cand(ws, cid)["doc"]["state"] == "not_started"
    [job] = [j for j in dispatch(ws, "--dry-run")[0]["jobs"] if j["role"] == "planner"]
    assert (job["change_id"], job["candidate"], job["action"]) == (None, cid, "candidate_doc")
    assert job["key"] == f"project:planner:{cid}" and job["reason"] == f"起草候选 {cid} 的需求文档"
    assert Path(job["cwd"]) == ws.root / ".aipm" / "candidates" / cid
    assert any("多位用户反馈引导步骤太多" in d for d in job["details"]) and any(f"aipm candidate draft {cid}" in d for d in job["details"])
    assert any("SIG-0001（metrics）：引导太长" in d for d in job["details"])

    use_agents(ws, {"planner": PLANNER})
    fake_doc(ws)
    [result] = [r for r in dispatch(ws, "--role", "planner")[0]["results"] if r.get("candidate") == cid]
    assert result["ok"] and result["progressed"], result
    [call] = [c for c in calls(ws) if c[0] == "planner"]
    assert call[1] == "" and Path(call[2]).resolve() == (ws.root / ".aipm" / "candidates" / cid).resolve()
    # 存在状态分支上候选的旁边，doc 记状态、通道、谁、哈希
    stored = ws.state / "candidates" / cid
    assert "首周留存" in (stored / "intent.md").read_text(encoding="utf-8")
    assert yaml.safe_load((stored / "trace.yaml").read_text(encoding="utf-8")) == {"success_criteria": TRACE_SC}
    meta = cand(ws, cid)["doc"]
    assert meta["state"] == "drafted" and meta["lane"] == "feature" and meta["by"] == "planner"
    assert meta["lane_reason"] == "按来源信号，影响面中等"
    from aipm.repo import sha256
    assert meta["intent_sha256"] == sha256(stored / "intent.md") and meta["trace_sha256"] == sha256(stored / "trace.yaml")
    # 起草的目录里有两种模板做参考
    assert (ws.root / ".aipm" / "candidates" / cid / "templates" / "intent-lite.md").is_file()
    # 起草好了：不再启动
    assert not [j for j in planned(ws) if j[1] == "planner"]
    # 流转记录：起草中 → 已起草；会话的埋点记着是哪个候选，费用记在项目上、另记一份属于这个候选
    changes = [e for e in history.read(Project(ws.root)) if e["type"] == "candidate" and e.get("subject") == cid and not e.get("created")]
    states = [e["fields"]["doc"]["state"]["to"] for e in changes if "state" in ((e.get("fields") or {}).get("doc") or {})]
    assert states[-2:] == ["drafting", "drafted"]
    [session] = [e for e in agents.events(Project(ws.root)) if e["type"] == "session" and e.get("candidate") == cid]
    assert session["role"] == "planner" and session.get("change") is None
    state = agents.load_state(Project(ws.root))
    assert state["_candidate_cost"][cid]["sessions"] == 1 and state["_unmetered"]["project"]["sessions"] >= 1


def test_candidate_draft_is_checked_before_it_is_stored(ws):
    cid = a_candidate(ws)
    code, out = draft_candidate(ws, cid, body="# 只有一个标题\n", sc=[])
    assert code == 1 and "没有存下" in out and "P1" in out
    assert cand(ws, cid)["doc"]["state"] == "not_started" and not (ws.state / "candidates" / cid).exists()
    code, out = draft_candidate(ws, cid, sc=[{"id": "SC-1", "statement": "x"}], lane="minor")  # 完整的 intent 按 minor 核对：P1 不过
    assert code == 1
    # 待定问题可以还有：那是给人回答的
    code, out = draft_candidate(ws, cid, OPEN_QUESTION)
    assert code == 0, out
    assert cand(ws, cid)["doc"]["state"] == "drafted" and "1 个待定问题" in out


def test_only_the_planner_for_that_candidate_can_hand_in_its_doc(ws):
    first, second = a_candidate(ws), a_candidate(ws, "支付慢", "支付提速")
    reqdoc.prepare_work_dir(Project(ws.root), first)
    for cid, argv in ((second, ("candidate", "draft", first, "--lane", "feature", "--reason", "x")),  # 别的候选的 planner
                      (None, ("candidate", "draft", first, "--lane", "feature", "--reason", "x"))):  # 没有候选的 planner
        code, out = as_planner(ws, cid, *argv)
        assert code == 2 and "只由引擎为" in out
    code, out = ws.run("candidate", "draft", first, "--lane", "feature", "--reason", "x")  # 人
    assert code == 2 and "只由引擎为" in out
    code, out = ws.run_as("triager", "candidate", "draft", first, "--lane", "feature", "--reason", "x")
    assert code == 2 and "只由引擎为" in out


def test_the_planner_can_write_only_its_own_candidate_doc(ws, tmp_path):
    first, second = a_candidate(ws), a_candidate(ws, "支付慢", "支付提速")
    project = Project(ws.root)
    work = reqdoc.prepare_work_dir(project, first)
    other = reqdoc.prepare_work_dir(project, second)

    def write(target: Path, role: str = "planner", change=None, candidate=first) -> bool:
        return permissions.decide(project, work, role, change, None, target, None, candidate).allowed

    assert write(work / "intent.md") and write(work / "trace.yaml") and write(Path("/tmp/scratch.txt"))
    for target in (work / "templates" / "intent.md", work / "notes.md", other / "intent.md", ws.root / ".aipm" / "drafts" / "D-0001" / "intent.md",
                   ws.root / "aipm.yaml", ws.root / "src" / "app.py", ws.state / "candidates" / first / "intent.md",
                   ws.root / "changes" / "CHG-0001" / "intent.md"):
        assert not write(target), target
    assert not write(work / "intent.md", role="triager") and not write(work / "intent.md", change="CHG-0001")
    # hook 的入口：身份从环境变量来
    saved = {k: os.environ.get(k) for k in ("AIPM_ROLE", "AIPM_CANDIDATE", "AIPM_WORK_ROOT")}
    os.environ.update(AIPM_ROLE="planner", AIPM_CANDIDATE=first, AIPM_WORK_ROOT=str(work))
    try:
        assert ws.run("guard", "write", "--path", str(work / "intent.md"))[0] == 0
        code, out = ws.run("guard", "write", "--path", str(other / "intent.md"))
        assert code == 2 and f"你在起草 {first} 的需求文档" in out
        assert ws.run("guard", "read", "--path", str(ws.root / "aipm.yaml"))[0] == 0  # 主检出只读
        assert ws.run("guard", "read", "--path", str(other / "intent.md"))[0] == 2
        assert ws.run("guard", "read", "--path", str(ws.state / "candidates" / f"{first}.yaml"))[0] == 2
        assert ws.run("guard", "read", "--path", str(ws.root / ".aipm" / "drafts"))[0] == 2
        assert ws.run("guard", "bash", "--command", f"aipm candidate draft {first} --lane feature --reason x")[0] == 0
        code, out = ws.run("guard", "bash", "--command", f"aipm candidate draft {second} --lane feature --reason x")
        assert code == 2 and f"只能交它的" in out
        assert ws.run("guard", "bash", "--command", f"cat {other}/intent.md")[0] == 2  # 命令里的路径只能在自己的起草目录
        assert ws.run("guard", "bash", "--command", f"aipm candidate approve {first}")[0] == 2
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    # 别的角色不能交候选的需求文档
    who = guard.Who(project, "triager", None, None, ws.root, ws.root)
    assert guard.decide_bash(who, f"aipm candidate draft {first} --lane feature --reason x")
    who = guard.Who(project, "planner", "CHG-0001", None, ws.root, ws.root)
    assert guard.decide_bash(who, f"aipm candidate draft {first} --lane feature --reason x")
    # 待办箱：按目录核对，只代这个候选的 planner 交它自己的文档
    outbox = work / ".aipm" / "outbox.jsonl"
    entry = lambda argv, role="planner": {"argv": argv, "role": role, "change": None, "candidate": second}
    assert agents._outbox_refusal(project, outbox, entry(["candidate", "draft", first, "--lane", "feature", "--reason", "x"])) is None
    assert agents._outbox_refusal(project, outbox, entry(["candidate", "draft", second, "--lane", "feature", "--reason", "x"]))
    assert agents._outbox_refusal(project, outbox, entry(["candidate", "draft", first, "--lane", "feature", "--reason", "x"], "triager"))
    assert agents._outbox_refusal(project, outbox, entry(["candidate", "new", "--title", "x", "--problem", "p", "--proposal", "q"]))


def test_a_sandboxed_planner_hands_in_through_its_outbox(ws):
    """会话写不了状态目录时，命令记进起草目录的待办箱，调度器在会话结束后以它的身份代执行。"""
    cid = a_candidate(ws)
    work = reqdoc.prepare_work_dir(Project(ws.root), cid)
    fake_doc(ws)
    for name in ("intent.md", "trace.yaml"):
        (work / name).write_text((ws.root / ".aipm" / "fake" / name).read_text(encoding="utf-8"), encoding="utf-8")
    saved = os.getcwd()
    os.chdir(work)
    try:
        assert agents.session_dir(ws.root) == work.resolve()
    finally:
        os.chdir(saved)
    (work / ".aipm").mkdir(exist_ok=True)
    (work / ".aipm" / "outbox.jsonl").write_text(json.dumps(
        {"argv": ["candidate", "draft", cid, "--lane", "feature", "--reason", "按来源信号"], "role": "planner", "change": None,
         "candidate": cid}, ensure_ascii=False) + "\n", encoding="utf-8")
    assert ws.run("dispatch", "--role", "nobody")[0] == 0  # 只代执行待办箱，不启动会话
    assert cand(ws, cid)["doc"]["state"] == "drafted"


# ---------- 状态：show、list、inbox ----------

def test_show_list_and_inbox_follow_the_doc_state(ws):
    cid = a_candidate(ws)
    d = doc(ws, cid)
    assert d["state"] == "not_started" and d["ready"] is False and "AI 正在起草需求文档" in d["why_not"]
    [item] = run_json(ws, "candidate", "list")[1]["candidates"]
    assert item["doc"]["state"] == "not_started" and "需求文档 还没开始起草" in ws.run("candidate", "list")[1]
    it = inbox_item(ws, cid)
    assert it["detail"]["doc_state"] == "not_started" and it["detail"]["ready"] is False
    assert not any("candidate approve" in c for c in it["commands"])

    reqdoc.set_state(Project(ws.root), cid, "drafting", "调度器启动 planner 起草")
    assert doc(ws, cid)["state"] == "drafting" and "AI 正在起草需求文档" in ws.run("candidate", "show", cid)[1]

    assert draft_candidate(ws, cid, OPEN_QUESTION)[0] == 0
    d = doc(ws, cid)
    assert d["state"] == "drafted" and d["gates"] == {"P1": "pass", "P2": "pass", "P3": "pass"} and d["open_questions"] == 1
    assert d["ready"] is False and "待定问题" in d["why_not"]
    full = run_json(ws, "candidate", "show", cid)[1]["doc"]
    assert "首周留存" in full["intent"] and full["success_criteria"] == TRACE_SC and full["check"]["open_questions"]["count"] == 1
    it = inbox_item(ws, cid)
    assert it["detail"]["gates"] == {"P1": "pass", "P2": "pass", "P3": "pass"} and it["detail"]["open_questions"]["count"] == 1
    assert any(f"open-question list --candidate {cid}" in c for c in it["commands"])
    assert not any("candidate approve" in c for c in it["commands"])
    code, out = ws.run("candidate", "approve", cid, "--by", "alice")
    assert code == 1 and "待定问题" in out and f"aipm open-question list --candidate {cid}" in out

    # 人回答候选需求文档里的待定问题（要签名）：只动那一节，存下的文档和哈希跟着变
    code, data = run_json(ws, "open-question", "list", "--candidate", cid)
    assert code == 0 and data["can_resolve"] and len(data["questions"]) == 1
    qid = data["questions"][0]["id"]
    code, data = run_json(ws, "open-question", "resolve", qid, "--candidate", cid, "--option", "1", "--by", "alice")
    assert code == 0 and data["answer"] == "可以" and data["chose"] == "suggestion" and data["left"] == []
    assert "[x] 引导能否跳过？" in (ws.state / "candidates" / cid / "intent.md").read_text(encoding="utf-8")
    assert reqdoc.stored_problem(Project(ws.root), cand(ws, cid)) is None
    [ev] = [e for e in history.read(Project(ws.root)) if e["type"] == "open_question"]
    assert ev["subject"] == cid and "change" not in ev and ev["actor"]["name"] == "alice"
    d = doc(ws, cid)
    assert d["ready"] is True and d["why_not"] is None and d["open_questions"] == 0
    it = inbox_item(ws, cid)
    assert it["detail"]["ready"] and any(f"aipm candidate approve {cid}" in c for c in it["commands"])
    code, out = ws.run_as("planner", "open-question", "resolve", qid, "--candidate", cid, "--text", "x")
    assert code == 2 and "只能由人执行" in out

    reqdoc.set_state(Project(ws.root), cid, "failed", "planner 连续 2 次没有进展")
    d = doc(ws, cid)
    assert d["state"] == "failed" and f"aipm dispatch --retry project:planner:{cid}" in d["why_not"]


def test_a_candidate_cannot_be_approved_before_its_doc_is_drafted(ws):
    cid = a_candidate(ws)
    code, out = ws.run("candidate", "approve", cid, "--by", "alice")
    assert code == 1 and "AI 正在起草需求文档" in out and "什么都没有建" in out
    assert Project(ws.root).change_ids() == ["CHG-0001"] and cand(ws, cid)["status"] == "pending"
    code, data = run_json(ws, "candidate", "approve", cid, "--by", "alice")
    assert code == 1 and data["approved"] == 0 and data["results"][0]["ok"] is False


# ---------- 批准 ----------

def test_approving_a_candidate_creates_and_approves_in_one_go_with_no_planner_afterwards(proj):
    cid = a_candidate(proj)
    use_agents(proj, {"planner": PLANNER})
    fake_doc(proj)
    dispatch(proj, "--role", "planner")
    state = agents.load_state(Project(proj.root))
    drafting_cost = state["_candidate_cost"][cid]
    project_before = state["_unmetered"]["project"]["usd"]
    code, data = run_json(proj, "candidate", "approve", cid, "--by", "alice", "--reason", "值得做", "--comment", "按文档做")
    assert code == 0, data
    [r] = data["results"]
    assert r["ok"] and r["candidate"] == cid and r["change_id"] == "CHG-0001" and r["lane"] == "feature"
    assert (r["stage"], r["state"]) == ("design", "in_progress") and r["approved_by"] == "alice"
    assert r["created_from"]["kind"] == "candidate" and r["created_from"]["id"] == cid
    c = cand(proj, cid)
    assert c["status"] == "approved" and c["decision"] == {**c["decision"], "change_id": "CHG-0001", "by": "alice", "reason": "值得做"}
    ws = DevWorkspace(proj.root, proj.capsys, "CHG-0001")
    status = ws.status()
    assert status["origin"] == {"type": "metrics", "refs": ["SIG-0001"]} and status["title"] == "引导流程太长"
    assert status["lane_history"][0]["reason"] == f"来自候选 {cid}：按来源信号，影响面中等"
    assert ws.trace()["success_criteria"] == TRACE_SC and "首周留存" in (ws.dir / "intent.md").read_text(encoding="utf-8")
    [approval] = [a for a in status["approvals"] if a["stage"] == "plan"]
    assert approval["created_from"] == r["created_from"] and approval["comment"] == "按文档做"
    signed = json.loads(approval["signed"]["payload"])
    assert signed["candidate"] == cid and signed["created_from"] == r["created_from"]
    # 之后不再启动 planner：进入功能方案，等 designer
    jobs = planned(proj)
    assert ("CHG-0001", "designer", "根据 intent 编写 spec") in jobs and not [j for j in jobs if j[1] == "planner"]
    assert not (proj.root / ".aipm" / "candidates" / cid).exists()  # 起草的目录清掉了
    # 起草的费用转到变更上
    state = agents.load_state(Project(proj.root))
    assert cid not in (state.get("_candidate_cost") or {})
    assert state["_unmetered"]["CHG-0001"]["usd"] == drafting_cost["unmetered_usd"] and r["cost_moved_usd"] == drafting_cost["unmetered_usd"]
    assert state["_unmetered"]["project"]["usd"] == round(project_before - drafting_cost["unmetered_usd"], 4)
    # 流转记录：人的动作只有一次批准（落在候选上），审批记录写着建变更时一起批准
    events = history.read(Project(proj.root))
    humans = [e for e in events if e["type"] == "human"]
    assert [(e["action"], e.get("subject"), e["actor"]["name"]) for e in humans] == [("approve", cid, "alice")]
    [rec] = [e for e in events if e["type"] == "approval"]
    assert rec["created_from"]["id"] == cid and rec["refs"]["candidates"] == [cid]
    decided = next(e for e in events if e["type"] == "candidate" and "CHG-0001" in (e.get("refs") or {}).get("changes", []))
    assert decided["actor"] == {"kind": "human", "name": "alice"}
    checks = ws.check()
    assert checks["G1"]["status"] == "pass" and checks["G3"]["status"] == "pass"
    assert proj.run("verify")[0] == 0


def test_candidate_lane_comes_from_the_doc_and_can_be_overridden(ws):
    minor = a_candidate(ws, "注册后跳到了首页", "修正注册后的跳转")  # triager 建议的是 feature
    assert draft_candidate(ws, minor, LITE_CONFIRMED, LITE_SC, lane="minor", reason="实现偏离了已有的验收标准")[0] == 0
    feature = a_candidate(ws, "支付慢", "支付提速")
    assert draft_candidate(ws, feature)[0] == 0
    code, data = run_json(ws, "candidate", "approve", minor, feature, "--by", "alice")
    assert code == 0, data
    first, second = data["results"]
    assert (first["lane"], first["stage"]) == ("minor", "architect") and (second["lane"], second["stage"]) == ("feature", "design")
    critical = a_candidate(ws, "账单错", "修正账单")
    assert draft_candidate(ws, critical)[0] == 0
    code, data = run_json(ws, "candidate", "approve", critical, "--lane", "critical", "--reason", "涉及计费", "--by", "alice")
    assert code == 0 and data["results"][0]["lane"] == "critical"
    created = data["results"][0]["change_id"]
    status = yaml.safe_load((ws.state / "changes" / created / "status.yaml").read_text(encoding="utf-8"))
    assert status["lane_history"][0]["reason"] == f"来自候选 {critical}，人指定 critical（建议 feature）：涉及计费"


def test_batch_approval_handles_each_candidate_independently(ws):
    ready, waiting_, other = a_candidate(ws), a_candidate(ws, "支付慢", "支付提速"), a_candidate(ws, "账单错", "修正账单")
    assert draft_candidate(ws, ready)[0] == 0 and draft_candidate(ws, other)[0] == 0
    code, data = run_json(ws, "candidate", "approve", ready, waiting_, other, "--by", "alice")
    assert code == 1 and (data["approved"], data["failed"]) == (2, 1)
    by = {r["candidate"]: r for r in data["results"]}
    assert by[ready]["ok"] and by[other]["ok"] and by[ready]["change_id"] != by[other]["change_id"]
    assert not by[waiting_]["ok"] and "AI 正在起草需求文档" in by[waiting_]["error"]
    assert cand(ws, waiting_)["status"] == "pending" and sorted(Project(ws.root).change_ids()) == ["CHG-0001", "CHG-0002", "CHG-0003"]
    humans = [e for e in history.read(Project(ws.root)) if e["type"] == "human"]
    assert [(e["action"], e.get("subject")) for e in humans] == [("approve", ready), ("approve", other)]
    text = ws.run("candidate", "approve", waiting_, "--by", "alice")[1]
    assert f"{waiting_}：没有批准" in text


def test_reject_keeps_the_doc_and_stops_drafting(ws):
    drafted, fresh = a_candidate(ws), a_candidate(ws, "支付慢", "支付提速")
    assert draft_candidate(ws, drafted)[0] == 0
    for cid in (drafted, fresh):
        assert ws.run("candidate", "reject", cid, "--reason", "不做", "--by", "alice")[0] == 0
    assert cand(ws, drafted)["doc"]["state"] == "drafted" and (ws.state / "candidates" / drafted / "intent.md").is_file()
    assert cand(ws, fresh)["doc"]["state"] == "stopped" and cand(ws, fresh)["doc"]["reason"] == "候选被否决，不再起草"
    assert not [j for j in planned(ws) if j[1] == "planner"]
    assert not (ws.root / ".aipm" / "candidates" / drafted).exists()


def test_merge_redrafts_the_kept_candidate_and_discards_the_absorbed_doc(ws):
    keep, absorb = a_candidate(ws), a_candidate(ws, "引导第三步看不懂", "引导文案")
    assert draft_candidate(ws, keep)[0] == 0 and draft_candidate(ws, absorb)[0] == 0
    code, out = ws.run("candidate", "merge", keep, absorb, "--by", "alice")
    assert code == 0, out
    kept, gone = cand(ws, keep)["doc"], cand(ws, absorb)["doc"]
    assert kept["state"] == "drafting" and f"合并了 {absorb}" in kept["reason"]
    assert gone["state"] == "discarded" and gone["intent_sha256"] is None and not (ws.state / "candidates" / absorb).exists()
    assert (ws.state / "candidates" / keep / "intent.md").is_file()  # 已有的文档是重写的起点
    jobs = [j for j in dispatch(ws, "--dry-run")[0]["jobs"] if j["role"] == "planner"]
    assert [j["candidate"] for j in jobs] == [keep] and any(f"合并了 {absorb}" in d for d in jobs[0]["details"])
    assert any("引导第三步看不懂" in d for d in jobs[0]["details"])  # 合并后的来源
    work = reqdoc.prepare_work_dir(Project(ws.root), keep)
    assert "首周留存" in (work / "intent.md").read_text(encoding="utf-8")
    code, out = ws.run("candidate", "approve", keep, "--by", "alice")
    assert code == 1 and "AI 正在起草需求文档" in out


def test_old_candidates_without_a_doc_are_drafted_at_the_next_dispatch(ws):
    cid = a_candidate(ws)
    path = ws.state / "candidates" / f"{cid}.yaml"
    old = yaml.safe_load(path.read_text(encoding="utf-8"))
    old.pop("doc")
    path.write_text(yaml.safe_dump(old, allow_unicode=True, sort_keys=False), encoding="utf-8")  # 引入需求文档之前的候选
    assert doc(ws, cid)["state"] == "not_started"
    assert [j["candidate"] for j in dispatch(ws, "--dry-run")[0]["jobs"] if j["role"] == "planner"] == [cid]
    assert draft_candidate(ws, cid)[0] == 0 and cand(ws, cid)["doc"]["state"] == "drafted"


def test_a_planner_that_keeps_making_no_progress_marks_the_doc_failed(ws):
    cid = a_candidate(ws)
    use_agents(ws, {"planner": "true"}, max_no_progress=2)
    for _ in range(2):
        dispatch(ws, "--role", "planner")
    meta = cand(ws, cid)["doc"]
    assert meta["state"] == "failed" and "没有进展" in meta["reason"]
    assert not [j for j in dispatch(ws, "--dry-run", "--role", "planner")[0]["jobs"]]
    assert f"aipm dispatch --retry project:planner:{cid}" in ws.run("candidate", "show", cid)[1]
    rounds = dispatch(ws, "--retry", f"project:planner:{cid}", "--dry-run", "--role", "planner")
    assert [j["candidate"] for j in rounds[0]["jobs"]] == [cid]


# ---------- hotfix 的复盘 ----------

def test_postmortem_candidate_reuses_the_engine_seed_next_to_it(hotfix, monkeypatch):
    release_hotfix(hotfix, monkeypatch)
    assert hotfix.run("approve", "--by", "alice")[0] == 0 and hotfix.run("deploy", "run", "--by", "alice")[0] == 0
    cid = "CAND-0001"
    meta = cand(hotfix, cid)["doc"]
    assert meta["state"] == "not_started" and meta["by"] == "engine" and meta["lane"] == "minor"
    seed = (hotfix.state / "candidates" / cid / "intent.md").read_text(encoding="utf-8")
    assert "SIG-9" in seed and "确认不触及" in seed and "origin: postmortem" in seed
    [job] = [j for j in dispatch(hotfix, "--dry-run")[0]["jobs"] if j["role"] == "planner"]
    assert job["candidate"] == cid and any("引擎放的初稿" in d for d in job["details"])
    work = reqdoc.prepare_work_dir(Project(hotfix.root), cid)
    assert (work / "intent.md").read_text(encoding="utf-8") == seed  # planner 在初稿上补全
    code, out = hotfix.run("candidate", "approve", cid, "--by", "alice")
    assert code == 1 and "AI 正在起草需求文档" in out
    assert draft_candidate(hotfix, cid, LITE_CONFIRMED, LITE_SC, lane="minor", reason="hotfix 的复盘")[0] == 0
    code, data = run_json(hotfix, "candidate", "approve", cid, "--by", "alice")
    assert code == 0, data
    [r] = data["results"]
    status = yaml.safe_load((hotfix.state / "changes" / r["change_id"] / "status.yaml").read_text(encoding="utf-8"))
    assert status["origin"]["type"] == "postmortem" and status["lane"] == "minor" and status["title"] == "订单列表重复返回一条"
    assert (status["stage"], status["state"]) == ("architect", "in_progress")
