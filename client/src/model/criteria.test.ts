import { marked } from "marked";
import { describe, expect, it } from "vitest";
import files from "../mock/fixtures/files.json";
import { segments, type Block } from "./criteria";
import { diffBlocks } from "./docdiff";

const blocks = (md: string): Block[] => diffBlocks(md, md).blocks;
const ac = (n: number, extra = "") => `### AC-${n} 标准 ${n}\n\n- 对应成功标准：SC-1\n- 前置条件：有\n- 操作：点 \`a:b\`\n- 预期结果：好：都好\n${extra}\n`;
const kinds = (md: string) => segments(blocks(md)).map((s) => (s.kind === "criteria" ? s.rows.length : s.block.token.type));

describe("验收标准整理成表", () => {
  it("真实引擎项目里的 spec.md：两条标准一张表，别的块一个不少", () => {
    const md = (files as Record<string, string>)["changes/CHG-0001/spec.md"].replace(/^---\n[\s\S]*?\n---\n/, "");
    const all = segments(blocks(md));
    const table = all.filter((s) => s.kind === "criteria");
    expect(table).toHaveLength(1);
    expect(table[0].rows.map((r) => r.name)).toEqual(["AC-1 基本规则", "AC-2 空结果和一致性"]);
    expect(table[0].rows[0]).toMatchObject({ covers: "SC-1", precondition: "已安装 textkit", action: '调用 `slugify("Hello, World!")`' });
    const n = marked.lexer(md).filter((t) => t.type !== "space").length;
    expect(all.filter((s) => s.kind === "block")).toHaveLength(n - 4);
  });

  it("模板里带注释的标签、英文模板都认得；值里的冒号留着", () => {
    expect(segments(blocks("### AC-1 x\n\n- Success criterion: SC-1\n- Precondition <!-- @precondition -->: p\n- Action: a\n- Expected result: e\n"))).toMatchObject([
      { kind: "criteria", rows: [{ precondition: "p", expected: "e" }] },
    ]);
    const s = segments(blocks(ac(1)))[0];
    expect(s.kind === "criteria" && s.rows[0]).toMatchObject({ action: "点 `a:b`", expected: "好：都好" });
  });

  it("写法对不上的那一条照普通 markdown 显示，前后的照样成表", () => {
    expect(kinds(ac(1) + ac(2, "- 备注：多一项") + ac(3))).toEqual([1, "heading", "list", 1]);
    expect(kinds("### AC-1 x\n\n- 操作：a\n")).toEqual(["heading", "list"]);
    expect(kinds("### AC-1 x\n\n一段话\n")).toEqual(["heading", "paragraph"]);
    expect(kinds("### AC-1 x\n\n- 对应成功标准：SC-1\n- 前置条件：\n  - 一\n  - 二\n- 操作：a\n- 预期结果：e\n")).toEqual(["heading", "list"]);
    expect(kinds(ac(1) + "补充一段。\n\n" + ac(2))).toEqual([1, "paragraph", 1]);
  });

  it("AI 刚改的标在那一行上", () => {
    const d = diffBlocks(ac(1), ac(1) + ac(2));
    const s = segments(d.blocks)[0];
    expect(s.kind === "criteria" && s.rows.map((r) => r.changed)).toEqual([false, true]);
  });
});
