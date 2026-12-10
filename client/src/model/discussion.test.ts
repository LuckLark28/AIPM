import { describe, expect, it } from "vitest";
import type { DiscussLine } from "../engine/types";
import { addOwn, closedText, EMPTY, fromHistory, isLive, openedText, reduceEvent, reduceLine, turnText, uploadMessage, type DiscussionState } from "./discussion";

const OPENED: DiscussLine = {
  type: "opened",
  role: "designer",
  read_only: false,
  resumed: false,
  cache_ttl: "1h",
  spent_usd: 0.5,
  limit_usd: 10,
  isolation: "isolated",
  turn_minutes: 15,
  idle_minutes: 60,
};

const run = (s: DiscussionState, ...lines: DiscussLine[]) => lines.reduce(reduceLine, s);

describe("讨论的显示", () => {
  it("一轮：人说的话先显示，收下后不再是待发；AI 的回答、用工具、花费按顺序出现", () => {
    let s = run({ ...EMPTY, status: "starting", token: "t1" }, OPENED);
    expect(s.status).toBe("open");
    expect(isLive(s)).toBe(true);
    s = addOwn(s, "c1", "把上限改成 2 万条");
    expect(s.entries.at(-1)).toMatchObject({ who: "you", pending: true });
    s = run(
      s,
      { type: "accepted", message_id: "c1" },
      { type: "output", message_id: "c1", kind: "system", text: "init" },
      { type: "output", message_id: "c1", kind: "text", text: "好的，我改一下验收标准。" },
      { type: "output", message_id: "c1", kind: "tool", text: "Edit", data: { message: { content: [{ type: "tool_use", name: "Edit", input: { file_path: "/w/changes/CHG-0002/spec.md" } }] } } },
      { type: "output", message_id: "c1", kind: "result", text: "好的，我改一下验收标准。" },
    );
    expect(s.running).toBe("c1");
    expect(s.entries.map((e) => [e.who, e.text])).toEqual([
      ["note", expect.stringContaining("功能方案的 AI（designer）")],
      ["you", "把上限改成 2 万条"],
      ["ai", "好的，我改一下验收标准。"],
      ["tool", "AI 在用 Edit：spec.md"],
    ]);
    expect(s.entries[1].pending).toBe(false);
    s = run(s, { type: "turn_done", message_id: "c1", ok: true, seconds: 12, cost_usd: 0.031, charged_usd: 0.031, cache: { first: { read: 0, write: 12000 }, ttl_observed: "1h" } });
    expect(s.running).toBeNull();
    expect(s.spentUsd).toBeCloseTo(0.031);
    expect(s.entries.at(-1)?.text).toBe("12 秒 · 0.031 美元 · 缓存：第一次请求读 0、写 12k，保留 1h");
  });

  it("一段一段到的回答拼在一起，整段到了换成整段", () => {
    let s = run({ ...EMPTY, status: "open" }, { type: "output", message_id: "c1", kind: "delta", text: "好" }, { type: "output", message_id: "c1", kind: "delta", text: "的" });
    expect(s.entries.map((e) => e.text)).toEqual(["好的"]);
    s = run(s, { type: "output", message_id: "c1", kind: "text", text: "好的。" });
    expect(s.entries.map((e) => e.text)).toEqual(["好的。"]);
  });

  it("引擎拒绝时显示它的原话；进程随后退出不再重复", () => {
    let s = run({ ...EMPTY, status: "starting", token: "t" }, { type: "refused", reason: "CHG-0002 等重新审查：先 aipm approve --withdraw" });
    expect(s.status).toBe("refused");
    expect(s.entries.at(-1)).toMatchObject({ who: "error", text: "讨论开不了：CHG-0002 等重新审查：先 aipm approve --withdraw" });
    s = reduceEvent(s, { kind: "exit", exit_code: 2, stderr: "", reason: "exited" });
    expect(s.entries).toHaveLength(1);
    expect(s.token).toBeNull();
  });

  it("没有 closed 就退出了：写明怎么结束的，带上引擎的原话", () => {
    const s = reduceEvent({ ...EMPTY, status: "open", token: "t", running: "c1" }, { kind: "exit", exit_code: 2, stderr: "Traceback...\n错误：讨论的标记被别的进程拿走了", reason: "exited" });
    expect(s.status).toBe("closed");
    expect(s.running).toBeNull();
    expect(s.entries.at(-1)?.text).toBe("讨论的进程退出了（退出码 2）：讨论的标记被别的进程拿走了");
    const t = reduceEvent({ ...EMPTY, status: "open", token: "t" }, { kind: "exit", exit_code: null, stderr: "", reason: "timeout" });
    expect(t.entries.at(-1)?.text).toContain("很久没有输出");
  });

  it("结束、出错、只读、没有隔离的说法", () => {
    expect(closedText({ type: "closed", reason: "idle", cost_usd: 0.2 })).toBe("太久没说话，讨论自动结束了，这次讨论共花 0.20 美元");
    expect(closedText({ type: "closed", reason: "over_budget" })).toContain("上限");
    expect(openedText({ ...OPENED, role: "releaser", read_only: true, isolation: "legacy", resumed: true })).toMatch(/发布的 AI.*只读.*接着上次.*没有隔离/);
    expect(turnText({ type: "turn_done", ok: false, timed_out: true, seconds: 900 })).toBe("这一轮超时，被打断了 · 900 秒");
    expect(turnText({ type: "turn_done", ok: true, cost_usd: null, cost_assumed_usd: 1, usage_problem: "读不出" })).toBe("费用读不出，按 1.00 美元记账（读不出）");
    const s = run({ ...EMPTY, status: "open" }, { type: "error", error: "没有进行中的一轮可以打断" });
    expect(s.entries.at(-1)).toMatchObject({ who: "error", text: "没有进行中的一轮可以打断" });
  });

  it("一轮进行中再说的话排队，轮到时 accepted", () => {
    let s = run({ ...EMPTY, status: "open" }, { type: "accepted", message_id: "c1" });
    s = addOwn(s, "c2", "再加一条");
    expect(s.queued).toEqual(["c2"]);
    s = run(s, { type: "turn_done", message_id: "c1", ok: true }, { type: "accepted", message_id: "c2" });
    expect(s.queued).toEqual([]);
    expect(s.running).toBe("c2");
  });

  it("从引擎的讨论记录补上之前说过的话；记录里的讨论不算开着", () => {
    const s = fromHistory([
      { ...OPENED, dir: "out" },
      { dir: "in", type: "", line: JSON.stringify({ type: "message", text: "你好", id: "c1" }) },
      { dir: "in", type: "", line: "{bad" },
      { dir: "in", type: "", line: JSON.stringify({ type: "end" }) },
      { dir: "out", type: "accepted", message_id: "c1" },
      { dir: "out", type: "output", message_id: "c1", kind: "text", text: "你好，有什么要改的？" },
      { dir: "out", type: "turn_done", message_id: "c1", ok: true, seconds: 3, cost_usd: 0.01 },
    ]);
    expect(s.status).toBe("none");
    expect(s.running).toBeNull();
    expect(s.entries.map((e) => e.who)).toEqual(["note", "you", "ai", "note"]);
    expect(s.entries[1].pending).toBeFalsy();
  });

  it("上传的需求文档：整段交给 AI，请它整理、缺的写进待定问题", () => {
    const m = uploadMessage("需求.md", "# 导出\n要能导出 CSV\n", "第 3 节先不做");
    expect(m).toContain("需求.md");
    expect(m).toContain("intent.md");
    expect(m).toContain("待定问题");
    expect(m).toContain("我补充一句：第 3 节先不做");
    expect(m).toContain("----- 原文开始 -----\n# 导出\n要能导出 CSV\n----- 原文结束 -----");
  });
});
