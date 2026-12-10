import { describe, expect, it } from "vitest";
import { activity, activityLine } from "./activity";
import { historyOf } from "./fixtures";

describe("最近动态", () => {
  it("新的在上面，字段更新不单独列", () => {
    const events = historyOf["CHG-0002"].events;
    const lines = activity(events);
    expect(lines.length).toBeGreaterThan(3);
    expect(lines[0].at >= lines[lines.length - 1].at).toBe(true);
    expect(events.some((e) => e.type === "update")).toBe(true);
    expect(lines.length).toBeLessThan(events.length);
  });

  it("每种记录都翻成一句话", () => {
    for (const e of historyOf["CHG-0001"].events) {
      const l = activityLine(e);
      if (l) expect(l.text.length).toBeGreaterThan(0);
    }
    expect(activityLine({ at: "x", type: "human", action: "approve", stage: "plan", actor: { kind: "human", name: "王" } })).toMatchObject({ who: "王", text: "批准（需求）" });
    expect(activityLine({ at: "x", type: "transition", from: { stage: "plan", state: "awaiting_approval" }, to: { stage: "design", state: "in_progress" } })?.text).toBe("需求·等你批准 → 功能方案·AI 在做");
  });

  it("讨论的开始、每一轮、结束", () => {
    const lines = historyOf["CHG-0002"].events.filter((e) => e.type === "discussion").map((e) => activityLine(e)?.text);
    expect(lines).toEqual(["开始和 designer 讨论", "讨论一轮，0.01 美元", "讨论结束，共 0.01 美元"]);
  });

  it("最多列 limit 条", () => {
    expect(activity(historyOf["CHG-0001"].events, 5)).toHaveLength(5);
  });
});
