// 文档本身：从仓库里的 markdown 文件渲染，只读（人不手动编辑方案，docs/design/03-workbench.md 3.3）。
import DOMPurify from "dompurify";
import { marked } from "marked";
import { useMemo, type MouseEvent } from "react";

/** 去掉开头的 YAML front matter，单独返回。 */
export function splitFrontMatter(text: string): { meta: string | null; body: string } {
  const m = /^---\n([\s\S]*?)\n---\n?/.exec(text);
  return m ? { meta: m[1], body: text.slice(m[0].length) } : { meta: null, body: text };
}

function render(markdown: string): string {
  const html = marked.parse(markdown, { gfm: true, async: false }) as string;
  return DOMPurify.sanitize(html, { FORBID_TAGS: ["style", "form", "iframe"], FORBID_ATTR: ["style"] });
}

// 文档里的链接不能把窗口导航走：页内锚点照常滚动，别的都不跳
function keepInPage(e: MouseEvent<HTMLDivElement>) {
  const a = (e.target as HTMLElement).closest("a");
  if (!a) return;
  e.preventDefault();
  const href = a.getAttribute("href") ?? "";
  if (href.startsWith("#")) document.getElementById(decodeURIComponent(href.slice(1)))?.scrollIntoView({ behavior: "smooth" });
}

export default function DocView({ title, file, note, text, missing }: { title: string; file: string; note: string; text: string | null; missing?: string }) {
  const doc = useMemo(() => {
    if (text == null) return null;
    if (!file.endsWith(".md")) return { meta: null, html: null };
    const { meta, body } = splitFrontMatter(text);
    return { meta, html: render(body) };
  }, [text, file]);

  return (
    <article className="doc" aria-label={title}>
      <div className="doc-head">
        <div style={{ display: "flex", flexDirection: "column" }}>
          <span className="title">{title}</span>
          <span className="small muted">
            {file} · {note}
          </span>
        </div>
      </div>
      {text == null && <p className="muted">{missing ?? "还没有这份文档。"}</p>}
      {doc?.html != null && <div className="markdown" onClick={keepInPage} dangerouslySetInnerHTML={{ __html: doc.html }} />}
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
