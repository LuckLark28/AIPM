// 一个需求的流转历史（画布 History；docs/design/03-workbench.md 第 6 节）：aipm history 的全部记录，连同来源信号、候选、事故和修复变更。只读。
import { useState } from "react";
import { errorText, type EngineApi } from "../engine/api";
import type { History } from "../engine/types";
import { useAsync } from "../hooks/useAsync";
import { HISTORY_FILTERS, historyRows, type HistoryFilter } from "../model/activity";
import { clock } from "../model/time";
import PageHead from "./PageHead";

interface Props {
  engine: EngineApi;
  project: string;
  id: string;
  title: string;
  version: number;
  onBack: () => void;
}

export default function HistoryView({ engine, project, id, title, version, onBack }: Props) {
  const [filter, setFilter] = useState<HistoryFilter>("all");
  const history = useAsync(() => engine.run<History>(project, ["history", "--change", id]), [engine, project, id, version], id);
  const events = history.value?.events ?? null;
  const rows = historyRows(events, filter);
  return (
    <>
      <PageHead title="流转历史" meta={`${title} · ${id}`} metaTitle={title}>
        <button className="btn" onClick={onBack}>
          回到需求
        </button>
      </PageHead>
      <div className="sub-head">
        <div className="seg" role="group" aria-label="筛选">
          {HISTORY_FILTERS.map(([f, label]) => (
            <button key={f} aria-pressed={filter === f} onClick={() => setFilter(f)}>
              {label}
            </button>
          ))}
        </div>
      </div>
      <div className="page-body">
        {history.error != null && <p className="small check-bad">读不了流转记录：{errorText(history.error)}</p>}
        {!events && history.error == null && <p className="muted">正在读取……</p>}
        {rows.length > 0 && (
          <table className="table hover">
            <colgroup>
              <col style={{ width: 148 }} />
              <col style={{ width: "15%" }} />
              <col />
              <col style={{ width: "16%" }} />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">时间</th>
                <th scope="col">谁</th>
                <th scope="col">做了什么</th>
                <th scope="col">记录</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r, i) => (
                <tr key={`${r.at}-${i}`}>
                  <td className="muted nowrap">{clock(r.at)}</td>
                  <th scope="row">{r.who || "—"}</th>
                  <td className={r.tone === "good" ? "tone-ok" : r.tone === "bad" ? "tone-danger" : undefined}>{r.text}</td>
                  <td className="muted">{r.record}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {events && !rows.length && <p className="placeholder">没有这类记录。</p>}
      </div>
    </>
  );
}
