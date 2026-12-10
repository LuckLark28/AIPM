// 功能方案里的验收标准（spec.md 的“### AC-n 名称”加四条列表）整理成一张表来显示。只改显示，不改文档。
// 一条标准的写法有一点对不上（少了哪项、多了别的内容、有嵌套）就不放进表里，照普通 markdown 显示，内容不丢。
import type { Token, Tokens } from "marked";

export interface Block {
  token: Token;
  /** AI 在讨论里刚改过 */
  changed: boolean;
}

export interface CriterionRow {
  /** 下面几项都是行内的 markdown */
  name: string;
  precondition: string;
  action: string;
  expected: string;
  covers: string;
  changed: boolean;
}

export type Segment = { kind: "block"; block: Block } | { kind: "criteria"; rows: CriterionRow[] };

type Field = "precondition" | "action" | "expected" | "covers";
const LABELS: Record<string, Field> = {
  对应成功标准: "covers",
  前置条件: "precondition",
  操作: "action",
  预期结果: "expected",
  "Success criterion": "covers",
  Precondition: "precondition",
  Action: "action",
  "Expected result": "expected",
};

const clean = (s: string) => s.replace(/<!--[\s\S]*?-->/g, "").trim();

function parse(heading: Block, list: Block | undefined): CriterionRow | null {
  const h = heading.token as Tokens.Heading;
  if (h.type !== "heading" || h.depth !== 3 || !/^AC-\d+\b/.test(h.text)) return null;
  const l = list?.token as Tokens.List | undefined;
  if (l?.type !== "list" || l.ordered) return null;
  const got: Partial<Record<Field, string>> = {};
  for (const item of l.items) {
    const inner = item.tokens.filter((t) => t.type !== "space");
    if (item.task || inner.length > 1 || (inner[0] && inner[0].type !== "text" && inner[0].type !== "paragraph")) return null;
    const m = /^([^：:]+?)\s*[：:]\s*([\s\S]*)$/.exec(clean(item.text));
    const field = m ? LABELS[m[1]] : undefined;
    if (!m || !field || got[field] != null) return null;
    got[field] = m[2];
  }
  const { covers, precondition, action, expected } = got;
  if (covers == null || precondition == null || action == null || expected == null) return null;
  return { name: clean(h.text), covers, precondition, action, expected, changed: heading.changed || !!list?.changed };
}

/** 连着的几条标准合成一张表，别的块原样。 */
export function segments(blocks: Block[]): Segment[] {
  const out: Segment[] = [];
  for (let i = 0; i < blocks.length; i++) {
    const row = parse(blocks[i], blocks[i + 1]);
    if (!row) {
      out.push({ kind: "block", block: blocks[i] });
      continue;
    }
    i++; // 列表也用掉了
    const last = out[out.length - 1];
    if (last?.kind === "criteria") last.rows.push(row);
    else out.push({ kind: "criteria", rows: [row] });
  }
  return out;
}
