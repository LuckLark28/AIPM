"""变更文档的结构：小节和字段用稳定的标识认，不靠显示的文字（审查报告 G7，规则见 docs/design/02-engine.md 第 24 节）。

写法：标识是一个 HTML 注释，写在二级标题或字段行上，渲染出来看不见：

    ## 7. 待定问题 <!-- @open-questions -->
    - 回滚步骤 <!-- @rollback-steps -->：切回旧版本

显示的标题和语言放在模板里（templates/change/ 是中文，templates/change/en/ 是英文，项目也可以用自己的模板目录），
引擎只认标识。没有标识的旧文档按中文的小节名认（LEGACY_*），不改就能继续用。

标识不能拿来蒙混，有问题时按失败或最严的理解，不放行：
- 同一个小节（标识，或没有标识时按旧的中文名）出现两次、同一个字段在同一处出现两次、标识写错了（不认识、写错地方、
  字段写到了别的小节里），都记进 problems，读这份文档的闸门（intent 是 P1，spec 是 D2，tech-plan 是 A1）失败。
- 同一个小节出现几次时，读内容的地方把它们合在一起看（待定问题都算、回答“是”的都算）；读必填字段的地方当作没填。
- 待定问题不只看标着 @open-questions 的那一节：文档里任何地方没勾的、有文字的复选框（@lite-confirm 那一节除外）都算待定问题。
  把标识挂在一个空小节上、真正的问题写在别处，问题照样算。
- @open-questions 里每个复选框是一个问题，下面可以有候选答案（@option，可以写几次）、AI 的建议（@suggestion，要和一个候选相同）、
  答案（@answer，引擎回答时写）。这几个字段只能写在某个问题下面（02-engine.md 24.2.1，读写在 questions.py）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from . import md
from .repo import AipmError, Project, load_yaml, resource_root

# 每种文档里引擎认得的小节：标识 → 没有标识的旧文档里的中文小节名（标题里包含它就算；几个都包含时取最长的那个）
SECTIONS = {
    "intent.md": {
        "who": ["解决谁的问题"], "value": ["核心价值"], "scenario": ["最小场景"], "success-criteria": ["成功标准"],
        "non-goals": ["不做什么"], "assumptions": ["AI 做的假设"], "open-questions": ["待定问题"],
        # 简版（intent-lite.md）
        "problem": ["问题"], "basis": ["依据"], "lite-confirm": ["确认不触及"],
    },
    "spec.md": {
        "details": ["功能细节"], "acceptance-criteria": ["验收标准"], "ui": ["UI/UX"], "brand": ["品牌规范"],
        "security": ["安全与合规"], "non-functional": ["非功能要求"], "assumptions": ["AI 做的假设"], "open-questions": ["待定问题"],
    },
    "tech-plan.md": {
        "overview": ["方案概述"], "contract-changes": ["契约改动"], "migration-rollback": ["数据迁移与回滚"], "tasks": ["任务"],
        "test-design": ["测试设计"], "monitoring": ["监控"], "risks": ["风险"],
    },
}
# 引擎读的字段：标识 → (在哪里，旧的中文字段名)。“在哪里”是小节的标识，或 AC、SC（`### AC-n`、`### SC-n` 条目里）
FIELDS = {
    "precondition": ("AC", ["前置条件"]), "action": ("AC", ["操作"]), "expected": ("AC", ["预期结果"]),
    "statement": ("SC", ["表述"]),
    "new-dependencies": ("contract-changes", ["新增外部依赖或服务"]),
    "migration-steps": ("migration-rollback", ["迁移步骤"]), "rollback-steps": ("migration-rollback", ["回滚步骤"]),
    "staged-rollout": ("migration-rollback", ["灰度步骤"]),
    # 待定问题下面的候选答案、AI 的建议、人的答案（写在 @open-questions 里某个问题的复选框下面，见 questions.py）
    "option": ("open-questions", ["候选"]), "suggestion": ("open-questions", ["AI 的建议"]), "answer": ("open-questions", ["答案"]),
}
QUESTION_FIELDS = ("option", "suggestion", "answer")
REPEATABLE = ("option",)  # 同一个问题下面可以写几次的字段
# 有勾选含义、不是待定问题的复选框所在的小节
CHECKLISTS = ("open-questions", "lite-confirm")
DOC_NAMES = tuple(SECTIONS)

_MARK = re.compile(r"<!--\s*@([a-z][a-z0-9-]*)\s*-->")
_NEAR = re.compile(r"<!--\s*@")  # 像标识、但写法不对的注释
_SENTINEL = "\x00@{}\x00"
_FOUND = re.compile(r"\x00@([a-z0-9-]+)\x00")
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_NUMBER = re.compile(r"^\s*[\d.]+[.、)]?\s*")
_BLOCK = re.compile(r"^###\s+((AC|SC)-\d+)\b")
_CHECK = re.compile(r"^\s*[-*]\s+\[ \]\s*(\S.*)$")
_QUESTION = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s*(.*)$")  # @open-questions 里的一个问题（勾了的、没勾的都算）
QUESTION_BLOCK = "?"  # 问题在解析时当作一个条目（和 `### AC-n` 一样），条目名是 ?1、?2……
LEGACY_VOCABULARY = {"yes": ["是"], "no": ["否"], "none": ["无", "没有", "none", "None", "无。"]}


@dataclass
class Section:
    title: str                 # 显示的标题（去掉注释和编号）
    sid: str | None            # 标识；没有标识时按旧的中文名认出来的标识；认不出是 None
    marked: bool               # 标识是写出来的（不是按旧名认的）
    lines: list[tuple[str, str | None, str | None]] = field(default_factory=list)  # (去掉注释的行, 字段标识, 所在条目 AC-n/SC-n)

    @property
    def content(self) -> str:
        return "\n".join(line for line, _, _ in self.lines)


@dataclass
class Question:
    """@open-questions 里的一个问题。answer 是引擎写回的答案（@answer）；人手工写在问题后面的旧写法读不出答案，只知道勾了。"""
    block: str                  # ?1、?2……：文档里第几个问题
    text: str                   # 问题的原文（去掉复选框）
    checked: bool
    options: list[str] = field(default_factory=list)   # 候选答案（@option），空值不算
    suggestion: str | None = None                        # AI 的建议（@suggestion）
    answer: str | None = None                            # 答案（@answer）


class Doc:
    """一份变更文档（intent.md、spec.md、tech-plan.md）的结构。text 可以带 front matter。"""

    def __init__(self, text: str | None, name: str):
        if name not in SECTIONS:
            raise ValueError(name)
        self.name = name
        self.problems: list[str] = []
        self.sections: list[Section] = []
        self.head = Section("", None, False)  # 第一个二级标题之前的内容（旧文档的条目可能写在这里）
        self._parse(md.split_front_matter(text)[1] if text else "")

    # ---------- 解析 ----------

    def _parse(self, body: str) -> None:
        vocab = SECTIONS[self.name]

        def keep(m: re.Match) -> str:
            mark = _MARK.fullmatch(m.group(0))
            if mark:
                return _SENTINEL.format(mark.group(1))
            if _NEAR.match(m.group(0)):
                self.problems.append(f"{self.name}：标识的写法不对：{' '.join(m.group(0).split())[:60]}（应当是 <!-- @小写字母和连字符 -->）")
            return ""

        body = _COMMENT.sub(keep, body)
        current: Section | None = None
        block = None
        asked = 0
        for raw in body.splitlines():
            marks = _FOUND.findall(raw)
            line = _FOUND.sub("", raw).rstrip()
            if len(marks) > 1:
                self.problems.append(f"{self.name}：一行里有 {len(marks)} 个标识：{line.strip()[:60]}")
            mark = marks[0] if marks else None
            if raw.startswith("## "):
                title = _NUMBER.sub("", line[3:].strip()).strip()
                if mark and mark not in vocab:
                    # 字段的标识写到了标题上，或不认识的标识：这一行按没有标识处理，问题记下来（读它的闸门失败）
                    self.problems.append(self._unknown(mark, "小节") if mark not in FIELDS else
                                         f"{self.name}：字段的标识 @{mark} 写在了标题“{title}”上，它只能写在字段行上")
                    mark = None
                sid = mark if mark else self._legacy(title)
                current, block = Section(title, sid, bool(mark)), None
                self.sections.append(current)
                continue
            if raw.startswith("### "):
                found = _BLOCK.match(line)
                block = found.group(1) if found else None
            elif current is not None and current.sid == "open-questions" and _QUESTION.match(line):
                asked += 1  # 待定问题一节里的每个复选框是一个条目：下面的候选答案、建议、答案属于它
                block = f"{QUESTION_BLOCK}{asked}"
            fid = None
            if mark:
                fid = self._field_mark(mark, line, current, block)
            elif _is_field(line):
                fid = self._legacy_field(line, current, block)
            (self.head if current is None else current).lines.append((line, fid, block))
        self._check_duplicates()
        self._check_questions()

    def _unknown(self, mark: str, what: str) -> str:
        known = "、".join(f"@{x}" for x in SECTIONS[self.name])
        return f"{self.name}：不认识的{what}标识 @{mark}（这份文档的小节标识：{known}）"

    def _field_mark(self, mark: str, line: str, current: Section | None, block: str | None) -> str | None:
        if mark not in FIELDS:
            if mark in SECTIONS[self.name]:
                self.problems.append(f"{self.name}：小节的标识 @{mark} 只能写在二级标题（## ）上：{line.strip()[:60]}")
            else:
                self.problems.append(f"{self.name}：不认识的字段标识 @{mark}：{line.strip()[:60]}")
            return None
        if not _is_field(line):
            self.problems.append(f"{self.name}：字段的标识 @{mark} 只能写在“- 名称：值”这样的字段行上：{line.strip()[:60]}")
            return None
        home = FIELDS[mark][0]
        if home in ("AC", "SC"):
            where = block or ""
            if not where.startswith(home + "-"):
                self.problems.append(f"{self.name}：字段 @{mark} 只能写在 `### {home}-n` 条目里，写在了别处：{line.strip()[:60]}")
                return None
        elif current is None or current.sid != home:
            self.problems.append(f"{self.name}：字段 @{mark} 只能写在 @{home} 那一节里，写在了“{current.title if current else '文档开头'}”：{line.strip()[:60]}")
            return None
        elif mark in QUESTION_FIELDS and not (block or "").startswith(QUESTION_BLOCK):
            self.problems.append(f"{self.name}：字段 @{mark} 只能写在某个待定问题（`- [ ] 问题`）的下面，这一行前面没有问题：{line.strip()[:60]}")
            return None
        return mark

    def _legacy(self, title: str) -> str | None:
        hits = [(len(name), sid) for sid, names in SECTIONS[self.name].items() for name in names if name in title]
        if not hits:
            return None
        hits.sort(reverse=True)
        if len(hits) > 1 and hits[0][0] == hits[1][0] and hits[0][1] != hits[1][1]:
            self.problems.append(f"{self.name}：小节“{title}”按旧的小节名认不出是哪一节（@{hits[0][1]} 还是 @{hits[1][1]}），给它加上标识")
            return None
        return hits[0][1]

    def _legacy_field(self, line: str, current: Section | None, block: str | None) -> str | None:
        key = md._FIELD.match(line).group(1).strip()
        for fid, (home, names) in FIELDS.items():
            if key not in names:
                continue
            if home in ("AC", "SC"):
                if (block or "").startswith(home + "-"):
                    return fid
            elif current is not None and current.sid == home and (
                    fid not in QUESTION_FIELDS or (block or "").startswith(QUESTION_BLOCK)):
                return fid
        return None

    def _check_duplicates(self) -> None:
        seen: dict[str, list[Section]] = {}
        for s in self.sections:
            if s.sid:
                seen.setdefault(s.sid, []).append(s)
        for sid, found in seen.items():
            if len(found) > 1:
                titles = "、".join(f"“{s.title}”" for s in found)
                self.problems.append(f"{self.name}：小节 @{sid} 出现了 {len(found)} 次（{titles}）。每一节只能有一个，合成一节")
        for s in [self.head, *self.sections]:
            places: dict[tuple, int] = {}
            for _, fid, block in s.lines:
                if fid and fid not in REPEATABLE:
                    places[(fid, block)] = places.get((fid, block), 0) + 1
            for (fid, block), n in places.items():
                if n > 1:
                    where = (f"第 {block[1:]} 个待定问题" if block.startswith(QUESTION_BLOCK) else "条目 " + block) if block else "“" + s.title + "”"
                    self.problems.append(f"{self.name}：字段 @{fid} 在{where}里出现了 {n} 次")

    def _check_questions(self) -> None:
        """AI 的建议写了、又列了候选答案时，建议必须是其中一个（界面上把那个候选标成建议）。"""
        for q in self.questions():
            if q.suggestion and q.options and q.suggestion not in q.options:
                self.problems.append(f"{self.name}：待定问题“{q.text[:40]}”的 AI 的建议（@suggestion）“{q.suggestion[:40]}”"
                                     "不是它的候选答案（@option）之一：建议要和其中一个候选一字不差")

    # ---------- 读 ----------

    def all(self, sid: str) -> list[Section]:
        return [s for s in self.sections if s.sid == sid]

    def has(self, sid: str) -> bool:
        return bool(self.all(sid))

    def section(self, sid: str) -> str | None:
        """一节的内容（注释已去掉）。没有这一节是 None；出现几次时合在一起（重复本身记在 problems 里）。"""
        found = self.all(sid)
        return "\n".join(s.content for s in found) if found else None

    def title(self, sid: str) -> str | None:
        found = self.all(sid)
        return found[0].title if found else None

    def fields(self, sid: str) -> dict[str, str | None]:
        """一节里的字段：{字段标识: 值}。同一个字段出现几次时值是 None（按没填处理，重复记在 problems 里）。"""
        out: dict[str, str | None] = {}
        for s in self.all(sid):
            for line, fid, _ in s.lines:
                if fid:
                    value = md._FIELD.match(line).group(2).strip()
                    out[fid] = None if fid in out else value
        return out

    def block_fields(self, block: str) -> dict[str, str | None]:
        """`### AC-n` 这类条目里的字段：{字段标识: 值}。重复的同上。"""
        out: dict[str, str | None] = {}
        for s in [self.head, *self.sections]:
            for line, fid, where in s.lines:
                if fid and where == block:
                    value = md._FIELD.match(line).group(2).strip()
                    out[fid] = None if fid in out else value
        return out

    def unchecked(self, sid: str) -> list[str]:
        """一节里没勾的、有文字的复选框。"""
        return [m.group(1).strip() for s in self.all(sid) for line, _, _ in s.lines if (m := _CHECK.match(line))]

    def open_questions(self) -> list[str]:
        """待定问题：@open-questions 里没勾的，加上文档里别的地方（有勾选含义的小节除外）没勾的复选框。"""
        out = self.unchecked("open-questions")
        for s in self.sections:
            if s.sid in CHECKLISTS:
                continue
            out += [m.group(1).strip() for line, _, _ in s.lines if (m := _CHECK.match(line))]
        out += [m.group(1).strip() for line, _, _ in self.head.lines if (m := _CHECK.match(line))]
        return list(dict.fromkeys(out))

    def questions(self) -> list[Question]:
        """@open-questions 那一节里的问题（勾了的、没勾的），连同每个问题下面的候选答案、AI 的建议、答案。没有文字的复选框不算。
        同一个问题下面 @suggestion、@answer 写了几次时按没写处理（重复本身记在 problems 里）。"""
        out: list[Question] = []
        current: Question | None = None
        seen: dict[str, int] = {}
        for s in self.all("open-questions"):
            for line, fid, block in s.lines:
                if not (block or "").startswith(QUESTION_BLOCK):
                    continue
                m = _QUESTION.match(line)
                if m and (current is None or current.block != block):
                    current, seen = Question(block, m.group(2).strip(), m.group(1) != " "), {}
                    out.append(current)
                    continue
                if current is None or current.block != block or fid not in QUESTION_FIELDS:
                    continue
                value = md._FIELD.match(line).group(2).strip()
                if md.is_blank_value(value):
                    continue
                if fid == "option":
                    current.options.append(value)
                else:
                    seen[fid] = seen.get(fid, 0) + 1
                    setattr(current, fid, value if seen[fid] == 1 else None)
        return [q for q in out if q.text]


def _is_field(line: str) -> bool:
    return bool(md._FIELD.match(line))


@lru_cache(maxsize=64)
def _parsed(text: str, name: str) -> Doc:
    return Doc(text, name)


def parse(text: str | None, name: str) -> Doc:
    """解析一份文档（按内容缓存：闸门一次运行里同一份文档会被读很多次）。不要改返回的对象。"""
    return _parsed(text or "", name)


def of(change, name: str) -> Doc:
    return parse(change.read(name), name)


# ---------- 模板和词表 ----------

BUILTIN_SETS = {"zh": "templates/change", "en": "templates/change/en"}


def template_dir(project: Project | None) -> Path:
    """变更文档的模板从哪里取：aipm.yaml 的 docs.templates，zh（默认，内置中文）、en（内置英文），或项目里的目录（只从主检出读）。"""
    setting = str(((project.config.get("docs") or {}).get("templates") if project else None) or "zh")
    if setting in BUILTIN_SETS:
        return resource_root() / BUILTIN_SETS[setting]
    path = (project.root / setting).resolve()
    try:
        path.relative_to(project.root.resolve())
    except ValueError:
        path = None
    if path is None or not path.is_dir():
        raise AipmError(f"aipm.yaml 的 docs.templates 是 {setting}：不是内置的 zh、en，项目里也没有这个目录")
    return path


def template(project: Project | None, name: str) -> str:
    path = template_dir(project) / name
    if not path.is_file():
        path = resource_root() / BUILTIN_SETS["zh"] / name  # 模板目录里没有的（例如发布方案）用内置的
    return path.read_text(encoding="utf-8")


def vocabulary(project: Project | None) -> dict[str, list[str]]:
    """回答里认得的词：yes（是）、no（否）、none（没有）。中文的总在；配置的模板目录里的 vocabulary.yaml 加进来。"""
    out = {k: list(v) for k, v in LEGACY_VOCABULARY.items()}
    try:
        path = template_dir(project) / "vocabulary.yaml"
    except AipmError:
        return out
    data = load_yaml(path) if path.is_file() else None
    if isinstance(data, dict):  # YAML 把不加引号的 yes、no 读成真假值：键和词都按原来的写法认回来
        data = {(_word(k)): v for k, v in data.items()}
    for key in out:
        extra = (data or {}).get(key)
        out[key] += [_word(x) for x in (extra if isinstance(extra, list) else []) if _word(x).strip()]
    return out


def answer_label(project: Project | None) -> str:
    """引擎写回待定问题的答案时用的字段名：配置的模板目录里 vocabulary.yaml 的 answer（第一个词），没有时是“答案”。
    字段本身靠标识（@answer）认，字段名只是给人看的。"""
    try:
        path = template_dir(project) / "vocabulary.yaml"
    except AipmError:
        return FIELDS["answer"][1][0]
    data = load_yaml(path) if path.is_file() else None
    words = (data or {}).get("answer") if isinstance(data, dict) else None
    words = [str(w).strip() for w in (words if isinstance(words, list) else [words] if words else []) if str(w).strip()]
    ok = [w for w in words if not re.search(r"[：:<>\n]", w)]
    return ok[0] if ok else FIELDS["answer"][1][0]


def _word(x) -> str:
    return ("yes" if x else "no") if isinstance(x, bool) else str(x)


def says(value: str | None, words: list[str]) -> bool:
    """回答是不是以这些词之一开头（不分大小写；英文的词后面不能紧跟字母，“no” 不算 “none”）。"""
    v = (value or "").strip().lower()
    for w in words:
        w = w.strip().lower()
        if w and v.startswith(w) and not (w[-1].isascii() and w[-1].isalpha() and v[len(w):len(w) + 1].isalpha()):
            return True
    return False


def is_none(value: str | None, project: Project | None) -> bool:
    """回答是“没有”（整句就是这个词）。"""
    v = (value or "").strip()
    return v in vocabulary(project)["none"] or v.lower() in [w.lower() for w in vocabulary(project)["none"]]


def display(project: Project | None, name: str, sid: str) -> str:
    """一节的显示名：从配置的模板里取（标着这个标识的标题），模板里没有时用旧的中文名。"""
    names = ["intent.md", "intent-lite.md"] if name == "intent.md" else [name]
    for n in names:
        try:
            shown = parse(template(project, n), name).title(sid)
        except (AipmError, OSError):
            shown = None
        if shown:
            return shown
    return (SECTIONS[name].get(sid) or [sid])[0]


def label(project: Project | None, name: str, sid: str) -> str:
    """引擎说明里提到一节时的写法：模板里的显示名加标识，例如 “待定问题”（@open-questions）。"""
    return f"“{display(project, name, sid)}”（@{sid}）"


def field_label(project: Project | None, fid: str) -> str:
    """字段的写法：中文名加标识，例如 回滚步骤（@rollback-steps）。"""
    return f"{FIELDS[fid][1][0]}（@{fid}）"


def field_list(fids: list[str]) -> str:
    """几个字段一起说：迁移步骤、回滚步骤（@migration-steps、@rollback-steps）。"""
    return "、".join(FIELDS[f][1][0] for f in fids) + "（" + "、".join(f"@{f}" for f in fids) + "）"


# ---------- 写（引擎自己往文档里填内容的地方） ----------

def fill_title(text: str, title: str) -> str:
    """把一级标题里的占位（<标题>、<title> 这类）换成变更的标题。"""
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line.startswith("# "):
            lines[i] = re.sub(r"<[^<>]+>", title.replace("\\", "\\\\"), line, count=1)
            break
    return "".join(lines)


def append_to_section(text: str, name: str, sid: str, content: str) -> str:
    """在一节的标题下面插入内容。找不到这一节时原样返回。"""
    front, body = text[: len(text) - len(md.split_front_matter(text)[1])], md.split_front_matter(text)[1]
    lines = body.splitlines(keepends=True)
    current = Doc("", name)
    for i, line in enumerate(lines):
        if line.startswith("## "):
            current = Doc(line, name)
            if current.sections and current.sections[0].sid == sid:
                lines.insert(i + 1, "\n" + content.rstrip("\n") + "\n")
                return front + "".join(lines)
    return text


def fill_block_field(text: str, block: str, fid: str, value: str) -> str:
    """在 `### SC-1` 这类条目里把一个空字段填上（没有标识的按中文名认）。"""
    lines = text.splitlines(keepends=True)
    inside = False
    names = FIELDS[fid][1]
    for i, line in enumerate(lines):
        if line.startswith("#"):
            inside = bool(re.match(rf"^###\s+{re.escape(block)}\b", line))
            continue
        if not inside:
            continue
        marks = _MARK.findall(line)
        bare = _COMMENT.sub("", line).rstrip("\n")
        m = md._FIELD.match(bare)
        if m and (fid in marks or (not marks and m.group(1).strip() in names)) and md.is_blank_value(m.group(2)):
            lines[i] = line.rstrip("\n") + value + "\n"
            return "".join(lines)
    return text


def fill_block_title(text: str, block: str, title: str) -> str:
    """把 `### SC-1 <名称>` 里的占位换成名称。"""
    return re.sub(rf"^(###\s+{re.escape(block)}\s+)<[^<>\n]*>", lambda m: m.group(1) + title, text, count=1, flags=re.M)


def without_section(text: str, name: str, sid: str) -> str:
    """去掉一节（审查的指纹在等审批时不看待定问题，见 review.stale）。文档的结构有问题（重复、标识写错）时一节也不去掉：
    不能让一个挂错了地方的标识把别的内容从指纹里拿掉。"""
    doc = parse(text, name)
    if doc.problems:
        return text
    out, skipping = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            head = Doc(line, name)
            skipping = bool(head.sections and head.sections[0].sid == sid)
        if not skipping:
            out.append(line)
    return "\n".join(out)
