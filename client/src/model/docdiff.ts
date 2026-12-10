// 讨论里 AI 改过文档的哪些地方（docs/design/03-workbench.md 3.3：“每次修改后中间栏标出改动，人看过再批准”）。
// 按 markdown 的块（段落、标题、列表、表格……）比：讨论开始时的那一份里没有一模一样的块，就算改过（新加的或改了的）。
// 删掉的块不显示，只计数。
import { marked, type Token } from "marked";

export interface DocDiff {
  /** 现在的块，changed 标出 AI 改过的 */
  blocks: { token: Token; changed: boolean }[];
  /** 改过的块数 */
  changed: number;
  /** 讨论开始时有、现在没有的块数 */
  removed: number;
}

const norm = (raw: string) => raw.replace(/\s+$/g, "").replace(/[ \t]+\n/g, "\n");

function lex(markdown: string): Token[] {
  return marked.lexer(markdown, { gfm: true }).filter((t) => t.type !== "space");
}

export function diffBlocks(before: string, after: string): DocDiff {
  const old = lex(before).map((t) => norm(t.raw));
  const pool = new Map<string, number>();
  for (const r of old) pool.set(r, (pool.get(r) ?? 0) + 1);
  const now = lex(after);
  const blocks = now.map((token) => {
    const r = norm(token.raw);
    const left = pool.get(r) ?? 0;
    if (left > 0) {
      pool.set(r, left - 1);
      return { token, changed: false };
    }
    return { token, changed: true };
  });
  const removed = [...pool.values()].reduce((a, b) => a + b, 0);
  return { blocks, changed: blocks.filter((b) => b.changed).length, removed };
}
