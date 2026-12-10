// 右栏（300px，可以收起）：讨论、动态、信息三段。动态是需求的流转记录（aipm history，只读）；信息只列引擎给出的字段。
import type { ReactNode } from "react";
import type { ChangeStatus, HistoryEvent, InboxItem } from "../engine/types";
import { activity } from "../model/activity";
import { infoRows } from "../model/info";
import { clock } from "../model/time";
import { Lane } from "./PageHead";
import { Commands } from "./Task";

export type Pane = "chat" | "log" | "info";

interface Props {
  open: boolean;
  pane: Pane;
  onPane: (p: Pane) => void;
  /** 打开的需求；草稿、新需求建议没有流转记录和信息，只有讨论 */
  change: ChangeStatus | null;
  items: InboxItem[];
  events: HistoryEvent[] | null;
  error: string | null;
  /** 打开流转历史的标签页 */
  onHistory: () => void;
  /** 讨论窗格；没有可讨论的对象时 null */
  discussion: ReactNode;
}

export default function RightColumn({ open, pane, onPane, change, items, events, error, onHistory, discussion }: Props) {
  const lines = activity(events);
  const seg = (p: Pane, label: string) => (
    <button aria-pressed={pane === p} onClick={() => onPane(p)}>
      {label}
    </button>
  );
  return (
    <aside className="right" aria-label="右栏" hidden={!open}>
      {change && (
        <div className="right-head">
          <div className="seg" role="group" aria-label="右栏看什么">
            {seg("chat", "讨论")}
            {seg("log", "动态")}
            {seg("info", "信息")}
          </div>
        </div>
      )}
      {/* 切到别的段时讨论不卸掉，写了一半的话留着 */}
      <div className="right-pane" hidden={change != null && pane !== "chat"}>
        {discussion ?? <p className="note">现在这一步没有讨论。轮到你决定的时候，可以先在这里和 AI 讨论。</p>}
      </div>
      {change && pane === "log" && (
        <div className="right-pane">
          {error && <p className="note tone-danger">{error}</p>}
          <table className="table activity">
            <caption className="sr-only">这个需求的流转记录，新的在上面</caption>
            <colgroup>
              <col style={{ width: 100 }} />
              <col />
            </colgroup>
            <tbody>
              {lines.map((l, i) => (
                <tr key={`${l.at}-${i}`}>
                  <td className="tiny">{clock(l.at).replace(/ 月 /, "/").replace(/ 日 /, " ")}</td>
                  <td>
                    <span className={l.tone === "normal" ? undefined : l.tone}>{l.text}</span>
                    {l.who && <span className="who"> · {l.who}</span>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {events && !lines.length && <p className="note">还没有流转记录。</p>}
          {lines.length > 0 && (
            <p className="note">
              <button className="link" onClick={onHistory}>
                看全部流转历史
              </button>
            </p>
          )}
        </div>
      )}
      {change && pane === "info" && (
        <div className="right-pane">
          <table className="table">
            <colgroup>
              <col style={{ width: 92 }} />
              <col />
            </colgroup>
            <tbody>
              {infoRows(change, items).map((r) => (
                <tr key={r.label}>
                  <td>{r.label}</td>
                  <td>
                    {r.lane && <Lane lane={r.lane} />} {r.text}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="note">
            <Commands list={items.filter((i) => i.change_id === change.change_id).flatMap((i) => i.commands ?? [])} />
          </div>
        </div>
      )}
    </aside>
  );
}
