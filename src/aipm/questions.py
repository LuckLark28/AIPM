"""需求文档里的待定问题（@open-questions）：列出、回答。规则见 docs/design/02-engine.md 24.2.1。

- 列出（listing）只读，cli 之外也能调用（之后的待人处理汇总用它）。每个问题有一个标识：`<文档>:<问题原文的哈希前 8 位>`，
  例如 `spec.md:3f2a9c1b`。用原文的哈希而不用序号：AI 在讨论里增删了问题，序号会指到别的问题上；原文变了，标识也就变了，
  人照着旧标识回答会被拒绝，不会答到另一个问题上。
- 回答（prepare）只改待定问题那一节：把那个问题勾上，在它下面写一行答案（@answer）。改完之后核对：文档没有结构问题、
  去掉待定问题一节之后的内容一字没变（独立审查的指纹在等审批时就是不看这一节，review.stale）、只有这个问题变成了已回答，
  答案读得回来。核对不过就不改，命令失败。
- 签名、写文件、提交、流转记录由命令做（cli.cmd_open_question_resolve）。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from . import docs, md
from .repo import AipmError, Change, git

DOCS = ("intent.md", "spec.md")  # 有待定问题一节的文档（和闸门 D3、审批前的核对读的一样，gates.open_questions）
STAGES = ("plan", "design")      # 待定问题在这两个阶段出阶段时转给人，批准之前要答完（01-protocol.md 第 10 节）
MAX_ANSWER = 2000
_CHECKBOX = re.compile(r"^(\s*[-*]\s+)\[ \]")
_INDENT = re.compile(r"^(\s*)")


def question_id(doc: str, text: str) -> str:
    return f"{doc}:{hashlib.sha256(' '.join(text.split()).encode('utf-8')).hexdigest()[:8]}"


def listing(change: Change) -> list[dict]:
    """一个变更现在的文档里的待定问题，按文档、按出现的顺序。每一项：
    id、doc、text（原文）、answered、answer（引擎写回的答案；人手工写在问题后面的旧写法是 null）、options（候选答案，
    每个带 suggested：是不是 AI 的建议）、suggestion（AI 的建议，可以没有候选答案）、in_section（在不在待定问题那一节）、
    resolvable（文档这一侧能不能用命令回答）和 why_not（不能时的原因）。变更的状态对不对（要在等审批）由 state_problem 判断。

    不在待定问题那一节的、没勾的复选框也列出来（闸门 D3 同样算它是没回答的问题），但回答它要改正文，命令不改。"""
    out: list[dict] = []
    for name in DOCS:
        text = change.read(name)
        if text is None:
            continue
        doc = docs.parse(text, name)
        found = doc.questions()
        counts: dict[str, int] = {}
        for q in found:
            qid = question_id(name, q.text)
            counts[qid] = counts.get(qid, 0) + 1
        for q in found:
            qid = question_id(name, q.text)
            why = ("已经回答过了" if q.checked else
                   "文档的结构有问题，先让 AI 改好：" + "；".join(doc.problems)[:300] if doc.problems else
                   "同一个问题在文档里写了两次，先让 AI 合成一个" if counts[qid] > 1 else None)
            out.append({"id": qid, "doc": name, "text": q.text, "answered": q.checked, "answer": q.answer if q.checked else None,
                        "options": [{"text": o, "suggested": o == q.suggestion} for o in dict.fromkeys(q.options)],
                        "suggestion": q.suggestion, "in_section": True, "resolvable": why is None, "why_not": why})
        asked = {q.text for q in found if not q.checked}
        for t in doc.open_questions():
            if t in asked:
                continue
            out.append({"id": question_id(name, t), "doc": name, "text": t, "answered": False, "answer": None, "options": [],
                        "suggestion": None, "in_section": False, "resolvable": False,
                        "why_not": f"这个复选框不在{docs.label(change.project, name, 'open-questions')}那一节里：回答它要改正文，"
                                   "会让独立审查作废。让 AI 把它挪进待定问题那一节，或者驳回（aipm reject）"})
    return out


def unanswered(change: Change) -> list[dict]:
    return [q for q in listing(change) if not q["answered"]]


def state_problem(status: dict) -> str | None:
    """变更现在能不能回答待定问题：只在 plan、design 阶段等待审批时。"""
    from . import handoff  # 避免循环导入
    if handoff.suspended(status):
        p = handoff.suspended(status)
        return (f"已暂缓（{p.get('by') or '人'} 叫停：{p.get('quote')}），暂缓期间不能回答待定问题。"
                f"先 aipm resume 回到暂缓之前的状态（{p.get('from')}），再回答")
    if status["state"] != "awaiting_approval" or status["stage"] not in STAGES:
        return (f"现在是 {status['stage']} / {status['state']}。待定问题只在 plan、design 阶段等待审批时回答"
                "（出阶段时还有问题，引擎转给人；批准之前要答完）")
    r = status.get("rereview") or {}
    if r.get("state") == "waiting":  # 已签名、等重新审查（03-workbench.md 9.4）：文档只读
        return (f"{r.get('by')} 已经在 {r.get('signed_at')} 签名批准，在等重新审查，这期间文档只读。"
                "要改先撤回签名（aipm approve --withdraw --reason）")
    return None


@dataclass
class Plan:
    doc: str
    question: dict
    answer: str
    chose: str        # suggestion（选了 AI 的建议）、option（选了别的候选）、other（自己写的）
    before: str
    after: str


def _clean_answer(answer: str) -> str:
    value = (answer or "").strip()
    if not value:
        raise AipmError("答案不能是空的。")
    if "\n" in value or "\r" in value:
        raise AipmError("答案写成一行：它写在问题下面的一个字段行里。要分几点说的，用分号隔开。")
    if "<!--" in value or "-->" in value:
        raise AipmError("答案里不能有 <!-- 或 -->：那是引擎认小节和字段用的注释的写法。")
    if md.is_blank_value(value):
        raise AipmError("答案不能整个写在尖括号里（<...> 是模板的占位，引擎读的时候当成没填）。")
    if len(value) > MAX_ANSWER:
        raise AipmError(f"答案太长（{len(value)} 字，最多 {MAX_ANSWER} 字）。长的说明在讨论里让 AI 写进文档的正文。")
    return value


def _approved(status: dict, doc: str) -> bool:
    latest = None
    for a in status.get("approvals") or []:
        if a.get("artifact") == doc:
            latest = a
    return bool(latest and latest.get("decision") == "approved")


def prepare(change: Change, qid: str, text: str | None = None, option: int | None = None) -> Plan:
    """算出回答之后的文档，并核对它只动了这个问题。不写任何东西。
    change 也可以是需求候选的需求文档、草稿（reqdoc.DocSet，02-engine.md 第 28 节）：同样的核对，不看工作区。"""
    found = [q for q in listing(change) if q["id"] == qid]
    if not found:
        known = "、".join(q["id"] for q in unanswered(change)) or "没有"
        where = "--change" if getattr(change, "workspace", None) is not None else "--draft" if change.id.startswith("D-") else "--candidate"
        raise AipmError(f"{change.id} 现在的文档里没有待定问题 {qid}（问题的原文改过，标识也会变）。"
                        f"没回答的问题：{known}。用 aipm open-question list {where} {change.id} 查看")
    q = found[0]
    if q["answered"]:
        raise AipmError(f"{qid} 已经回答过了" + (f"（答案：{q['answer']}）" if q["answer"] else "")
                        + "。要改答案，在讨论里让 AI 改，或者驳回（aipm reject）")
    if not q["resolvable"]:
        raise AipmError(f"{qid} 不能用这个命令回答：{q['why_not']}")
    if (text is None) == (option is None):
        raise AipmError("给出答案：--text <答案>，或 --option <第几个候选答案>（二选一）。")
    options = [o["text"] for o in q["options"]]
    if option is not None:
        if not options:
            raise AipmError(f"{qid} 没有候选答案，用 --text 写答案。")
        if not 1 <= option <= len(options):
            raise AipmError(f"{qid} 有 {len(options)} 个候选答案，--option 要在 1 到 {len(options)} 之间。")
        text = options[option - 1]
    answer = _clean_answer(text or "")
    status = change.status
    if _approved(status, q["doc"]):
        raise AipmError(f"{q['doc']} 已经批准过了，批准之后文档只读。要改用 aipm regress 退回那个阶段")
    project = change.project
    if project.uses_git and getattr(change, "workspace", None) is not None:  # 候选的需求文档（reqdoc.DocSet）在状态分支上，只由引擎写
        rel = f"changes/{change.id}/{q['doc']}"
        dirty = git(change.workspace, "status", "--porcelain", "--untracked-files=all", "--", rel)
        if dirty:
            raise AipmError(f"{q['doc']} 有没提交的改动（{dirty.strip()[:80]}）：先提交，再回答。回答会单独做成一个提交，"
                            "不能把别的改动夹带进去")
    before = change.read(q["doc"]) or ""
    after = answered_text(before, q["doc"], q["text"], answer, docs.answer_label(project))
    _verify(before, after, q["doc"], qid, answer)
    chose = "suggestion" if answer == q["suggestion"] else "option" if answer in options else "other"
    return Plan(q["doc"], q, answer, chose, before, after)


def answered_text(text: str, name: str, question: str, answer: str, label: str) -> str:
    """把待定问题那一节里原文是 question 的那个问题勾上，在它下面写一行答案。问题下面已经有一行答案（@answer）时换掉它的值。"""
    body = md.split_front_matter(text)[1]
    front = text[: len(text) - len(body)]
    lines = body.splitlines(keepends=True)
    visible = _visible(lines)
    section, hits, starts = None, [], []
    for i, (raw, seen) in enumerate(zip(lines, visible)):
        if seen is None:
            continue
        if raw.startswith("## "):
            head = docs.Doc(raw, name)
            section = head.sections[0].sid if head.sections else None
            continue
        if section != "open-questions":
            continue
        m = docs._QUESTION.match(seen.rstrip("\r\n"))
        if m:
            starts.append(i)
            if m.group(2).strip() == question and m.group(1) == " ":
                hits.append(i)
    if len(hits) != 1:
        raise AipmError("在待定问题那一节里找不到这个问题" if not hits else "同一个问题在待定问题那一节里写了两次")
    at = hits[0]
    end = len(lines)  # 这个问题的范围：到下一个问题、下一个标题
    for j in range(at + 1, len(lines)):
        if j in starts or lines[j].startswith("#"):
            end = j
            break
    last, existing, indent = at, None, None
    for j in range(at + 1, end):
        seen = visible[j]
        if seen is None or not seen.strip():
            continue
        last = j
        if md._FIELD.match(seen):
            indent = indent if indent is not None else _INDENT.match(lines[j]).group(1)
            marks = docs._MARK.findall(lines[j])
            key = md._FIELD.match(docs._COMMENT.sub("", lines[j])).group(1).strip()
            if "answer" in marks or (not marks and key in docs.FIELDS["answer"][1]):
                existing = j
    newline = "\r\n" if lines[at].endswith("\r\n") else "\n"
    lines[at] = _CHECKBOX.sub(r"\1[x]", lines[at], count=1)
    colon = ": " if label.isascii() else "："
    if existing is not None:  # 标识是不带冒号的注释，行里第一个冒号就是字段名和值的分隔
        raw = lines[existing]
        tail = "\r\n" if raw.endswith("\r\n") else "\n" if raw.endswith("\n") else newline
        core = raw[: len(raw) - (len(tail) if raw.endswith(tail) else 0)]
        cut = min(i for i in (core.find("："), core.find(":")) if i >= 0) + 1
        lines[existing] = core[:cut] + (" " if core[cut - 1] == ":" else "") + answer + tail
    else:
        indent = indent if indent is not None else _INDENT.match(lines[at]).group(1) + "  "
        if not lines[last].endswith("\n"):
            lines[last] += newline
        lines.insert(last + 1, f"{indent}- {label} <!-- @answer -->{colon}{answer}{newline}")
    return front + "".join(lines)


def _visible(lines: list[str]) -> list[str | None]:
    """每一行去掉注释之后的内容；整行都在一段跨行的注释里时是 None（和解析时一样，这样的行不算）。"""
    out: list[str | None] = []
    inside = False
    for raw in lines:
        line = raw
        if inside:
            if "-->" not in line:
                out.append(None)
                continue
            line, inside = line.split("-->", 1)[1], False
        line = docs._COMMENT.sub("", line)
        if "<!--" in line:
            line, inside = line.split("<!--", 1)[0], True
        out.append(line)
    return out


def _verify(before: str, after: str, name: str, qid: str, answer: str) -> None:
    """回答只动了这个问题：没有结构问题；去掉待定问题一节之后一字没变；问题的集合没变，只有这一个变成已回答，答案读得回来。"""
    a, b = docs.parse(before, name), docs.parse(after, name)
    why = None
    if b.problems:
        why = "改完之后文档有结构问题：" + "；".join(b.problems)[:300]
    elif docs.without_section(before, name, "open-questions") != docs.without_section(after, name, "open-questions"):
        why = "改到了待定问题那一节以外的地方"
    else:
        old = [(question_id(name, q.text), q.checked) for q in a.questions()]
        new = [(question_id(name, q.text), q.checked) for q in b.questions()]
        expect = [(i, c or i == qid) for i, c in old]
        mine = [q for q in b.questions() if question_id(name, q.text) == qid]
        if new != expect or len(mine) != 1 or mine[0].answer != answer or a.open_questions() == b.open_questions():
            why = "改完之后读回来的问题和答案对不上"
    if why:
        raise AipmError(f"没有回答：{why}。文档没有改。这份文档的写法引擎没法只改这一个问题，在讨论里让 AI 把待定问题一节理一下")
