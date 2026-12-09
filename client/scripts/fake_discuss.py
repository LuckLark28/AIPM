#!/usr/bin/env python3
"""冒充讨论用的 Claude Code：只给工作台的示例项目用（make_fixtures.py 把它写进 agents.discussion.command），不启动真实的模型。

按 Claude Code 的 `-p --output-format stream-json --verbose` 的样子一行一行打印（初始化、回答、用工具、结果），中间停一下，
桌面应用里看得到回答一段一段到达。所有回答都写明“假 agent，演示用”。

- 草稿（AIPM_DRAFT）：第一轮把需求文档写好（简版 intent.md 和 trace.yaml 的成功标准），之后的每一轮只回话。
- 变更（AIPM_CHANGE）：只回话、读一下文档，不改文件。
费用是 0.01 美元一轮（报告整个会话的累计，和 Claude Code 新版本一样），缓存的读写照真实的字段写。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PAUSE = float(os.environ.get("FAKE_DISCUSS_PAUSE", "0.6"))

LITE_INTENT = """
# Intent（简版）：{title}

<!-- 仅用于 minor 通道。在 plan 出口由人审批；之后的技术方案由独立审查和闸门把关，不再要人审批。 -->

## 1. 问题 <!-- @problem -->

词频统计的结果只能在终端里看。要把它交给表格软件做图时，只能手工抄一遍。

## 2. 依据 <!-- @basis -->

不改变用户可见行为：属于新增一个导出函数，已有的函数和命令行输出都不变。

## 3. 成功标准 <!-- @success-criteria -->

### SC-1 词频能导出成 CSV

- 表述 <!-- @statement -->：同一段文字的词频能导出成 CSV，表格软件直接打开，内容和终端里看到的一致
- 是否可度量：否
- 原因：以被引用的验收标准对应的测试通过为准

## 4. 确认不触及 <!-- @lite-confirm -->

- [x] 不修改 `contracts/`
- [x] 不新增验收标准
- [x] 不涉及认证、支付、数据迁移、合规相关路径

## 5. AI 做的假设 <!-- @assumptions -->

| # | 假设 | 如果不成立会影响什么 |
|---|---|---|
| 1 | CSV 用 UTF-8 编码、逗号分隔 | 要另外支持表格软件的本地编码 |

## 6. 待定问题 <!-- @open-questions -->

<!-- 没有待定问题。 -->
"""

TRACE = """# 成功标准：写法和变更的 trace.yaml 里的 success_criteria 一样，只写这一部分。
success_criteria:
  - id: SC-1
    statement: 同一段文字的词频能导出成 CSV，表格软件直接打开，内容和终端里看到的一致
    measurable: false
    reason: 以被引用的验收标准对应的测试通过为准
"""


def say(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)
    time.sleep(PAUSE)


def human_words(prompt: str) -> str:
    marker = "## 人说\n\n"
    return (prompt.rsplit(marker, 1)[1] if marker in prompt else prompt).strip()


def main() -> int:
    session = (os.environ.get("AIPM_SESSION_ARGS") or "x x").split(" ", 1)[1]
    root = Path(os.environ["AIPM_STATE_ROOT"])
    counter = root / ".aipm" / "fake-discuss" / f"turns-{session}"
    counter.parent.mkdir(parents=True, exist_ok=True)
    n = int(counter.read_text() or 0) + 1 if counter.is_file() else 1
    counter.write_text(str(n))
    prompt = os.environ.get("AIPM_PROMPT") or ""
    words = human_words(prompt)
    short = words if len(words) <= 40 else words[:40] + "……"
    read, write = (0, 1200) if n == 1 else (1200, 80)
    usage = {"input_tokens": 3, "cache_read_input_tokens": read, "cache_creation_input_tokens": write,
             "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": write}}

    def assistant(i: int, content: list) -> None:
        say({"type": "assistant", "message": {"id": f"msg_{session[:8]}_{n}_{i}", "content": content, "usage": usage}})

    say({"type": "system", "subtype": "init", "session_id": session})
    assistant(1, [{"type": "text", "text": f"（假 agent，演示用）收到第 {n} 条：“{short}”。"}])
    draft = os.environ.get("AIPM_DRAFT")
    cwd = Path.cwd()
    if draft and n == 1:
        assistant(2, [{"type": "tool_use", "name": "Edit", "input": {"file_path": str(cwd / "intent.md")}}])
        text = (cwd / "intent.md").read_text(encoding="utf-8")
        head = text[: text.index("\n---\n", 4) + 5] if text.startswith("---\n") else ""
        title = next((line.split(":", 1)[1].strip() for line in head.splitlines() if line.startswith("title:")), "这个需求")
        (cwd / "intent.md").write_text(head + LITE_INTENT.format(title=title), encoding="utf-8")
        (cwd / "trace.yaml").write_text(TRACE, encoding="utf-8")
        assistant(3, [{"type": "text", "text": "已把问题、依据、成功标准 SC-1 和假设写进左边的需求文档。改动小、不新增验收标准，"
                                                 "我建议 minor 通道。你看一下，没问题就可以交给引擎。"}])
    elif draft:
        assistant(2, [{"type": "text", "text": "需求文档这一轮没有改。要改哪里直接告诉我。"}])
    else:
        assistant(2, [{"type": "tool_use", "name": "Read", "input": {"file_path": "changes"}}])
        assistant(3, [{"type": "text", "text": "我看了这一阶段的文档，这一轮没有改文件。真实的会话会按你说的直接改文档。"}])
    # 示例项目按 aipm-usage/1 读用量（和 scripts/run_scenario.py 的假 agent 一样），另外照 Claude Code 的样子给一行结果
    print(json.dumps({"format": "aipm-usage/1", "cost_usd": round(0.01 * n, 4), "turns": 1, "model": "fake-discuss"}), flush=True)
    say({"type": "result", "subtype": "success", "result": "假 agent 演示完", "total_cost_usd": round(0.01 * n, 4), "num_turns": 1,
         "is_error": False, "session_id": session,
         "usage": {"input_tokens": 3, "cache_read_input_tokens": read, "cache_creation_input_tokens": write, "output_tokens": 40},
         "modelUsage": {"fake-discuss": {}}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
