"""文档的小节和字段用稳定的标识认（审查报告 G7；02-engine.md 第 24 节）：

3. 引擎找小节、字段靠标识；换一种语言的模板写出来的文档，闸门的判定和中文的完全一样；没有标识的中文旧文档不改就能被认出来。
   标识不能被拿来蒙混：同一个标识出现两次、标识和内容对不上、写错地方，结果是失败或按最严的理解，不是放行。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from aipm import cli, docs, gates, lanes, review
from aipm.repo import Project

from conftest import INTENT_BODY, PLAN_BODY, SPEC_BODY, TRACE_AC, TRACE_REST, TRACE_SC, Workspace

INTENT_EN = """
# Intent: Onboarding

## 1. Whose problem is this <!-- @who -->

New users do not know what to do first; three in ten leave without doing anything.

## 2. Core value <!-- @value -->

A first useful action within one minute of signing up.

## 3. Smallest scenario <!-- @scenario -->

1. The user signs up
2. A three-step guide opens
3. The user creates something

## 4. Success criteria <!-- @success-criteria -->

### SC-1 First-week retention

- Statement <!-- @statement -->: first-week retention of new users goes up
- Measurable: yes
- Metric: d7_retention
- Target: >= 35%
- Observation window: 30 days

## 5. Out of scope <!-- @non-goals -->

- No feature tour for existing users

## 6. Assumptions made by the AI <!-- @assumptions -->

| # | Assumption | What breaks if it is wrong |
|---|---|---|
| 1 | The guide only shows on the first login | Rules for showing it again |

## 7. Open questions <!-- @open-questions -->

- [x] Can the guide be skipped? Yes
"""

SPEC_EN = """
# Spec: Onboarding

## 1. Functional details <!-- @details -->

### 1.1 Guide flow

After signing up the user lands on the guide: three steps, skippable at any time.

## 2. Acceptance criteria <!-- @acceptance-criteria -->

### AC-1 The guide opens after sign-up

- Success criterion: SC-1
- Precondition <!-- @precondition -->: the user has just signed up
- Action <!-- @action -->: click "Finish sign-up"
- Expected result <!-- @expected -->: the first step of the guide opens

## 5. Security and compliance <!-- @security -->

| Question | Answer | Notes |
|---|---|---|
| Involves authentication or permissions | no |  |

## 7. Assumptions made by the AI <!-- @assumptions -->

| # | Assumption | What breaks if it is wrong |
|---|---|---|
| 1 | Three steps | The number of pages |

## 8. Open questions <!-- @open-questions -->

- [ ]
"""

PLAN_EN = """
# Tech Plan: Onboarding

## 1. Overview <!-- @overview -->

A new guide page and the redirect to it.

## 2. Contract changes <!-- @contract-changes -->

| File | Summary | Backward compatible |
|---|---|---|
| `contracts/ui-manifest.yaml` | new guide page | yes |

- New external dependencies or services <!-- @new-dependencies -->: none

## 3. Data migration and rollback <!-- @migration-rollback -->

- Migration steps <!-- @migration-steps -->:
- Rollback steps <!-- @rollback-steps -->:
- Data loss after rollback:

## 4. Tasks <!-- @tasks -->

### T-01 Guide page

- Role: dev

### T-02 Redirect unit test

- Role: test

## 5. Test design <!-- @test-design -->

### TS-01 Redirect after sign-up

- Kind: unit

## 6. Monitoring <!-- @monitoring -->

| Monitor | Success criterion | Source | Target | Incident threshold |
|---|---|---|---|---|
| M-1 | SC-1 | analytics | >= 0.35 | < 0.20 |
"""

BODIES = {"zh": {"intent.md": INTENT_BODY, "spec.md": SPEC_BODY, "tech-plan.md": PLAN_BODY},
          "en": {"intent.md": INTENT_EN, "spec.md": SPEC_EN, "tech-plan.md": PLAN_EN}}

# 同一处改动在两种语言的文档里的写法：(阶段, 文档, 中文怎么改, 英文怎么改, 期望：{判定: 结果})
SECURITY_ZH = "## 5. 安全与合规\n\n| 问题 | 回答 | 说明 |\n|---|---|---|\n| 是否涉及认证或权限 | 是，要改登录 |  |\n\n## 7. AI 做的假设"
VARIANTS = {
    "as-is": ("architect", "tech-plan.md", [], [], {"A1": "pass", "A5": "pass", "A6": "pass", "declared-breaking": "False"}),
    "who-empty": ("plan", "intent.md", [("刚注册的用户不知道第一步该做什么，三成的人注册后没有任何操作就离开。", "")],
                  [("New users do not know what to do first; three in ten leave without doing anything.", "")], {"P1": "fail"}),
    "no-assumptions": ("plan", "intent.md", [("## 6. AI 做的假设", "## 6. 其他")],
                       [("## 6. Assumptions made by the AI <!-- @assumptions -->", "## 6. Other")], {"P3": "fail"}),
    "open-question": ("design", "spec.md", [("- [ ]", "- [ ] 引导要不要支持多语言？")],
                      [("- [ ]", "- [ ] Should the guide support other languages?")], {"D3": "fail"}),
    "ac-no-action": ("design", "spec.md", [("- 操作：点击“完成注册”", "- 操作：")],
                     [("- Action <!-- @action -->: click \"Finish sign-up\"", "- Action <!-- @action -->:")], {"D2": "fail"}),
    "security-yes": ("design", "spec.md", [("## 7. AI 做的假设", SECURITY_ZH)], [("| no |", "| Yes, login changes |")],
                     {"security-yes": "True"}),
    "declared-breaking": ("architect", "tech-plan.md", [("| 新增引导页 | 是 |", "| 删除旧字段 | 否 |")],
                          [("| new guide page | yes |", "| drop the old field | No |")], {"A5": "fail"}),
    "breaking-with-plan": ("architect", "tech-plan.md",
                           [("| 新增引导页 | 是 |", "| 删除旧字段 | 否 |"), ("- 迁移步骤：", "- 迁移步骤：双写"), ("- 回滚步骤：", "- 回滚步骤：切回")],
                           [("| new guide page | yes |", "| drop the old field | no, clients break |"),
                            ("- Migration steps <!-- @migration-steps -->:", "- Migration steps <!-- @migration-steps -->: dual write"),
                            ("- Rollback steps <!-- @rollback-steps -->:", "- Rollback steps <!-- @rollback-steps -->: switch back")],
                           {"A5": "pass"}),
    "dependency-blank": ("architect", "tech-plan.md", [("- 新增外部依赖或服务：无", "- 新增外部依赖或服务：")],
                         [("- New external dependencies or services <!-- @new-dependencies -->: none",
                           "- New external dependencies or services <!-- @new-dependencies -->:")], {"A6": "fail", "dependencies": "None"}),
    "dependency-redis": ("architect", "tech-plan.md", [("- 新增外部依赖或服务：无", "- 新增外部依赖或服务：Redis")],
                         [("- New external dependencies or services <!-- @new-dependencies -->: none",
                           "- New external dependencies or services <!-- @new-dependencies -->: Redis")], {"dependencies": "'Redis'"}),
    "no-monitor-row": ("architect", "tech-plan.md", [("| M-1 | SC-1 | analytics | >= 0.35 | < 0.20 |\n", "")],
                       [("| M-1 | SC-1 | analytics | >= 0.35 | < 0.20 |\n", "")], {"A1": "fail"}),
}


def make(tmp_path: Path, monkeypatch, capsys, lang: str) -> Workspace:
    root = tmp_path / lang
    root.mkdir()
    monkeypatch.chdir(root)
    assert cli.main(["init"]) == 0
    config = root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("  templates: zh", f"  templates: {lang}"), encoding="utf-8")
    assert cli.main(["new", "--title", "新手引导", "--by", "alice"]) == 0
    return Workspace(root, capsys)


def submit_and_approve(ws: Workspace) -> None:
    for argv in (("submit",), ("approve", "--by", "alice")):
        code, out = ws.run(*argv)
        assert code == 0, f"aipm {' '.join(argv)} 退出码 {code}：{out}"


def advance(ws: Workspace, lang: str, stage: str) -> None:
    """用这种语言的文档把变更推进到 stage 的开头（文档写好）。"""
    b = BODIES[lang]
    ws.write_body("intent.md", b["intent.md"])
    ws.write_trace(success_criteria=TRACE_SC)
    if stage == "plan":
        return
    submit_and_approve(ws)
    ws.write_body("spec.md", b["spec.md"])
    ws.write_trace(acceptance_criteria=TRACE_AC)
    if stage == "design":
        return
    ws.review_pass("spec")
    submit_and_approve(ws)
    ws.write_body("tech-plan.md", b["tech-plan.md"])
    ws.write_trace(**TRACE_REST)
    ws.review_clean()


def verdicts(ws: Workspace, stage: str) -> dict[str, str]:
    out = {k: v["status"] for k, v in ws.check(stage).items()}
    change = Project(ws.root).change(ws.change)
    with lanes.memoized():  # 通道规则里读文档的几条（不在 git 仓库里时 G2 跳过，直接问）
        out["security-yes"] = str(bool(lanes._evaluate_escalation(change, "spec_security_answers_yes", True)))
        out["declared-breaking"] = str(bool(lanes.declared_breaking(change)))
        out["dependencies"] = repr(lanes.declared_dependencies(change))
    return out


@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_gates_decide_the_same_for_chinese_and_english_documents(tmp_path, monkeypatch, capsys, variant):
    """不变量 3：同样的内容，一份是没有标识的中文旧文档，一份是英文模板写的、带标识的文档，每个闸门（和通道规则读文档的几处）的判定都一样。"""
    stage, doc, zh_edits, en_edits, expect = VARIANTS[variant]
    seen = {}
    for lang, edits in (("zh", zh_edits), ("en", en_edits)):
        ws = make(tmp_path, monkeypatch, capsys, lang)
        advance(ws, lang, stage)
        body = BODIES[lang][doc]
        for old, new in edits:
            assert old in body, (lang, old)
            body = body.replace(old, new)
        ws.write_body(doc, body)
        seen[lang] = verdicts(ws, stage)
    assert seen["zh"] == seen["en"]
    assert {k: seen["en"][k] for k in expect} == expect  # 每种改动都真的被读到了（不是两边都没看）


def test_english_templates_are_used_and_documents_written_from_them_pass(tmp_path, monkeypatch, capsys):
    ws = make(tmp_path, monkeypatch, capsys, "en")
    intent = (ws.dir / "intent.md").read_text(encoding="utf-8")
    assert "# Intent: 新手引导" in intent and "<!-- @open-questions -->" in intent and "待定问题" not in intent
    advance(ws, "en", "architect")
    results = ws.check("architect")
    assert all(r["status"] != "fail" for r in results.values()), {k: v["messages"] for k, v in results.items() if v["status"] == "fail"}
    assert ws.run("submit")[0] == 0 and ws.status()["stage"] in ("architect", "develop")


def test_spec_and_plan_are_created_from_the_configured_templates(tmp_path, monkeypatch, capsys):
    ws = make(tmp_path, monkeypatch, capsys, "en")
    ws.write_body("intent.md", INTENT_EN)
    ws.write_trace(success_criteria=TRACE_SC)
    submit_and_approve(ws)
    spec = (ws.dir / "spec.md").read_text(encoding="utf-8")
    assert "# Spec: 新手引导" in spec and "<!-- @security -->" in spec


def test_an_english_document_missing_a_section_fails(tmp_path, monkeypatch, capsys):
    ws = make(tmp_path, monkeypatch, capsys, "en")
    ws.write_body("intent.md", INTENT_EN.replace("## 2. Core value <!-- @value -->", "## 2. Core value"))
    ws.write_trace(success_criteria=TRACE_SC)
    results = ws.check("plan")
    assert results["P1"]["status"] == "fail" and "@value" in "".join(results["P1"]["messages"])
    # 显示名从配置的模板里取：说明里是英文模板的标题
    assert "Core value" in "".join(results["P1"]["messages"])


# ---------- 蒙混 ----------

def parse(body: str, name: str = "intent.md") -> docs.Doc:
    return docs.parse(body, name)


def test_old_chinese_documents_without_ids_are_recognised():
    doc = parse(INTENT_BODY)
    assert not doc.problems
    assert [s.sid for s in doc.sections] == ["who", "value", "scenario", "success-criteria", "non-goals", "assumptions", "open-questions"]
    plan = parse(PLAN_BODY, "tech-plan.md")
    assert plan.fields("contract-changes") == {"new-dependencies": "无"} and not plan.problems
    assert parse(SPEC_BODY, "spec.md").block_fields("AC-1")["action"] == "点击“完成注册”"


def test_a_marker_on_an_empty_section_does_not_hide_questions_written_elsewhere():
    body = INTENT_EN.replace("## 7. Open questions <!-- @open-questions -->\n\n- [x] Can the guide be skipped? Yes",
                             "## 7. Open questions <!-- @open-questions -->\n\n## 8. Questions\n\n- [ ] Who approves the copy?")
    doc = parse(body)
    assert doc.unchecked("open-questions") == [] and doc.open_questions() == ["Who approves the copy?"]


def test_the_same_section_twice_is_a_problem_and_both_are_read():
    body = INTENT_EN + "\n## 9. More open questions <!-- @open-questions -->\n\n- [ ] Is it paid?\n"
    doc = parse(body)
    assert any("@open-questions 出现了 2 次" in p for p in doc.problems)
    assert "Is it paid?" in doc.open_questions()
    # 中文旧名和英文标识指向同一节：同样算重复
    mixed = INTENT_EN + "\n## 待定问题\n\n- [ ] 要不要收费？\n"
    assert any("出现了 2 次" in p for p in parse(mixed).problems)
    # 旧文档里两节都叫“待定问题”：都算（原来只看第一个）
    legacy = INTENT_BODY + "\n## 8. 待定问题（续）\n\n- [ ] 要不要收费？\n"
    assert "要不要收费？" in parse(legacy).open_questions() and parse(legacy).problems


def test_structure_problems_fail_the_gate_that_reads_the_document(tmp_path, monkeypatch, capsys):
    ws = make(tmp_path, monkeypatch, capsys, "en")
    ws.write_body("intent.md", INTENT_EN + "\n## 9. Whose problem again <!-- @who -->\n\nsomeone\n")
    ws.write_trace(success_criteria=TRACE_SC)
    assert ws.check("plan")["P1"]["status"] == "fail"


@pytest.mark.parametrize("body, said", [
    (PLAN_EN + "\n- Rollback steps <!-- @rollback-steps -->: switch back\n", "只能写在 @migration-rollback 那一节里"),
    (PLAN_EN.replace("## 1. Overview <!-- @overview -->", "## 1. Overview <!-- @overvew -->"), "不认识的小节标识 @overvew"),
    (PLAN_EN.replace("## 1. Overview <!-- @overview -->", "## 1. Overview <!-- @Overview -->"), "标识的写法不对"),
    (PLAN_EN.replace("## 1. Overview <!-- @overview -->", "## 1. Overview <!-- @overview --> <!-- @risks -->"), "一行里有 2 个标识"),
    (PLAN_EN.replace("A new guide page", "A new guide page <!-- @tasks -->"), "只能写在二级标题"),
    (PLAN_EN.replace("## 1. Overview <!-- @overview -->", "## 1. Overview <!-- @rollback-steps -->"), "写在了标题"),
])
def test_misplaced_or_misspelt_markers_are_problems(body, said):
    doc = parse(body, "tech-plan.md")
    assert any(said in p for p in doc.problems), doc.problems


def test_a_duplicated_field_counts_as_not_filled():
    body = PLAN_EN.replace("- Rollback steps <!-- @rollback-steps -->:",
                           "- Rollback steps <!-- @rollback-steps -->:\n- Rollback steps <!-- @rollback-steps -->: switch back")
    doc = parse(body, "tech-plan.md")
    assert doc.fields("migration-rollback")["rollback-steps"] is None and any("出现了 2 次" in p for p in doc.problems)


def test_the_review_fingerprint_only_skips_the_questions_of_a_well_formed_document():
    clean = docs.without_section(SPEC_EN, "spec.md", "open-questions")
    assert "Open questions" not in clean and "Acceptance criteria" in clean
    # 把 @open-questions 也挂到验收标准那一节上：结构有问题，一节都不去掉，验收标准的改动不会被指纹漏掉
    tricky = SPEC_EN.replace("## 2. Acceptance criteria <!-- @acceptance-criteria -->", "## 2. Acceptance criteria <!-- @open-questions -->")
    assert docs.without_section(tricky, "spec.md", "open-questions") == tricky
    assert "## 8. 待定问题" not in review._strip_questions(SPEC_BODY, "spec.md")  # 旧文档照旧


def test_the_hotfix_intent_is_filled_by_identifier_in_any_language(tmp_path, monkeypatch, capsys):
    import subprocess
    root = tmp_path / "hot"
    root.mkdir()
    monkeypatch.chdir(root)
    assert cli.main(["init"]) == 0
    config = root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("  templates: zh", "  templates: en"), encoding="utf-8")
    assert cli.main(["new", "--title", "登录报错", "--lane", "hotfix", "--origin", "incident", "--rollback", "attempted",
                     "--scope", "src/login/**", "--test-path", "tests/unit/test_login.py", "--by", "alice"]) == 0
    text = (root / "changes" / "CHG-0001" / "intent.md").read_text(encoding="utf-8")
    doc = docs.parse(text, "intent.md")
    assert "线上故障：登录报错" in doc.section("problem") and "hotfix" in doc.section("basis")
    assert "### SC-1 故障不再发生" in text and doc.block_fields("SC-1")["statement"] == "故障场景不再复现"


def test_prompts_name_sections_by_identifier():
    """提示词里提到小节的地方都带着标识：模板换成别的语言，角色照样找得到那一节。"""
    names = {name: sid for doc in docs.SECTIONS.values() for sid, legacy in doc.items() for name in legacy if len(name) > 2}
    root = Path(__file__).resolve().parents[1] / "templates" / "prompts"
    missing = []
    for path in sorted(root.glob("*.md")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for name, sid in names.items():
                if f"“{name}”" in line and f"@{sid}" not in line:
                    missing.append(f"{path.name}:{n} “{name}”")
    assert not missing, missing
