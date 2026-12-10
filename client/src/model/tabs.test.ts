import { describe, expect, it } from "vitest";
import { activateTab, activeTab, closeTab, EMPTY_TABS, openTab, setReview, showOverview, tabKey } from "./tabs";

const a = { kind: "change", id: "CHG-0001" } as const;
const b = { kind: "change", id: "CHG-0002" } as const;
const c = { kind: "draft", id: "D-0001" } as const;

describe("标签页", () => {
  it("打开：没开过的加在最后并切过去，开过的只切过去", () => {
    let s = openTab(openTab(openTab(EMPTY_TABS, a), b), c);
    expect(s.tabs.map((t) => t.key)).toEqual(["change:CHG-0001", "change:CHG-0002", "draft:D-0001"]);
    expect(s.active).toBe("draft:D-0001");
    s = openTab(s, a);
    expect(s.tabs).toHaveLength(3);
    expect(s.active).toBe("change:CHG-0001");
  });

  it("已上线、暂缓、废弃共用一个标签，点哪一组换到哪一组", () => {
    const s = openTab(openTab(openTab(EMPTY_TABS, { kind: "archive", group: "live" }), a), { kind: "archive", group: "cancelled" });
    expect(s.tabs).toHaveLength(2);
    expect(activeTab(s)?.ref).toEqual({ kind: "archive", group: "cancelled" });
  });

  it("重新打开保留回看的阶段", () => {
    let s = setReview(openTab(EMPTY_TABS, a), tabKey(a), "plan");
    s = openTab(openTab(s, b), a);
    expect(activeTab(s)?.reviewStage).toBe("plan");
    expect(setReview(s, tabKey(a), null).tabs[0].reviewStage).toBeNull();
  });

  it("关掉当前页切到右边那一页，没有就左边", () => {
    let s = openTab(openTab(openTab(EMPTY_TABS, a), b), c);
    s = activateTab(s, tabKey(b));
    s = closeTab(s, tabKey(b));
    expect(s.active).toBe(tabKey(c));
    s = closeTab(s, tabKey(c));
    expect(s.active).toBe(tabKey(a));
    s = closeTab(s, tabKey(a));
    expect(s).toEqual({ tabs: [], active: null });
  });

  it("关掉别的页不换当前页；关不存在的、切到不存在的不变", () => {
    let s = openTab(openTab(EMPTY_TABS, a), b);
    s = closeTab(s, tabKey(a));
    expect(s.active).toBe(tabKey(b));
    expect(closeTab(s, "nope")).toBe(s);
    expect(activateTab(s, "nope")).toBe(s);
  });

  it("去总览：标签都留着，再点回来还在原来的地方", () => {
    const s = showOverview(setReview(openTab(openTab(EMPTY_TABS, a), b), tabKey(a), "plan"));
    expect(s.active).toBeNull();
    expect(activeTab(s)).toBeNull();
    expect(s.tabs).toHaveLength(2);
    expect(activeTab(openTab(s, a))?.reviewStage).toBe("plan");
  });

  it("每种标签页的 key", () => {
    expect(tabKey({ kind: "candidates" })).toBe("candidates");
    expect(tabKey({ kind: "candidate", id: "CAND-0001" })).toBe("candidate:CAND-0001");
    expect(tabKey({ kind: "item", key: "reminder:SIG-1" })).toBe("item:reminder:SIG-1");
  });
});
