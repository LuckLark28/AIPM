// 启动：项目选择（docs/design/03-workbench.md 第 2 节，画布 Projects.dc.html）。
// 选了目录就打开它：还没接入的自动接入（App.tsx 的 open），只有接入不了、要令牌时才停下来。
import { useEffect, useState } from "react";
import { errorText, type EngineApi, type RecentProject } from "../engine/api";
import type { Inbox } from "../engine/types";

type Summary = { tone: string; text: string };

function summarize(inbox: Inbox): Summary {
  const n = inbox.items.length;
  return n ? { tone: "tone-warn", text: `${n} 件事等你处理` } : { tone: "tone-muted", text: "现在没有事等你" };
}

interface Props {
  engine: EngineApi;
  onOpen: (path: string) => Promise<void>;
}

export default function ProjectPicker({ engine, onOpen }: Props) {
  const [recent, setRecent] = useState<RecentProject[]>([]);
  const [summaries, setSummaries] = useState<Record<string, Summary>>({});
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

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
    setBusy(path);
    setError(null);
    try {
      await onOpen(path);
    } catch (e) {
      setError(`打不开 ${path}：${errorText(e)}`);
    } finally {
      setBusy(null);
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
          <h1>项目</h1>
          <p className="small muted">项目就是你电脑上的一个 Git 仓库。选一个目录打开，别的都自动准备好。</p>
        </header>
        {engine.mode === "mock" && (
          <p className="mock-note">浏览器预览（mock 模式）：数据是示例项目上真实引擎的输出，存在 src/mock/fixtures 里，不会运行引擎。</p>
        )}
        {recent.map((p) => (
          <button key={p.path} className="project-card" disabled={!!busy} onClick={() => void open(p.path)}>
            <span style={{ display: "flex", flexDirection: "column" }}>
              <span className="name">{p.name}</span>
              <span className="small muted">{p.path}</span>
            </span>
            <span className={`badge ${summaries[p.path]?.tone ?? "tone-muted"}`}>{summaries[p.path]?.text ?? "…"}</span>
          </button>
        ))}
        {recent.length === 0 && <p className="muted">还没有打开过项目。</p>}
        {error && <div className="error-box">{error}</div>}
        {busy && (
          <p className="small muted" role="status">
            正在打开 {busy}……
          </p>
        )}
        <div className="row-buttons">
          <button className="btn primary" disabled={!!busy} onClick={() => void pick()}>
            打开项目
          </button>
        </div>
      </main>
    </div>
  );
}
