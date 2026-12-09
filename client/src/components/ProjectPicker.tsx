// 启动：项目选择（docs/design/03-workbench.md 第 2 节，画布 Projects.dc.html）。
import { useEffect, useState } from "react";
import { errorText, type EngineApi, type RecentProject } from "../engine/api";
import type { Inbox } from "../engine/types";
import { NEXT_BATCH } from "../model/labels";

type Summary = { tone: string; text: string };

function summarize(inbox: Inbox): Summary {
  const n = inbox.items.length;
  return n ? { tone: "tone-warn", text: `${n} 件事等你处理` } : { tone: "tone-muted", text: "现在没有事等你" };
}

export default function ProjectPicker({ engine, onOpen }: { engine: EngineApi; onOpen: (path: string) => void }) {
  const [recent, setRecent] = useState<RecentProject[]>([]);
  const [summaries, setSummaries] = useState<Record<string, Summary>>({});
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    void engine.recentProjects().then(setRecent, (e) => setError(errorText(e)));
  }, [engine]);

  // 每个最近的项目跑一次只读的 aipm inbox，显示有几件事等你
  useEffect(() => {
    for (const p of recent) {
      engine.run<Inbox>(p.path, ["inbox"]).then(
        (inbox) => setSummaries((s) => ({ ...s, [p.path]: summarize(inbox) })),
        () => setSummaries((s) => ({ ...s, [p.path]: { tone: "tone-danger", text: "打不开" } })),
      );
    }
  }, [engine, recent]);

  async function open(path: string) {
    setBusy(true);
    setError(null);
    try {
      onOpen(await engine.openProject(path));
    } catch (e) {
      setError(`打不开 ${path}：${errorText(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function pick() {
    const path = await engine.pickFolder().catch((e) => {
      setError(errorText(e));
      return null;
    });
    if (path) await open(path);
  }

  return (
    <div className="picker">
      <main>
        <header>
          <h1>打开项目</h1>
          <p className="small muted">最近打开过的项目。项目就是你电脑上的一个 Git 仓库。</p>
        </header>
        {engine.mode === "mock" && (
          <p className="mock-note">浏览器预览（mock 模式）：数据是示例项目上真实引擎的输出，存在 src/mock/fixtures 里，不会运行引擎。</p>
        )}
        {recent.map((p) => (
          <button key={p.path} className="project-card" disabled={busy} onClick={() => void open(p.path)}>
            <span style={{ display: "flex", flexDirection: "column" }}>
              <span className="name">{p.name}</span>
              <span className="small muted">{p.path}</span>
            </span>
            <span className={`badge ${summaries[p.path]?.tone ?? "tone-muted"}`}>{summaries[p.path]?.text ?? "…"}</span>
          </button>
        ))}
        {recent.length === 0 && <p className="muted">还没有打开过项目。</p>}
        {error && <div className="error-box">{error}</div>}
        <div style={{ display: "flex", flexWrap: "wrap", gap: 12 }}>
          <button className="btn primary" disabled={busy} onClick={() => void pick()}>
            打开其他本地项目
          </button>
          <button className="btn" disabled title={`新建或接入项目（aipm init 等）：${NEXT_BATCH}`}>
            新建/接入项目
          </button>
        </div>
      </main>
    </div>
  );
}
