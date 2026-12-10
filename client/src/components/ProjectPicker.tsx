// 启动：项目选择（docs/design/03-workbench.md 第 2 节，画布 Projects.dc.html）。
// 选了目录就打开它：还没接入的自动接入（App.tsx 的 open），只有接入不了、要令牌时才停下来。
import { useEffect, useRef, useState } from "react";
import { fusedTitleBar } from "../platform";
import { errorText, type EngineApi, type RecentProject } from "../engine/api";
import type { Inbox } from "../engine/types";
import { openedAgo, projectFailed, projectNow, READING, tileColor, tileLetter, type ProjectNow } from "../model/projects";
import { clock } from "../model/time";

interface Props {
  engine: EngineApi;
  onOpen: (path: string) => Promise<void>;
}

export default function ProjectPicker({ engine, onOpen }: Props) {
  const [recent, setRecent] = useState<RecentProject[] | null>(null);
  const [summaries, setSummaries] = useState<Record<string, ProjectNow>>({});
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const asked = useRef(new Set<string>());
  const add = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    void engine.recentProjects().then(setRecent, (e) => {
      setRecent([]);
      setError(errorText(e));
    });
  }, [engine]);

  // 每个最近的项目跑一次只读的 aipm inbox，显示有几件事等你。移除一个之后别的不重跑
  useEffect(() => {
    for (const p of recent ?? []) {
      if (asked.current.has(p.path)) continue;
      asked.current.add(p.path);
      engine.run<Inbox>(p.path, ["inbox"]).then(
        (inbox) => setSummaries((s) => ({ ...s, [p.path]: projectNow(inbox) })),
        (e) => setSummaries((s) => ({ ...s, [p.path]: projectFailed(e) })),
      );
    }
  }, [engine, recent]);

  /** 只去掉最近列表里的记录，不动文件。 */
  async function forget(path: string) {
    setError(null);
    try {
      setRecent(await engine.forgetProject(path));
      add.current?.focus({ preventScroll: true }); // 被点的按钮没了，键盘焦点不丢
    } catch (e) {
      setError(`没能从列表移除 ${path}：${errorText(e)}`);
    }
  }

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

  const now = new Date();
  return (
    <div className="projects">
      {fusedTitleBar && <div className="drag-strip" data-tauri-drag-region />}
      <main>
        <h1>打开项目</h1>
        <p className="muted">项目就是你电脑上的一个 Git 仓库。选一个目录，别的都自动准备好。</p>
        {engine.mode === "mock" && (
          <p className="small muted">浏览器预览（mock 模式）：数据是示例项目上真实引擎的输出，存在 src/mock/fixtures 里，不会运行引擎。</p>
        )}
        {error && (
          <div className="error-box" role="alert">
            {error}
          </div>
        )}
        {busy && (
          <p className="small muted" role="status">
            正在打开 {busy}……
          </p>
        )}
        {recent && (
          <ul className="project-cards" aria-label="最近的项目">
            {recent.map((p) => {
              const s = summaries[p.path] ?? READING;
              return (
                <li key={p.path} className={`project-card${s.off ? " off" : ""}`}>
                  <div className="project-id">
                    <span className="tile" aria-hidden="true" style={s.off ? undefined : { background: tileColor(p.path) }}>
                      {tileLetter(p.name)}
                    </span>
                    <div>
                      <button className="go ellipsis" disabled={!!busy} title={`${p.name}\n${p.path}`} onClick={() => void open(p.path)}>
                        {p.name}
                      </button>
                      <div className="path ellipsis">{p.path}</div>
                    </div>
                  </div>
                  <div className="project-now">
                    <span className={`tone-${s.tone}`}>{busy === p.path ? "正在打开……" : s.text}</span>
                    <span className="at" title={p.opened_at ? `上次打开：${clock(new Date(p.opened_at * 1000).toISOString())}` : undefined}>
                      {openedAgo(p.opened_at, now)}
                    </span>
                  </div>
                  <button className="rm" disabled={!!busy} aria-label={`从列表移除“${p.name}”`} title="从列表移除，不会删除文件" onClick={() => void forget(p.path)}>
                    ×
                  </button>
                </li>
              );
            })}
            <li className="project-card add">
              <svg aria-hidden="true" width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
                <path d="M10 3v14M3 10h14" />
              </svg>
              <button ref={add} className="go" disabled={!!busy} onClick={() => void pick()}>
                打开其他项目…
              </button>
              <span className="small muted">选一个 Git 仓库的目录</span>
            </li>
          </ul>
        )}
      </main>
    </div>
  );
}
