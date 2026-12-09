#!/usr/bin/env python3
"""一个人从接入到处理待办的端到端检查（src-tauri/core/src/identity.rs 的 one_person_from_connect_to_handling_todos）要用的素材。

    e2e_seed.py project <空目录>    写一个还没接入 AIPM 的普通 Git 仓库（示例库 textkit），提交一次
    e2e_seed.py draft <草稿的目录>  代替人和 AI 的讨论：把需求文档和成功标准写进草稿（内容是 scripts/scenario_data.py 的第一个变更）
    e2e_seed.py title              那个变更的标题（假 agent 按标题找剧本）
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "src"), str(REPO / "scripts")]

import scenario_data as data  # noqa: E402
import yaml  # noqa: E402

from aipm import md  # noqa: E402

SPEC = data.CHANGES[0]


def main() -> int:
    what = sys.argv[1]
    if what == "title":
        print(SPEC["title"])
        return 0
    root = Path(sys.argv[2])
    if what == "project":
        for rel, body in data.project_files(sys.executable).items():
            if rel.startswith("contracts/"):  # 普通的新项目没有契约文件
                continue
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        for args in (["init", "-q", "-b", "main"], ["config", "user.name", "Ada Lovelace"], ["config", "user.email", "ada@example.invalid"],
                     ["add", "-A"], ["commit", "-q", "-m", "textkit"]):
            subprocess.run(["git", *args], cwd=root, check=True)
        return 0
    intent = root / "intent.md"
    text = intent.read_text(encoding="utf-8")
    intent.write_text(text[: len(text) - len(md.split_front_matter(text)[1])] + data.intent_body(title=SPEC["title"], **SPEC["intent"]), encoding="utf-8")
    trace = root / "trace.yaml"
    old = yaml.safe_load(trace.read_text(encoding="utf-8")) if trace.is_file() else {}
    trace.write_text(yaml.safe_dump({**(old or {}), "success_criteria": data.success_criteria(SPEC["intent"]["criterion"])},
                                    allow_unicode=True, sort_keys=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
