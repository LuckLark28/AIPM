"""Markdown 产物的解析：front matter、二级小节、带 ID 的三级条目、字段行。"""
from __future__ import annotations

import re

import yaml

from .repo import parse_yaml

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_FIELD = re.compile(r"^\s*[-*]\s+(.+?)[：:]\s*(.*)$")
_BARE_MARKER = re.compile(r"^(\d+[.、)]|[-*]|[-*]\s+\[[ xX]?\])$")
_TABLE_RULE = re.compile(r"^:?-{2,}:?$")


def strip_comments(text: str) -> str:
    return _COMMENT.sub("", text)


def split_front_matter(text: str) -> tuple[dict, str]:
    m = _FRONT.match(text)
    if not m:
        return {}, text
    data = parse_yaml(m.group(1)) or {}
    return (data if isinstance(data, dict) else {}), text[m.end():]


def set_front_matter(text: str, key: str, value: str) -> str:
    """替换 front matter 中已有的 key；保留行尾注释之外的其余内容。"""
    m = _FRONT.match(text)
    if not m:
        return text
    line = re.compile(rf"^{re.escape(key)}:.*$", re.M)
    # 流式写法保证列表和字符串都落在同一行
    dumped = yaml.safe_dump(value, allow_unicode=True, default_flow_style=True, width=10**6)
    new_line = f"{key}: {dumped.strip().splitlines()[0]}"
    head = m.group(1)
    head = line.sub(lambda _: new_line, head, count=1) if line.search(head) else head + "\n" + new_line
    return f"---\n{head}\n---\n{text[m.end():]}"


def sections(body: str) -> list[tuple[str, str]]:
    """按二级标题切分，返回 [(标题, 内容)]。内容里的注释已去掉。"""
    body = strip_comments(body)
    out: list[tuple[str, str]] = []
    title, buf = None, []
    for line in body.splitlines():
        if line.startswith("## "):
            if title is not None:
                out.append((title, "\n".join(buf)))
            title, buf = line[3:].strip(), []
        elif title is not None:
            buf.append(line)
    if title is not None:
        out.append((title, "\n".join(buf)))
    return out


def find_section(secs: list[tuple[str, str]], keyword: str) -> str | None:
    for title, content in secs:
        if keyword in title:
            return content
    return None


def id_blocks(body: str, prefix: str) -> dict[str, tuple[str, str]]:
    """提取 `### SC-1 名称` 这类条目，返回 {id: (名称, 内容)}。"""
    body = strip_comments(body)
    head = re.compile(rf"^###\s+({re.escape(prefix)}-\d+)\b[ \t]*(.*)$")
    out: dict[str, tuple[str, str]] = {}
    cur, name, buf = None, "", []
    for line in body.splitlines():
        m = head.match(line)
        if m or line.startswith("## ") or line.startswith("### "):
            if cur is not None:
                out[cur] = (name, "\n".join(buf))
            cur, name, buf = (m.group(1), m.group(2).strip(), []) if m else (None, "", [])
        elif cur is not None:
            buf.append(line)
    if cur is not None:
        out[cur] = (name, "\n".join(buf))
    return out


def fields(content: str) -> dict[str, str]:
    """提取 `- 键：值` 形式的字段。"""
    out: dict[str, str] = {}
    for line in content.splitlines():
        m = _FIELD.match(line)
        if m:
            out[m.group(1).strip()] = m.group(2).strip()
    return out


def is_blank_value(value: str | None) -> bool:
    """空值，或模板占位符 `<...>`。"""
    if value is None:
        return True
    v = value.strip()
    return v == "" or (v.startswith("<") and v.endswith(">"))


def table_rows(content: str) -> list[list[str]]:
    """返回表格的数据行（去掉表头和分隔行）。"""
    rows: list[list[str]] = []
    in_table = False
    for line in strip_comments(content).splitlines():
        s = line.strip()
        if not s.startswith("|"):
            in_table = False
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not in_table:
            in_table = True  # 表头
            continue
        if all(_TABLE_RULE.match(c) for c in cells if c) and any(cells):
            continue
        rows.append(cells)
    return rows


def has_content(content: str | None) -> bool:
    """小节里是否有实质内容。空的列表符号、空表格、只有序号的行都不算。"""
    if content is None:
        return False
    text = strip_comments(content)
    for cells in table_rows(text):
        if any(c and not c.isdigit() for c in cells):
            return True
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("|") or s.startswith("#"):
            continue
        if _BARE_MARKER.match(s):
            continue
        m = _FIELD.match(s)
        if m and is_blank_value(m.group(2)):
            continue
        return True
    return False


def open_questions(content: str | None) -> list[str]:
    """未勾选且有文字的待定问题。"""
    if content is None:
        return []
    out = []
    for line in strip_comments(content).splitlines():
        m = re.match(r"^\s*[-*]\s+\[ \]\s*(.*)$", line)
        if m and m.group(1).strip():
            out.append(m.group(1).strip())
    return out
