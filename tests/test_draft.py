"""人的需求文档草稿和交给引擎（03-workbench.md 9.6，02-engine.md 第 28 节）。在临时目录的真实 git 仓库里跑。

- aipm draft new / list / show / check / discard：本机的 .aipm/drafts/<草稿>/，不是引擎状态。
- aipm new --draft：一次签名建变更、放文档、提交、批准需求；核对不过、签名不行时什么都不建、不用掉编号；
  建了之后某一步没做完时，变更留着，说清楚停在哪里、接下来怎么做。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from aipm import cli, discuss, guard, history, md, reqdoc
from aipm.repo import AipmError, Project
from conftest import INTENT_BODY, TRACE_SC
from test_develop import DevWorkspace, git
from test_lanes import LITE_BODY, LITE_SC, repo

CHG = "CHG-0001"
LITE_CONFIRMED = LITE_BODY.replace("## 5. AI 做的假设", """## 4. 确认不触及

- [x] 不修改 `contracts/`
- [x] 不新增验收标准
- [x] 不涉及认证、支付、数据迁移、合规相关路径

## 5. AI 做的假设""")
LITE_UNCONFIRMED = LITE_CONFIRMED.replace("- [x] 不新增验收标准", "- [ ] 不新增验收标准")
OPEN_QUESTION = INTENT_BODY.replace("- [x] 引导能否跳过？可以", "- [ ] 引导能否跳过？")


@pytest.fixture
def proj(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    repo(tmp_path, monkeypatch)
    return DevWorkspace(tmp_path, capsys)


def run_json(ws, *argv) -> tuple[int, dict]:
    ws.capsys.readouterr()
    code = cli.main([*argv, "--json"])
    out = ws.capsys.readouterr()
    assert out.out.strip(), out.err
    return code, json.loads(out.out)


def new_draft(ws, title: str = "新手引导", lane: str = "feature") -> str:
    code, data = run_json(ws, "draft", "new", "--title", title, "--lane", lane, "--reason", "AI 的建议", "--by", "alice")
    assert code == 0, data
    return data["draft"]["id"]


def fill(ws, did: str, body: str = INTENT_BODY, sc=None) -> Path:
    """像人和 AI 那样直接改草稿目录里的文件：留着 front matter，换掉正文；成功标准写进 trace.yaml。"""
    folder = ws.root / ".aipm" / "drafts" / did
    text = (folder / "intent.md").read_text(encoding="utf-8")
    front = text[: len(text) - len(md.split_front_matter(text)[1])]
    (folder / "intent.md").write_text(front + body, encoding="utf-8")
    (folder / "trace.yaml").write_text(reqdoc.TRACE_HEADER + yaml.safe_dump({"success_criteria": TRACE_SC if sc is None else sc},
                                                                            allow_unicode=True, sort_keys=False), encoding="utf-8")
    return folder


def nothing_created(ws) -> None:
    project = Project(ws.root)
    assert project.change_ids() == []
    assert not git(ws.root, "branch", "--list", "chg/*")
    assert not (ws.state / "changes").is_dir() or not any((ws.state / "changes").iterdir())


# ---------- 草稿的管理 ----------

def test_draft_new_places_the_lane_template_in_a_directly_writable_dir(proj):
    did = new_draft(proj)
    assert did == "D-0001"
    folder = proj.root / ".aipm" / "drafts" / did
    intent = (folder / "intent.md").read_text(encoding="utf-8")
    assert "## 1. 解决谁的问题" in intent or "@who" in intent  # 完整的 intent 模板
    assert "确认不触及" not in intent and md.split_front_matter(intent)[0]["title"] == "新手引导"
    assert md.split_front_matter(intent)[0]["origin"] == "human"
    assert yaml.safe_load((folder / "trace.yaml").read_text(encoding="utf-8")) == {"success_criteria": []}
    meta = yaml.safe_load((folder / "draft.yaml").read_text(encoding="utf-8"))
    assert meta["title"] == "新手引导" and meta["lane"] == "feature" and meta["lane_reason"] == "AI 的建议"
    assert meta["source"] == "human" and meta["created_by"] == "alice" and meta["created_at"] and meta["handed_in"] is None
    # 人和 AI 直接改文件，不经过命令
    assert os.access(folder, os.W_OK) and all(os.access(folder / n, os.W_OK) for n in ("intent.md", "trace.yaml", "draft.yaml"))
    (folder / "notes.txt").write_text("可以直接写", encoding="utf-8")
    # 草稿不是引擎状态：不进状态分支、不进仓库，没有流转记录
    assert not git(proj.root, "status", "--porcelain")
    assert not any(e.get("subject") == did for e in history.read(Project(proj.root)))
    # minor 放简版模板
    lite = new_draft(proj, "修正引导页跳转", "minor")
    assert lite == "D-0002" and "确认不触及" in (proj.root / ".aipm" / "drafts" / lite / "intent.md").read_text(encoding="utf-8")


def test_draft_list_show_and_discard(proj):
    first, second = new_draft(proj), new_draft(proj, "另一个", "minor")
    code, data = run_json(proj, "draft", "list")
    assert code == 0 and [d["id"] for d in data["drafts"]] == [first, second]
    assert data["drafts"][1]["lane"] == "minor" and data["drafts"][0]["updated_at"]
    fill(proj, first)
    code, data = run_json(proj, "draft", "show", first)
    assert code == 0 and data["draft"]["title"] == "新手引导" and "首周留存" in data["intent"]
    assert data["success_criteria"] == TRACE_SC and data["check"]["ready"] is True
    assert {g["id"] for g in data["check"]["gates"]} == {"P1", "P2", "P3"}
    code, data = run_json(proj, "draft", "discard", second)
    assert code == 0 and data["discarded"] and not (proj.root / ".aipm" / "drafts" / second).exists()
    assert [d["id"] for d in run_json(proj, "draft", "list")[1]["drafts"]] == [first]
    assert new_draft(proj, "第三个") == "D-0003"  # 丢弃的编号不再用：同一个编号指的总是同一份草稿
    code, out = proj.run("draft", "show", "D-0009")
    assert code == 2 and "没有草稿 D-0009" in out and "aipm draft list" in out


def test_draft_check_is_the_same_p1_to_p3_as_inside_a_change(proj):
    """草稿上的核对和变更里的是同一套函数：同样的内容，结果和原话一样。只读。"""
    half = INTENT_BODY.replace("注册后一分钟内完成第一次有效操作。", "").replace("| 1 | 引导只在首次登录出现 | 需要增加重复触发的规则 |\n", "")
    blank = new_draft(proj)
    fill(proj, blank, half, TRACE_SC + [{"id": "SC-9", "statement": "只在 trace 里", "measurable": False, "reason": "r"}])
    filled = new_draft(proj, "新手引导")
    fill(proj, filled)
    assert proj.run("new", "--title", "新手引导", "--by", "alice")[0] == 0  # 旧的路：空模板的变更，写进同样的内容
    proj.write_body("intent.md", half)
    proj.write_trace(success_criteria=TRACE_SC + [{"id": "SC-9", "statement": "只在 trace 里", "measurable": False, "reason": "r"}])
    ours = {}
    for did in (blank, filled):
        code, data = run_json(proj, "draft", "check", did)
        ours[did] = {g["id"]: (g["status"], g["messages"]) for g in data["gates"]}
        assert code == (0 if did == filled else 1) and data["ready"] is (did == filled)
    theirs = {k: (v["status"], v["messages"]) for k, v in proj.check("plan").items() if k in ("P1", "P2", "P3")}
    assert ours[blank] == theirs and theirs["P1"][0] == "fail" and theirs["P2"][0] == "fail"
    proj.write_body("intent.md", INTENT_BODY)
    proj.write_trace(success_criteria=TRACE_SC)
    theirs = {k: (v["status"], v["messages"]) for k, v in proj.check("plan").items() if k in ("P1", "P2", "P3")}
    assert ours[filled] == theirs and all(s == "pass" for s, _ in theirs.values())
    # 只读：没有写状态、没有流转记录
    before = git(proj.state, "rev-parse", "HEAD")
    assert run_json(proj, "draft", "check", filled)[0] == 0 and git(proj.state, "rev-parse", "HEAD") == before


def test_draft_check_reports_open_questions_and_bad_success_criteria(proj):
    did = new_draft(proj)
    fill(proj, did, OPEN_QUESTION, [{"id": "SC-1", "statement": "x", "measurable": "maybe"}, {"id": "SC-1", "statement": "y"}])
    code, data = run_json(proj, "draft", "check", did)
    assert code == 1 and not data["ready"]
    assert data["open_questions"]["count"] == 1 and data["open_questions"]["items"][0]["text"] == "引导能否跳过？"
    assert any("重复的 ID" in s for s in data["structure"]) and any("trace.yaml" in s for s in data["structure"])
    (Path(data.get("dir") or proj.root / ".aipm" / "drafts" / did) / "trace.yaml").write_text("acceptance_criteria: []\n", encoding="utf-8")
    code, data = run_json(proj, "draft", "check", did)
    assert code == 1 and any("只写成功标准" in s for s in data["structure"])


def test_open_questions_in_a_draft_are_answered_by_the_human_without_signing(proj):
    did = new_draft(proj)
    body = OPEN_QUESTION.replace("- [ ] 引导能否跳过？", "- [ ] 引导能否跳过？\n  - 候选 <!-- @option -->：可以\n  - 候选 <!-- @option -->：不可以\n"
                                 "  - AI 的建议 <!-- @suggestion -->：可以\n- [ ] 放在哪一页？")
    folder = fill(proj, did, body)
    code, data = run_json(proj, "open-question", "list", "--draft", did)
    assert code == 0 and data["can_resolve"] and [q["text"] for q in data["questions"]] == ["引导能否跳过？", "放在哪一页？"]
    first, second = (q["id"] for q in data["questions"])
    code, out = proj.run_as("planner", "open-question", "resolve", first, "--draft", did, "--option", "1")
    assert code == 2 and "只能由人执行" in out
    who = guard.Who(Project(proj.root), "planner", None, None, proj.root, proj.root)
    assert guard.decide_bash(who, f"aipm open-question resolve {first} --draft {did} --option 1")
    assert guard.decide_bash(who, f"aipm open-question list --draft {did}") is None
    code, out = proj.run("open-question", "resolve", first, "--draft", did, "--candidate", "CAND-0001", "--option", "1")
    assert code == 2 and "只能给一个" in out

    # 讨论开着、AI 没在跑：能答。AI 正在做一轮：不能，文档不动
    marker = discuss.Marker.acquire(Project(proj.root), did, {"id": "x", "token": "t", "kind": "draft", "target": did, "role": "planner"})
    try:
        marker.refresh(600, True)
        before = (folder / "intent.md").read_text(encoding="utf-8")
        code, out = proj.run("open-question", "resolve", first, "--draft", did, "--option", "1")
        assert code == 2 and "AI 正在处理" in out and (folder / "intent.md").read_text(encoding="utf-8") == before
        marker.refresh(600, False)
        code, data = run_json(proj, "open-question", "resolve", first, "--draft", did, "--option", "1")
        assert code == 0 and data["answer"] == "可以" and data["chose"] == "suggestion" and data["left"] == [second]
    finally:
        marker.release()
    code, data = run_json(proj, "open-question", "resolve", second, "--draft", did, "--text", "首页")
    assert code == 0 and data["left"] == []
    text = (folder / "intent.md").read_text(encoding="utf-8")
    assert "- [x] 引导能否跳过？" in text and "<!-- @answer -->：首页" in text
    assert not [e for e in history.read(Project(proj.root)) if e["type"] == "open_question"]
    code, data = run_json(proj, "draft", "check", did)
    assert code == 0 and data["ready"], data
    code, data = run_json(proj, "new", "--draft", did, "--by", "alice")
    assert code == 0 and data["change_id"] == CHG


def test_a_draft_that_changed_meanwhile_is_not_overwritten(proj):
    did = new_draft(proj)
    folder = fill(proj, did, OPEN_QUESTION)
    with pytest.raises(AipmError, match="刚刚变了"):
        reqdoc.replace_draft_intent(Project(proj.root), did, "旧的内容", "新的内容")
    assert "引导能否跳过" in (folder / "intent.md").read_text(encoding="utf-8")


def test_minor_draft_whose_lite_conditions_do_not_hold_would_be_raised_to_feature(proj):
    did = new_draft(proj, "修正引导页跳转", "minor")
    fill(proj, did, LITE_UNCONFIRMED, LITE_SC)
    code, data = run_json(proj, "draft", "check", did)
    assert code == 1 and data["lane"]["holds"] is False and data["lane"]["would_become"] == "feature"
    assert data["lane"]["unconfirmed"] and "不新增验收标准" in data["lane"]["unconfirmed"][0]
    assert all(g["status"] == "pass" for g in data["gates"])  # 闸门本身过了：不成立的是通道
    code, out = proj.run("new", "--draft", did)
    assert code == 2 and "确认不触及" in out and "什么都没有建" in out
    nothing_created(proj)


# ---------- 交给引擎 ----------

def test_new_from_draft_creates_commits_and_approves_with_one_signature(proj):
    did = new_draft(proj)
    fill(proj, did)
    code, data = run_json(proj, "new", "--draft", did, "--comment", "就按这个做")
    assert code == 0, data
    assert data["ok"] and data["change_id"] == CHG and (data["stage"], data["state"]) == ("design", "in_progress")
    assert data["lane"] == "feature" and data["approved_by"] == "alice" and data["draft"] == did
    assert data["created_from"]["kind"] == "draft" and data["created_from"]["id"] == did
    assert not (proj.root / ".aipm" / "drafts" / did).exists()  # 交给引擎之后草稿删掉
    status = proj.status()
    assert status["origin"] == {"type": "human", "refs": []} and status["title"] == "新手引导"
    assert status["lane_history"][0]["reason"] == "AI 的建议" and status["lane_history"][0]["by"] == "alice"
    # 文档就是草稿里的，放进变更、单独提交
    intent = (proj.dir / "intent.md").read_text(encoding="utf-8")
    assert "首周留存" in intent and md.split_front_matter(intent)[0]["change_id"] == CHG
    assert proj.trace() == {"change_id": CHG, "success_criteria": TRACE_SC}
    assert not git(proj.work, "status", "--porcelain", "--", f"changes/{CHG}/intent.md", f"changes/{CHG}/trace.yaml")
    assert "交给引擎的需求文档" in git(proj.work, "log", "-1", "--format=%s", "--", f"changes/{CHG}/trace.yaml")
    assert (proj.dir / "spec.md").is_file()  # 进入 design 时引擎放的 spec 模板
    # 审批记录：和单独批准一样，多一项 created_from，签名绑定它和文档的内容
    [approval] = [a for a in status["approvals"] if a["stage"] == "plan"]
    assert approval["artifact"] == "intent.md" and approval["decision"] == "approved" and approval["comment"] == "就按这个做"
    assert approval["created_from"] == data["created_from"]
    signed = json.loads(approval["signed"]["payload"])
    assert signed["created_from"] == data["created_from"] and signed["artifacts"]["intent.md"] == approval["sha256"]
    from aipm.repo import sha256
    assert approval["created_from"]["trace_sha256"] == sha256(proj.dir / "trace.yaml")
    # 闸门 G1、G3 和 aipm verify 都认它
    checks = proj.check()
    assert checks["G1"]["status"] == "pass" and checks["G3"]["status"] == "pass"
    code, out = proj.run("verify")
    assert code == 0, out
    # 流转记录：建立 → 提交 → 签名的一次批准（显示为建立并批准）→ 进入 design
    events = [e for e in history.read(Project(proj.root)) if e.get("change") == CHG]
    places = [f"{e['to']['stage']}/{e['to']['state']}" for e in events if e["type"] in ("created", "transition")]
    assert places == ["plan/in_progress", "plan/awaiting_approval", "design/in_progress"]
    humans = [e for e in events if e["type"] == "human"]
    assert [(e["action"], e["actor"]["name"]) for e in humans] == [("approve", "alice")]
    [rec] = [e for e in events if e["type"] == "approval"]
    assert rec["created_from"] == data["created_from"] and rec["actor"] == {"kind": "human", "name": "alice"}
    assert "建立 + 批准" in history.describe(rec) or "建变更时一起批准" in history.describe(rec)
    assert not (proj.root / ".aipm" / "drafts" / did).exists()


def test_new_from_draft_takes_the_lane_from_the_draft_and_minor_goes_to_architect(proj):
    did = new_draft(proj, "修正引导页跳转", "minor")
    fill(proj, did, LITE_CONFIRMED, LITE_SC)
    code, data = run_json(proj, "new", "--draft", did)
    assert code == 0, data
    assert data["lane"] == "minor" and (data["stage"], data["state"]) == ("architect", "in_progress")
    assert proj.status()["lane"] == "minor" and (proj.dir / "tech-plan.md").is_file()


def test_new_from_draft_lane_can_be_overridden(proj):
    did = new_draft(proj)
    fill(proj, did)
    code, data = run_json(proj, "new", "--draft", did, "--lane", "critical", "--reason", "涉及计费")
    assert code == 0, data
    assert data["lane"] == "critical" and proj.status()["lane_history"][0]["reason"] == "人指定（草稿建议 feature）：涉及计费"
    # 改成 minor：简版的检查按 minor 做，完整的 intent 不是简版，P1 不过
    did = new_draft(proj, "另一个")
    fill(proj, did)
    code, out = proj.run("new", "--draft", did, "--lane", "minor")
    assert code == 2 and "还不能交给引擎" in out
    assert Project(proj.root).change_ids() == [CHG]


def test_new_from_draft_refused_when_the_gates_fail_or_questions_are_open(proj):
    blank = new_draft(proj)
    code, out = proj.run("new", "--draft", blank)
    assert code == 2 and "还不能交给引擎，什么都没有建" in out and "P1" in out and f"aipm draft check {blank}" in out
    open_q = new_draft(proj, "有待定问题")
    fill(proj, open_q, OPEN_QUESTION)
    code, out = proj.run("new", "--draft", open_q)
    assert code == 2 and "待定问题没有回答" in out
    code, out = proj.run("new", "--draft", "D-0042")
    assert code == 2 and "没有草稿 D-0042" in out
    code, out = proj.run("new", "--draft", "x1")
    assert code == 2 and "不是草稿的编号" in out
    code, out = proj.run("new", "--draft", blank, "--title", "另起一个标题")
    assert code == 2 and "--title" in out
    nothing_created(proj)
    # 编号没有用掉：之后第一个建成的还是 CHG-0001
    fill(proj, blank)
    code, data = run_json(proj, "new", "--draft", blank)
    assert code == 0 and data["change_id"] == CHG


def test_new_from_draft_needs_a_key_that_may_approve_the_requirement(proj, monkeypatch):
    did = new_draft(proj)
    fill(proj, did)
    monkeypatch.delenv("AIPM_SIGNING_KEY")
    code, out = proj.run("new", "--draft", did)
    assert code == 2 and "--key" in out
    nothing_created(proj)
    monkeypatch.setenv("AIPM_SIGNING_KEY", os.environ.get("AIPM_SIGNING_KEY", "") or str(__import__("conftest").signing_key()[0]))
    config = proj.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("can: [all]", "can: [deploy]"), encoding="utf-8")
    code, out = proj.run("new", "--draft", did)
    assert code == 2 and "没有被授权执行 approve" in out and "什么都没有建" in out
    nothing_created(proj)
    assert (proj.root / ".aipm" / "drafts" / did).is_dir()  # 草稿还在


def test_new_from_draft_is_refused_to_agents_by_the_command_and_the_bash_guard(proj):
    did = new_draft(proj)
    fill(proj, did)
    for argv in (("new", "--draft", did), ("draft", "new", "--title", "x"), ("draft", "discard", did)):
        code, out = proj.run_as("planner", *argv)
        assert code == 2 and "只能由人执行" in out, argv
    nothing_created(proj)
    assert (proj.root / ".aipm" / "drafts" / did).is_dir()
    project = Project(proj.root)
    who = guard.Who(project, "planner", None, None, proj.root, proj.root)
    for command in (f"aipm new --draft {did}", "aipm new --title x", "aipm draft new --title x", f"aipm draft discard {did}"):
        assert guard.decide_bash(who, command), command
    for command in ("aipm draft list", f"aipm draft show {did}", f"aipm draft check {did}"):
        assert guard.decide_bash(who, command) is None, command
    # 只读的那几个谁都能运行
    for argv in (("draft", "list"), ("draft", "show", did), ("draft", "check", did)):
        code, out = proj.run_as("planner", *argv)
        assert code == 0, out


def test_old_new_with_a_title_is_unchanged(proj):
    code, out = proj.run("new", "--title", "新手引导", "--by", "alice")
    assert code == 0, out
    status = proj.status()
    assert (status["stage"], status["state"], status["lane"]) == ("plan", "in_progress", "feature")
    assert status["origin"] == {"type": "human", "refs": []} and status["approvals"] == []
    code, out = proj.run("new")
    assert code == 2 and "--title" in out and "--draft" in out
    code, out = proj.run("new", "--title", "x", "--comment", "y")
    assert code == 2 and "--comment 只和 --draft" in out


def test_a_failure_after_the_change_exists_leaves_it_recoverable(proj, monkeypatch):
    """建了变更之后、批准的签名失败（例如两次签名之间 ssh-agent 没了）：变更留着停在等批准，说清楚怎么接着做；
    草稿留着、记下成了哪个变更，不能再交一次。"""
    from aipm import signing
    did = new_draft(proj)
    fill(proj, did)
    real = signing.human

    def broken(*args, **kwargs):
        raise cli.AipmError("模拟：签名用的密钥这时用不了")

    monkeypatch.setattr(signing, "human", broken)
    code, data = run_json(proj, "new", "--draft", did)
    monkeypatch.setattr(signing, "human", real)
    assert code == 2 and data["ok"] is False and data["partial"] is True
    assert data["change_id"] == CHG and (data["stage"], data["state"]) == ("plan", "awaiting_approval")
    assert data["failed_step"] == "approve" and "模拟" in data["reason"]
    assert f"aipm approve --change {CHG}" in data["next"]
    meta = yaml.safe_load((proj.root / ".aipm" / "drafts" / did / "draft.yaml").read_text(encoding="utf-8"))
    assert meta["handed_in"]["change_id"] == CHG and meta["handed_in"]["partial"] is True
    code, out = proj.run("new", "--draft", did)
    assert code == 2 and f"成了 {CHG}" in out
    assert Project(proj.root).change_ids() == [CHG]
    rows = [e for e in history.read(Project(proj.root)) if e["type"] == "command_failed"]
    assert rows  # 写下了一些记录而命令没做完：记一条
    # 照着说明接着做
    code, out = proj.run("approve", "--change", CHG, "--by", "alice")
    assert code == 0, out
    assert (proj.status()["stage"], proj.status()["state"]) == ("design", "in_progress")
    assert proj.run("verify")[0] == 0
