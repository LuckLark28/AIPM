// 右栏：可以收起成一条窄边。上面是讨论（打开的是能讨论的需求或者草稿时，DiscussionPane），下面是需求的流转记录（aipm history，只读）。
import type { ReactNode } from "react";
import type { HistoryEvent } from "../engine/types";
import { activity } from "../model/activity";
import { clock } from "../model/time";

interface Props {
  collapsed: boolean;
  onToggle: () => void;
  events: HistoryEvent[] | null;
  hasChange: boolean;
  error: string | null;
  /** 讨论窗格；没有可讨论的对象时 null */
  discussion?: ReactNode;
  /** 打开的是草稿、新需求建议：没有流转记录 */
  isDraft?: boolean;
}

export default function RightColumn({ collapsed, onToggle, events, hasChange, error, discussion, isDraft }: Props) {
  if (collapsed)
    return (
      <aside className="right collapsed" aria-label="讨论和动态（已收起）">
        <button className="rail-btn" onClick={onToggle} aria-label="展开右栏：讨论和动态" title="展开右栏">
          ⟨
        </button>
      </aside>
    );
  const lines = activity(events);
  return (
    <aside className="right" aria-label="讨论和动态">
      <div className="head" style={discussion ? { justifyContent: "flex-end", marginBottom: -8 } : undefined}>
        {!discussion && (
          <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <h2>最近动态</h2>
            <p className="small muted">{isDraft ? "还没有流转记录。" : "这个需求的流转记录，新的在上面。"}</p>
          </div>
        )}
        <button className="rail-btn" onClick={onToggle} aria-label="收起右栏" title="收起右栏">
          ⟩
        </button>
      </div>
      {discussion}
      {discussion && hasChange && (
        <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
          <h2>最近动态</h2>
          <p className="small muted">这个需求的流转记录，新的在上面。</p>
        </div>
      )}
      {!hasChange && !isDraft && <p className="small muted">打开一个需求，这里显示它的流转记录。</p>}
      {error && <p className="small tone-danger">{error}</p>}
      {hasChange && (
        <ul className="activity">
          {lines.map((l, i) => (
            <li key={`${l.at}-${i}`}>
              <span className={l.tone === "normal" ? undefined : l.tone}>{l.text}</span>
              <span className="meta">
                {clock(l.at)}
                {l.who ? ` · ${l.who}` : ""}
              </span>
            </li>
          ))}
          {events && lines.length === 0 && <li className="muted">还没有流转记录。</li>}
        </ul>
      )}
    </aside>
  );
}
