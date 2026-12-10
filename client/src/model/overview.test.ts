import { describe, expect, it } from "vitest";
import { changes, drafts, inbox } from "./fixtures";
import { buildGroups } from "./groups";
import { infoRows } from "./info";
import { filterRows, overviewRows } from "./overview";

const rows = overviewRows(buildGroups(inbox, changes, drafts), changes, drafts, inbox.items);

describe("总览（真实引擎输出）", () => {
  it("等你处理、AI 在做、草稿各一行，顺序和左栏一样", () => {
    expect(rows.map((r) => [r.group, r.code])).toEqual([
      ["waiting", "CHG-0002"],
      ["waiting", "CHG-0005"],
      ["waiting", "CHG-0003"],
      ["waiting", null],
      ["working", "CHG-0004"],
      ["draft", drafts[0].id],
    ]);
  });

  it("“现在”不带等了多久，等了多久单独一列；没有的字段是 null", () => {
    expect(rows[0]).toMatchObject({ now: "功能方案等你批准", stage: "功能方案", lane: changes.find((c) => c.change_id === "CHG-0002")!.lane });
    expect(rows[0].waiting).toBe(inbox.items[0].waiting_seconds);
    expect(rows[0].bars.filter((b) => b === "current")).toHaveLength(1);
    expect(rows[3]).toMatchObject({ now: "1 条，等你评审", lane: null, stage: null, bars: [], waiting: null });
    expect(rows[4]).toMatchObject({ now: "正在写功能方案", waiting: null });
  });

  it("筛选和搜索：标题、变更号，不分大小写", () => {
    expect(filterRows(rows, "waiting", "")).toHaveLength(4);
    expect(filterRows(rows, "all", "chg-0004").map((r) => r.code)).toEqual(["CHG-0004"]);
    expect(filterRows(rows, "all", "SLUGIFY").length).toBeGreaterThan(0);
    expect(filterRows(rows, "draft", "chg-0004")).toEqual([]);
  });
});

describe("右栏的信息", () => {
  it("只列引擎给出的字段", () => {
    const c = changes.find((x) => x.change_id === "CHG-0002")!;
    const labels = infoRows(c, inbox.items).map((r) => r.label);
    expect(labels).toEqual(expect.arrayContaining(["变更号", "通道", "阶段", "等你多久", "需求批准"]));
    expect(infoRows({ ...c, approvals: [], branch: undefined, tasks: {}, approval_reasons: [], running_sessions: [] }, []).map((r) => r.label)).toEqual(["变更号", "通道", "阶段", "提出", "最后更新"]);
  });
});
