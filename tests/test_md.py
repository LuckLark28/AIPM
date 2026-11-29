"""Markdown 解析的边界情况，以及仓库自带模板与 schema 的一致性。"""
from __future__ import annotations

import pytest
import yaml

from aipm import md
from aipm.repo import resource_root, schema_errors


@pytest.mark.parametrize("content, expected", [
    ("", False),
    ("<!-- 只有说明 -->", False),
    ("1.\n2.\n3.", False),
    ("-", False),
    ("- [ ]", False),
    ("| # | 假设 | 影响 |\n|---|---|---|\n| 1 |  |  |", False),
    ("- 表述：\n- 指标：<指标名>", False),
    ("一句话", True),
    ("1. 用户注册", True),
    ("| # | 假设 | 影响 |\n|---|---|---|\n| 1 | 只在首次出现 |  |", True),
    ("- 表述：留存提升", True),
])
def test_has_content(content, expected):
    assert md.has_content(content) is expected


def test_id_blocks_do_not_confuse_t_and_ts():
    body = "## 4. 任务\n\n### T-01 实现\n\n- a：b\n\n## 5. 测试\n\n### TS-01 单测\n\n- c：d\n\n### 其他标题\n\n正文\n"
    assert list(md.id_blocks(body, "T")) == ["T-01"]
    blocks = md.id_blocks(body, "TS")
    assert list(blocks) == ["TS-01"]
    assert blocks["TS-01"][0] == "单测" and "正文" not in blocks["TS-01"][1]


def test_commented_out_ids_are_ignored():
    assert md.id_blocks("<!--\n### SC-1 示例\n-->\n", "SC") == {}


def test_set_front_matter_replaces_and_keeps_body():
    text = "---\nchange_id: CHG-0000\norigin_refs: []          # 注释\n---\n\n# 正文\n"
    text = md.set_front_matter(text, "change_id", "CHG-0042")
    text = md.set_front_matter(text, "origin_refs", ["SIG-1", "SIG-2"])
    front, body = md.split_front_matter(text)
    assert front == {"change_id": "CHG-0042", "origin_refs": ["SIG-1", "SIG-2"]}
    assert body == "\n# 正文\n"


def test_open_questions_ignores_answered_and_blank():
    section = "- [ ]\n- [x] 已回答的问题\n- [ ] 还没回答的问题\n"
    assert md.open_questions(section) == ["还没回答的问题"]


@pytest.mark.parametrize("schema, template", [
    ("status", "change/status.yaml"),
    ("trace", "change/trace.yaml"),
    ("change-request", "change/change-requests/CR-000.yaml"),
])
def test_shipped_templates_match_their_schemas(schema, template):
    data = yaml.safe_load((resource_root() / "templates" / template).read_text(encoding="utf-8"))
    assert schema_errors(data, schema) == []
