import { describe, expect, it } from "vitest";
import { activity, activityLine, historyRows } from "./activity";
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

describe("流转历史", () => {
  // 字段照引擎 history.object_events、_diff 的写法
  const cr = [
    { at: "1", type: "cr", subject: "CHG-0001/CR-001", created: true, fields: { claim: "到账时限做不到", status: "open" }, actor: { kind: "role", name: "dev" } },
    { at: "2", type: "cr", subject: "CHG-0001/CR-001", fields: { status: { from: "open", to: "accepted" } } },
    { at: "3", type: "cr", subject: "CHG-0001/CR-001", fields: { cost: { from: 1, to: 2 } } },
    { at: "4", type: "transition", from: { lane: "feature", stage: "plan", state: "in_progress" }, to: { lane: "critical", stage: "plan", state: "in_progress" }, why: "通道 feature → critical：涉及支付" },
  ];

  it("列出全部，不受动态的条数限制，新的在上面", () => {
    const many = Array.from({ length: 80 }, (_, i) => ({ at: String(i), type: "suspend" }));
    expect(historyRows(many, "all")).toHaveLength(80);
    expect(historyRows(many, "all")[0].at).toBe("79");
  });

  it("修改请求、通道变更、会话各自筛出来", () => {
    expect(historyRows(cr, "cr").map((r) => r.text)).toEqual(["修改请求 CR-001：同意了", "提出修改请求 CR-001：到账时限做不到"]);
    expect(historyRows(cr, "lane").map((r) => r.at)).toEqual(["4"]);
    const real = historyOf["CHG-0002"].events;
    expect(historyRows(real, "ai").length).toBeGreaterThan(0);
    expect(historyRows(real, "human").some((r) => r.record.startsWith("审计 "))).toBe(true);
  });
});
