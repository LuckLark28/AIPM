import { describe, expect, it } from "vitest";
import type { InboxItem } from "../engine/types";
import { buildCard, lastChecks } from "./card";
import { change, historyOf, inbox } from "./fixtures";

describe("现在要你做的事", () => {
  it("功能方案等批准：按钮是退回修改和批准，带上最近一次自动检查", () => {
    const card = buildCard(change("CHG-0002"), inbox.items, historyOf["CHG-0002"].events);
    expect(card).toMatchObject({ needsYou: true, headline: "功能方案等你批准", actions: ["退回修改", "批准"] });
    expect(card.checks?.passed).toBe(true);
    // 讨论入口照引擎的 discuss：这个示例项目的启动命令没有带守卫，开不了，写明原因
    expect(card.discuss?.label).toBe("先和 AI 讨论");
    expect(card.discuss?.note).toContain("--settings");
  });

  it("还有待定问题时先说要回答几个", () => {
    const item: InboxItem = { ...inbox.items[0], detail: { ...inbox.items[0].detail, open_questions: { count: 2, ids: ["a", "b"] } } };
    expect(buildCard(change("CHG-0002"), [item]).headline).toBe("批准前还要你回答 2 个问题");
  });

  it("上报的问题：原话和谁问的", () => {
    const card = buildCard(change("CHG-0003"), inbox.items);
    expect(card.headline).toBe("AI 有问题要你决定");
    expect(card.quote).toContain("分隔符");
    expect(card.lines[0]).toMatch(/^designer 在功能方案阶段问的/);
    expect(card.actions).toEqual(["这需要改方案", "发送回答"]);
  });

  it("不需要人的时候写明，并说现在在干什么", () => {
    expect(buildCard(change("CHG-0004"), inbox.items)).toMatchObject({ needsYou: false, headline: "现在不需要你", lines: ["AI 正在写功能方案。"] });
    expect(buildCard(change("CHG-0006"), inbox.items).lines[0]).toBe("已暂缓：先把命令行改名做完再做这个。恢复之前 AI 不会接着做。");
    expect(buildCard(change("CHG-0006"), inbox.items).actions).toEqual(["恢复"]);
    expect(buildCard(change("CHG-0001"), inbox.items).lines).toEqual(["已上线，已关闭。"]);
    expect(buildCard(change("CHG-0007"), inbox.items).lines[0]).toMatch(/^已废弃。/);
  });

  it("自动检查取这个阶段最近的一次", () => {
    const events = [
      { at: "1", type: "gates", stage: "design", passed: false, results: [{ id: "D2", status: "fail" }, { id: "D1", status: "pass" }] },
      { at: "2", type: "gates", stage: "plan", passed: true, results: [] },
    ];
    expect(lastChecks(events, "design")).toEqual({ passed: false, failed: ["D2"], at: "1" });
    expect(lastChecks(events, "architect")).toBeNull();
    expect(lastChecks(null, "design")).toBeNull();
  });
});
