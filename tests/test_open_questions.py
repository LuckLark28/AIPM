"""需求文档里的待定问题：列出、由人用命令回答（02-engine.md 24.2.1）。

回答只动待定问题那一节，所以等审批时独立审查不作废（review.stale 的例外，闸门 D4）；改了别的地方照样作废。
回答是只能由人做的事：要签名，agent 会话里被拒（_refuse_agents 和 Bash 守卫两处）。
"""
from __future__ import annotations

import hashlib
import json

import pytest

from aipm import cli, docs, guard, history, md, questions
from aipm.repo import Project
from conftest import INTENT_BODY, SPEC_BODY, TRACE_AC, TRACE_SC, Workspace, signing_key
from test_develop import CHG, DevWorkspace, git
from test_lanes import repo

QUESTION = "引导要不要支持跳过？"
BLOCK = f"""- [ ] {QUESTION}
  - 候选 <!-- @option -->：要，随时可以跳过
  - 候选 <!-- @option -->：不要，三步走完
  - AI 的建议 <!-- @suggestion -->：要，随时可以跳过
"""
SPEC_Q = SPEC_BODY.replace("- [ ]\n", BLOCK)
QID = questions.question_id("spec.md", QUESTION)


def listed(ws) -> dict:
    code, out = ws.run("open-question", "list", "--json", "--change", ws.change)
    assert code == 0, out
    return json.loads(out)


def resolve(ws, qid: str, *args: str) -> tuple[int, str]:
    return ws.run("open-question", "resolve", qid, *args, "--change", ws.change)


def awaiting_design(ws, spec: str = SPEC_Q) -> None:
    """design 阶段：spec 写好、独立审查通过、有一个待定问题，提交之后等人审批。"""
    ws.to_design_filled()
    ws.write_body("spec.md", spec)
    ws.review_pass("spec")
    code, out = ws.run("submit")
    assert code == 0 and ws.status()["state"] == "awaiting_approval", out
    assert ws.check()["D4"]["status"] == "pass"


def spec_text(ws) -> str:
    return (ws.dir / "spec.md").read_text(encoding="utf-8")


# ---------- 列出 ----------

def test_listing_shows_each_question_with_its_options_and_the_ai_suggestion(ws):
    awaiting_design(ws)
    r = listed(ws)
    assert (r["stage"], r["state"], r["can_resolve"], r["why_not"]) == ("design", "awaiting_approval", True, None)
    old, new = r["questions"]
    # intent.md 里手工勾选、答案写在问题后面的老写法：算已回答，没有引擎写回的答案
    assert (old["doc"], old["text"], old["answered"], old["answer"]) == ("intent.md", "引导能否跳过？可以", True, None)
    assert new == {"id": QID, "doc": "spec.md", "text": QUESTION, "answered": False, "answer": None,
                   "options": [{"text": "要，随时可以跳过", "suggested": True}, {"text": "不要，三步走完", "suggested": False}],
                   "suggestion": "要，随时可以跳过", "in_section": True, "resolvable": True, "why_not": None}
    # cli 之外也能调用，结果一样
    assert questions.listing(Project(ws.root).change(CHG)) == r["questions"]
    assert [q["id"] for q in questions.unanswered(Project(ws.root).change(CHG))] == [QID]
    out = ws.run("open-question", "list")[1]
    assert QID in out and "AI 的建议" in out and "aipm open-question resolve" in out


def test_template_skeleton_is_not_a_question_and_old_style_questions_still_count(ws):
    ws.to_design()  # spec.md 从模板生成，待定问题一节只有空的骨架
    assert [q["doc"] for q in listed(ws)["questions"]] == ["intent.md"]
    assert not docs.parse(spec_text(ws), "spec.md").problems
    # 没有候选、没有建议的老写法：照样是问题，照样能用命令回答
    ws.write_body("spec.md", SPEC_BODY.replace("- [ ]\n", f"- [ ] {QUESTION}\n"))
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")
    assert ws.run("submit")[0] == 0
    [q] = [q for q in listed(ws)["questions"] if q["doc"] == "spec.md"]
    assert (q["id"], q["options"], q["suggestion"], q["resolvable"]) == (QID, [], None, True)
    assert resolve(ws, QID, "--text", "要")[0] == 0
    assert f"- [x] {QUESTION}\n  - 答案 <!-- @answer -->：要\n" in spec_text(ws)
    assert ws.check()["D3"]["status"] == "pass" and ws.check()["D4"]["status"] == "pass"


# ---------- 回答：审查不作废，批准走得通 ----------

def test_answering_at_design_keeps_the_review_and_then_approval_goes_through(ws):
    awaiting_design(ws)
    code, out = ws.run("approve", "--by", "alice")
    assert code == 2 and "还有 1 个待定问题没有回答" in out and "aipm open-question" in out

    code, out = resolve(ws, QID, "--option", "1", "--json")
    assert code == 0, out
    r = json.loads(out)
    assert (r["question"], r["doc"], r["answer"], r["chose"], r["left"], r["commit"]) == (QID, "spec.md", "要，随时可以跳过", "suggestion", [], None)
    text = spec_text(ws)
    assert f"- [x] {QUESTION}" in text and "  - 答案 <!-- @answer -->：要，随时可以跳过\n" in text
    assert docs.without_section(md.split_front_matter(text)[1], "spec.md", "open-questions") == docs.without_section(SPEC_Q, "spec.md", "open-questions")
    assert ws.status()["state"] == "awaiting_approval"  # 回答不是批准
    checks = ws.check()
    assert checks["D3"]["status"] == "pass" and checks["D4"]["status"] == "pass" and checks["D2"]["status"] == "pass"
    [q] = [q for q in listed(ws)["questions"] if q["doc"] == "spec.md"]
    assert (q["answered"], q["answer"], q["resolvable"]) == (True, "要，随时可以跳过", False)

    code, out = ws.run("approve", "--by", "alice")
    assert code == 0, out
    s = ws.status()
    assert s["stage"] == "architect"
    assert s["approvals"][-1]["sha256"] == hashlib.sha256((ws.dir / "spec.md").read_bytes()).hexdigest()  # 答案随批准一起定下来


def test_an_edit_elsewhere_after_answering_still_voids_the_review(ws):
    awaiting_design(ws)
    assert resolve(ws, QID, "--text", "要")[0] == 0
    assert ws.check()["D4"]["status"] == "pass"
    ws.write_body("spec.md", md.split_front_matter(spec_text(ws))[1].replace("共三步", "共五步"))
    assert ws.check()["D4"]["status"] == "fail"
    # 9.4 之前这里批准被拒绝（退出码 1）。现在审查作废照样成立，只是批准不再被拒：签名先记下，等重新审查通过才生效，
    # 阶段不前进（详见 tests/test_reapproval.py）
    code, out = ws.run("approve", "--by", "alice")
    assert code == 0 and ws.status()["stage"] == "design" and ws.status()["rereview"]["state"] == "waiting", out


def test_answering_at_plan_lets_the_requirement_be_approved(ws):
    asked = INTENT_BODY.replace("- [x] 引导能否跳过？可以", "- [ ] 老用户要不要也看到引导？\n  - 候选 <!-- @option -->：要\n"
                                "  - 候选 <!-- @option -->：不要\n  - AI 的建议 <!-- @suggestion -->：不要")
    ws.write_body("intent.md", asked)
    ws.write_trace(success_criteria=TRACE_SC)
    code, out = ws.run("submit")
    assert code == 0 and ws.status()["state"] == "awaiting_approval" and "aipm open-question" in out
    qid = questions.question_id("intent.md", "老用户要不要也看到引导？")
    code, out = resolve(ws, qid, "--option", "1", "--json")
    assert code == 0 and json.loads(out)["chose"] == "option", out  # 选了不是 AI 建议的那个候选
    assert ws.run("approve", "--by", "alice")[0] == 0 and ws.status()["stage"] == "design"


def test_the_answer_is_recorded_as_a_human_action(ws):
    awaiting_design(ws)
    before = len(history.read(Project(ws.root)))
    assert resolve(ws, QID, "--text", "只在第二步之后可以跳过")[0] == 0
    rows = history.read(Project(ws.root))[before:]
    human = [e for e in rows if e["type"] == "human"]
    [answered] = [e for e in rows if e["type"] == "open_question"]
    assert [(e["action"], e["actor"]["name"], e["stage"]) for e in human] == [("open-question", "alice", "design")]
    assert (answered["change"], answered["question"], answered["doc"], answered["stage"]) == (CHG, QID, "spec.md", "design")
    assert (answered["text"], answered["answer"], answered["chose"]) == (QUESTION, "只在第二步之后可以跳过", "other")
    assert answered["actor"] == {"kind": "human", "name": "alice"}
    audit = [json.loads(line) for line in (ws.state / "audit" / "human.jsonl").read_text(encoding="utf-8").splitlines()]
    payload = json.loads(audit[-1]["payload"]) if "payload" in audit[-1] else audit[-1]
    assert "open-question" in json.dumps(audit[-1], ensure_ascii=False) and QID in json.dumps(payload, ensure_ascii=False)
    code, out = ws.run("verify")
    assert code == 0, out


# ---------- 在变更的工作区里单独提交 ----------

@pytest.fixture
def gitws(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    repo(tmp_path, monkeypatch)
    assert cli.main(["new", "--title", "新手引导", "--by", "alice"]) == 0
    return DevWorkspace(tmp_path, capsys)


def test_the_answer_is_committed_alone_in_the_change_workspace(gitws):
    ws = gitws
    awaiting_design(ws)
    ws.commit_all("spec")
    (ws.work / "note.txt").write_text("别的没提交的改动\n", encoding="utf-8")
    code, out = resolve(ws, QID, "--option", "2", "--json")
    assert code == 0, out
    r = json.loads(out)
    head = git(ws.work, "rev-parse", "HEAD")
    assert r["commit"] == head and r["chose"] == "option"
    assert [l for l in git(ws.work, "show", "--name-only", "--format=%s", "HEAD").splitlines() if l] == [
        f"aipm: alice 回答 {CHG} 的待定问题（spec.md {QID}）", f"changes/{CHG}/spec.md"]
    assert git(ws.work, "status", "--porcelain", "--", f"changes/{CHG}/spec.md") == ""
    assert "note.txt" in git(ws.work, "status", "--porcelain")  # 别的改动没有被夹带进提交
    [e] = [e for e in history.read(Project(ws.root)) if e["type"] == "open_question"]
    assert e["refs"]["commits"] == [head]
    assert ws.check()["D4"]["status"] == "pass"
    assert ws.run("approve", "--by", "alice")[0] == 0 and ws.status()["stage"] == "architect"


def test_a_document_with_uncommitted_edits_is_not_answered(gitws):
    ws = gitws
    awaiting_design(ws)
    ws.commit_all("spec")
    path = ws.dir / "spec.md"
    path.write_text(path.read_text(encoding="utf-8") + "\n还没提交的一句\n", encoding="utf-8")
    code, out = resolve(ws, QID, "--text", "要")
    assert code == 2 and "有没提交的改动" in out
    assert f"- [ ] {QUESTION}" in path.read_text(encoding="utf-8")


# ---------- 失败的路径 ----------

def test_only_while_awaiting_approval_at_plan_or_design(ws):
    ws.to_design_filled()
    ws.write_body("spec.md", SPEC_Q)  # design 进行中：问题还在讨论
    code, out = resolve(ws, QID, "--text", "要")
    assert code == 2 and "design / in_progress" in out and "等待审批时回答" in out
    r = listed(ws)
    assert r["can_resolve"] is False and "等待审批时回答" in r["why_not"] and r["questions"][-1]["resolvable"] is True
    assert f"- [ ] {QUESTION}" in spec_text(ws)

    ws.review_pass("spec")
    assert ws.run("submit")[0] == 0 and resolve(ws, QID, "--text", "要")[0] == 0
    assert ws.run("approve", "--by", "alice")[0] == 0
    code, out = resolve(ws, QID, "--text", "要")  # architect 阶段
    assert code == 2 and "architect / in_progress" in out


def test_an_agent_session_cannot_answer(ws, monkeypatch):
    awaiting_design(ws)
    for role in ("designer", "planner", "reviewer"):
        code, out = ws.run_as(role, "open-question", "resolve", QID, "--text", "要")
        assert code == 2 and "只能由人执行" in out
    assert ws.run_as("designer", "open-question", "list")[0] == 0  # 只读的列出可以
    assert f"- [ ] {QUESTION}" in spec_text(ws)
    who = guard.Who(Project(ws.root), "designer", CHG, None, ws.work, ws.work)
    refused = guard.decide_bash(who, f"aipm open-question resolve {QID} --text 要")
    assert refused is not None and "回答待定问题" in refused
    assert guard.decide_bash(who, "aipm open-question list --json") is None


def test_no_signature_no_answer(ws, monkeypatch):
    awaiting_design(ws)
    monkeypatch.delenv("AIPM_SIGNING_KEY")
    code, out = resolve(ws, QID, "--text", "要")
    assert code == 2 and "--key" in out
    assert f"- [ ] {QUESTION}" in spec_text(ws)
    other, _ = signing_key("stranger")
    code, out = resolve(ws, QID, "--text", "要", "--key", str(other))
    assert code == 2 and "没有登记" in out
    assert not [e for e in history.read(Project(ws.root)) if e["type"] == "open_question"]


def test_unknown_and_already_answered_questions_are_refused(ws):
    awaiting_design(ws)
    code, out = resolve(ws, "spec.md:deadbeef", "--text", "要")
    assert code == 2 and "没有待定问题 spec.md:deadbeef" in out and QID in out
    assert resolve(ws, QID, "--text", "要")[0] == 0
    code, out = resolve(ws, QID, "--text", "不要")
    assert code == 2 and "已经回答过了（答案：要）" in out
    assert "  - 答案 <!-- @answer -->：要\n" in spec_text(ws)
    old = questions.question_id("intent.md", "引导能否跳过？可以")
    code, out = resolve(ws, old, "--text", "可以")
    assert code == 2 and "已经回答过了" in out


@pytest.mark.parametrize("args, message", [
    (("--text", "要\n还有一句"), "写成一行"),
    (("--text", "   "), "不能是空的"),
    (("--text", "要 <!-- @answer -->"), "<!--"),
    (("--text", "<待定>"), "尖括号"),
    (("--text", "长" * 2001), "答案太长"),
    (("--option", "3"), "1 到 2 之间"),
    (("--option", "0"), "1 到 2 之间"),
])
def test_bad_answers_are_refused_and_nothing_changes(ws, args, message):
    awaiting_design(ws)
    before = spec_text(ws)
    code, out = resolve(ws, QID, *args)
    assert code == 2 and message in out
    assert spec_text(ws) == before


def test_option_needs_options(ws):
    awaiting_design(ws, SPEC_BODY.replace("- [ ]\n", f"- [ ] {QUESTION}\n"))
    code, out = resolve(ws, QID, "--option", "1")
    assert code == 2 and "没有候选答案" in out


def test_a_broken_document_is_not_answered(ws):
    awaiting_design(ws)
    broken = SPEC_Q.replace("  - AI 的建议 <!-- @suggestion -->：要，随时可以跳过", "  - AI 的建议 <!-- @suggestion -->：看情况")
    ws.write_body("spec.md", broken)
    assert any("看情况" in m for m in ws.check()["D2"]["messages"])  # 建议不是候选之一：结构问题，闸门不过
    [q] = [q for q in listed(ws)["questions"] if q["doc"] == "spec.md"]
    assert q["resolvable"] is False and "结构有问题" in q["why_not"]
    code, out = resolve(ws, QID, "--text", "要")
    assert code == 2 and "结构有问题" in out
    assert f"- [ ] {QUESTION}" in spec_text(ws)


def test_options_outside_a_question_are_a_structure_problem():
    stray = SPEC_BODY.replace("- [ ]\n", "- 候选 <!-- @option -->：要\n")
    assert any("只能写在某个待定问题" in p for p in docs.parse(stray, "spec.md").problems)
    outside = SPEC_BODY.replace("## 2. 验收标准", "- AI 的建议 <!-- @suggestion -->：要\n\n## 2. 验收标准")
    assert docs.parse(outside, "spec.md").problems
    twice = SPEC_Q.replace("  - AI 的建议", "  - AI 的建议 <!-- @suggestion -->：要，随时可以跳过\n  - AI 的建议", 1)
    assert any("第 1 个待定问题" in p for p in docs.parse(twice, "spec.md").problems)


def test_a_question_outside_the_section_is_listed_but_not_answered(ws):
    outside = SPEC_Q.replace("注册完成后跳转到引导页，共三步，可随时跳过。", "注册完成后跳转到引导页，共三步，可随时跳过。\n\n- [ ] 第三步要不要埋点？")
    awaiting_design(ws, outside)
    [q] = [q for q in listed(ws)["questions"] if q["text"] == "第三步要不要埋点？"]
    assert (q["in_section"], q["resolvable"]) == (False, False) and "这个复选框不在" in q["why_not"]
    code, out = resolve(ws, q["id"], "--text", "要")
    assert code == 2 and "这个复选框不在" in out


def test_an_approved_document_is_not_answered(ws):
    awaiting_design(ws)
    intent = ws.dir / "intent.md"
    intent.write_text(intent.read_text(encoding="utf-8").replace("- [x] 引导能否跳过？可以", "- [x] 引导能否跳过？可以\n- [ ] 后加的问题"),
                      encoding="utf-8")
    qid = questions.question_id("intent.md", "后加的问题")
    code, out = resolve(ws, qid, "--text", "要")
    assert code == 2 and "已经批准过了" in out


# ---------- 权限 ----------

def test_whoever_may_approve_the_stage_may_answer_and_others_need_the_permission(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AIPM_ROLE", raising=False)
    assert cli.main(["init"]) == 0
    config = tmp_path / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    _, pub = signing_key()
    helper_key, helper_pub = signing_key("helper")
    start = text.index("  approvers:")
    end = text.index("\n# ", start)
    config.write_text(text[:start] + f'  approvers:\n    - name: pm\n      key: "{pub}"\n      can: [approve:plan, approve:design]\n'
                      f'    - name: helper\n      key: "{helper_pub}"\n      can: [answer]\n' + text[end:], encoding="utf-8")
    assert cli.main(["new", "--title", "x", "--by", "pm"]) == 0
    ws = Workspace(tmp_path, capsys)
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0 and ws.run("approve")[0] == 0
    ws.write_body("spec.md", SPEC_Q)
    ws.write_trace(acceptance_criteria=TRACE_AC)
    ws.review_pass("spec")
    assert ws.run("submit")[0] == 0 and ws.status()["state"] == "awaiting_approval"
    code, out = resolve(ws, QID, "--text", "要", "--key", str(helper_key))
    assert code == 2 and "没有被授权执行 open-question" in out  # answer 是回答升级的问题，不是改文档
    assert resolve(ws, QID, "--text", "要")[0] == 0  # 能批准 design 的人能回答 design 的待定问题
    assert ws.run("approve")[0] == 0 and ws.status()["approvals"][-1]["by"] == "pm"


# ---------- 英文模板 ----------

def test_english_documents_get_an_english_answer_label(tmp_path, monkeypatch, capsys):
    from test_doc_ids import INTENT_EN, make
    ws = make(tmp_path, monkeypatch, capsys, "en")
    template = (ws.dir / "intent.md").read_text(encoding="utf-8")
    assert "<!-- @option -->" in template and "<!-- @suggestion -->" in template and listed(ws)["questions"] == []
    old = "- [x] Can the guide be skipped? Yes"
    assert old in INTENT_EN
    ws.write_body("intent.md", INTENT_EN.replace(old, "- [ ] Can the guide be skipped?\n  - Option <!-- @option -->: Yes\n"
                                                "  - Option <!-- @option -->: No\n  - Suggested by the AI <!-- @suggestion -->: Yes"))
    ws.write_trace(success_criteria=TRACE_SC)
    assert ws.run("submit")[0] == 0 and ws.status()["state"] == "awaiting_approval"
    qid = questions.question_id("intent.md", "Can the guide be skipped?")
    assert resolve(ws, qid, "--option", "2")[0] == 0
    text = (ws.dir / "intent.md").read_text(encoding="utf-8")
    assert "- [x] Can the guide be skipped?" in text and "  - Answer <!-- @answer -->: No\n" in text
    assert ws.run("approve", "--by", "alice")[0] == 0
