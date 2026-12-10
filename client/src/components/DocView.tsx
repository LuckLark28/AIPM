// 文档本身：从仓库里的 markdown 文件渲染，只读（人不手动编辑方案，docs/design/03-workbench.md 3.3）。
import DOMPurify from "dompurify";
import { marked, type Token, type Tokens } from "marked";
import { useMemo, useRef, type MouseEvent, type ReactNode } from "react";
import { segments, type CriterionRow } from "../model/criteria";
import { diffBlocks } from "../model/docdiff";

/** 去掉开头的 YAML front matter，单独返回。 */
export function splitFrontMatter(text: string): { meta: string | null; body: string } {
  const m = /^---\n([\s\S]*?)\n---\n?/.exec(text);
  return m ? { meta: m[1], body: text.slice(m[0].length) } : { meta: null, body: text };
}

function sanitize(html: string): string {
  return DOMPurify.sanitize(html, { FORBID_TAGS: ["style", "form", "iframe"], FORBID_ATTR: ["style"] });
}

const inline = (text: string) => marked.parseInline(text, { gfm: true, async: false }) as string;
const AI_TAG = '<span class="ai-changed-tag">AI 刚改的</span>';

function criteriaTable(rows: CriterionRow[]): string {
  const body = rows
    .map((r) => {
      const open = r.changed ? '<tr class="ai-changed" data-ai-changed="1">' : "<tr>";
      const cells = [r.precondition, r.action, r.expected, r.covers].map((x) => `<td>${inline(x)}</td>`).join("");
      return `${open}<th scope="row">${inline(r.name)}${r.changed ? ` ${AI_TAG}` : ""}</th>${cells}</tr>`;
    })
    .join("");
  return `<table class="criteria-table"><thead><tr><th>标准</th><th>前置条件</th><th>操作</th><th>预期结果</th><th>对应</th></tr></thead><tbody>${body}</tbody></table>`;
}

/** 逐块渲染：验收标准整理成表；给了 before（讨论开始时的那一份）就把 AI 在讨论里改过的块标出来。 */
function render(after: string, before?: string): { html: string; changed: number; removed: number } {
  const d = diffBlocks(before ?? after, after);
  const all = marked.lexer(after, { gfm: true }) as Tokens.Generic[] & { links?: unknown };
  const one = (t: Token) => marked.parser(Object.assign([t], { links: all.links ?? {} }) as never, { gfm: true });
  let changed = 0;
  const html = segments(d.blocks)
    .map((s) => {
      if (s.kind === "criteria") {
        changed += s.rows.filter((r) => r.changed).length;
        return criteriaTable(s.rows);
      }
      if (!s.block.changed) return one(s.block.token);
      changed++;
      return `<div class="ai-changed" data-ai-changed="1">${AI_TAG}${one(s.block.token)}</div>`;
    })
    .join("");
  return { html: sanitize(html), changed, removed: d.removed };
}

// 文档里的链接不能把窗口导航走：页内锚点照常滚动，别的都不跳
function keepInPage(e: MouseEvent<HTMLDivElement>) {
  const a = (e.target as HTMLElement).closest("a");
  if (!a) return;
  e.preventDefault();
  const href = a.getAttribute("href") ?? "";
  if (href.startsWith("#")) document.getElementById(decodeURIComponent(href.slice(1)))?.scrollIntoView({ behavior: "smooth" });
}

interface Props {
  title: string;
  file: string;
  note: string;
  text: string | null;
  missing?: string;
  /** 讨论开始时文档的样子：给了就标出 AI 改过的块（null：讨论开始时还没有这份文档） */
  baseline?: string | null;
  /** 不再标出改动 */
  onClearMarks?: () => void;
  /** 标题右边的按钮（例如“上传已有的需求文档”） */
  extra?: ReactNode;
}

export default function DocView({ title, file, note, text, missing, baseline, onClearMarks, extra }: Props) {
  const doc = useMemo(() => {
    if (text == null) return null;
    if (!file.endsWith(".md")) return { meta: null, html: null, changed: 0, removed: 0 };
    const { meta, body } = splitFrontMatter(text);
    return { meta, ...render(body, baseline === undefined ? undefined : splitFrontMatter(baseline ?? "").body) };
  }, [text, file, baseline]);
  const box = useRef<HTMLDivElement | null>(null);
  const changes = (doc?.changed ?? 0) + (doc?.removed ?? 0);

  function showChanges() {
    box.current?.querySelector("[data-ai-changed]")?.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  return (
    <article className="doc" aria-label={title}>
      <div className="doc-head">
        <h2>{title}</h2>
        <span className="meta ellipsis" title={`${file} · ${note}`}>
          <code>{file}</code> · {note}
        </span>
        <div className="doc-head-actions">
          {changes > 0 && (
            <>
              <button className="link" onClick={showChanges} disabled={!doc?.changed} title={doc?.removed ? `另有 ${doc.removed} 处删掉了` : undefined}>
                看改动 · {changes} 处
              </button>
              {onClearMarks && (
                <button className="link muted" onClick={onClearMarks}>
                  不再标出
                </button>
              )}
            </>
          )}
          {extra}
        </div>
      </div>
      {text == null && <p className="muted">{missing ?? "还没有这份文档。"}</p>}
      {doc?.html != null && <div ref={box} className="markdown" onClick={keepInPage} dangerouslySetInnerHTML={{ __html: doc.html }} />}
      {text != null && doc?.html == null && (
        <div className="markdown">
          <pre>
            <code>{text}</code>
          </pre>
        </div>
      )}
    </article>
  );
}
