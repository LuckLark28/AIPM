import { describe, expect, it } from "vitest";
import { diffBlocks } from "./docdiff";

const BEFORE = "# 标题\n\n## 1. 问题\n\n现在只能在终端里看。\n\n## 2. 依据\n\n<!-- 写依据 -->\n\n- 一\n- 二\n";

describe("diffBlocks", () => {
  it("没变时什么都不标", () => {
    const d = diffBlocks(BEFORE, BEFORE + "\n\n");
    expect(d.changed).toBe(0);
    expect(d.removed).toBe(0);
  });

  it("标出改过的块和新加的块，删掉的只计数", () => {
    const after = "# 标题\n\n## 1. 问题\n\n现在只能在终端里看，要手工抄。\n\n## 2. 依据\n\n不改变用户可见行为。\n\n- 一\n- 二\n";
    const d = diffBlocks(BEFORE, after);
    expect(d.blocks.filter((b) => b.changed).map((b) => b.token.raw.trim())).toEqual(["现在只能在终端里看，要手工抄。", "不改变用户可见行为。"]);
    expect(d.changed).toBe(2);
    expect(d.removed).toBe(2); // 旧的那一段和那条注释
  });

  it("重复的块按次数算", () => {
    const d = diffBlocks("a\n\nb\n", "a\n\na\n\nb\n");
    expect(d.changed).toBe(1);
  });
});
