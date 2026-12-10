import { describe, expect, it } from "vitest";
import { EngineFailure } from "../engine/api";
import { inbox } from "./fixtures";
import { openedAgo, projectFailed, projectNow, tileColor, tileLetter, TILES } from "./projects";

const failure = (kind: string) => new EngineFailure({ kind, message: "", exit_code: null, stderr: "" });

describe("打开项目的卡片", () => {
  it("待办数", () => {
    expect(projectNow(inbox)).toMatchObject({ text: `${inbox.items.length} 件事等你处理`, tone: "warn" });
    expect(projectNow({ ...inbox, items: [] })).toMatchObject({ text: "现在没有事等你", tone: "muted" });
  });

  it("确实不存在才写找不到，别的都是打不开", () => {
    expect(projectFailed(failure("missing_project")).text).toBe("找不到这个目录");
    for (const e of [failure("bad_project"), failure("timeout"), new Error("找不到")]) expect(projectFailed(e).text).toBe("打不开");
  });

  it("颜色按路径固定；首字取第一个字母、数字或汉字", () => {
    expect(tileColor("/a/shop")).toBe(tileColor("/a/shop"));
    expect(TILES).toContain(tileColor(""));
    expect(["textkit", "商城", ".dotfiles", "___", ""].map(tileLetter)).toEqual(["T", "商", "D", "_", "?"]);
  });

  it("上次打开", () => {
    const now = new Date(2026, 11, 10, 9, 0);
    const at = (...a: [number, number, number, number, number]) => openedAgo(new Date(...a).getTime() / 1000, now);
    expect(openedAgo(0, now)).toBe("");
    expect(at(2026, 11, 10, 9, 0)).toBe("刚刚");
    expect(at(2026, 11, 10, 8, 50)).toBe("10 分钟前");
    expect(at(2026, 11, 10, 2, 0)).toBe("7 小时前");
    expect(at(2026, 11, 9, 23, 50)).toBe("昨天");
    expect(at(2026, 11, 3, 9, 0)).toBe("12 月 3 日");
    expect(at(2025, 11, 3, 9, 0)).toBe("2025 年 12 月 3 日");
  });
});
