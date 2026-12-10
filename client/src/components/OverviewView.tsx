// 总览（画布 Overview；docs/design/03-workbench.md 第 2 节）：全部需求一张表，可以筛选、搜索；下面是系统健康。固定在左栏最上面，不占标签。
import { useMemo, useState } from "react";
import type { EngineApi } from "../engine/api";
import type { HealthReport, Metrics, Stats } from "../engine/types";
import { useAsync } from "../hooks/useAsync";
import { costs, usd, usdNote } from "../model/health";
import type { StageStatus } from "../model/stages";
import { filterRows, type OverviewFilter, type OverviewRow } from "../model/overview";
import type { TabRef } from "../model/tabs";
import { clock, duration } from "../model/time";
import HealthSection from "./HealthSection";
import PageHead, { Lane } from "./PageHead";

const FILTERS: [OverviewFilter, string][] = [
  ["all", "全部"],
  ["waiting", "等你处理"],
  ["working", "AI 在做"],
  ["draft", "草稿"],
];

export function StageCells({ bars }: { bars: StageStatus[] }) {
  return (
    <span className="cells" aria-hidden="true">
      {bars.map((b, i) => (
        <span key={i} className={b} />
      ))}
    </span>
  );
}

interface Props {
  engine: EngineApi;
  project: string;
  version: number;
  rows: OverviewRow[];
  onOpen: (ref: TabRef, item?: string) => void;
}

export default function OverviewView({ engine, project, version, rows, onOpen }: Props) {
  // 只在看总览时运行；三条各读各的，一条读不了不影响别的
  const metrics = useAsync(() => engine.run<Metrics>(project, ["metrics"]), [engine, project, version]);
  const stats = useAsync(() => engine.run<Stats>(project, ["stats"]), [engine, project, version]);
  const report = useAsync(() => engine.run<HealthReport>(project, ["health", "report"]), [engine, project, version]);
  const cost = useMemo(() => costs(stats.value), [stats.value]);
  const [filter, setFilter] = useState<OverviewFilter>("all");
  const [query, setQuery] = useState("");
  const shown = filterRows(rows, filter, query);
  return (
    <>
      <PageHead
        title="总览"
        ruled
        lead={
          <div className="seg" role="group" aria-label="筛选">
            {FILTERS.map(([id, label]) => (
              <button key={id} aria-pressed={filter === id} onClick={() => setFilter(id)}>
                {label} {filterRows(rows, id, "").length}
              </button>
            ))}
          </div>
        }
      >
        <input className="search" type="search" aria-label="搜索需求" placeholder="搜索标题或变更号" value={query} onChange={(e) => setQuery(e.target.value)} />
      </PageHead>
      <div className="page-body overview">
        <table className="table hover">
          <colgroup>
            <col />
            <col className="wide-only" style={{ width: 92 }} />
            <col style={{ width: 78 }} />
            <col className="col-stage" />
            <col className="col-now" />
            <col style={{ width: 74 }} />
            <col style={{ width: 74 }} />
            <col className="wide-only" style={{ width: 148 }} />
          </colgroup>
          <thead>
            <tr>
              <th scope="col">需求</th>
              <th scope="col" className="wide-only">
                变更号
              </th>
              <th scope="col">通道</th>
              <th scope="col">阶段</th>
              <th scope="col">现在</th>
              <th scope="col" className="num">
                已花
              </th>
              <th scope="col" className="num">
                等了
              </th>
              <th scope="col" className="num wide-only">
                最后更新
              </th>
            </tr>
          </thead>
          <tbody>
            {shown.map((r) => (
              <tr key={r.id} onClick={() => onOpen(r.ref, r.item)}>
                <th scope="row">
                  <span className="cell-title">
                    <span aria-hidden="true" className={`dot ${r.tone}`} />
                    <button className="title-link ellipsis" title={r.code ? `${r.title}（${r.code}）` : r.title}>
                      {r.title}
                    </button>
                  </span>
                </th>
                <td className="muted ellipsis wide-only">{r.group === "draft" ? "草稿" : r.code ?? "—"}</td>
                <td>{r.lane ? <Lane lane={r.lane} /> : <span className="muted">—</span>}</td>
                <td>
                  {r.stage ? (
                    <span className="cell-title">
                      <StageCells bars={r.bars} />
                      <span className="nowrap">{r.stage}</span>
                    </span>
                  ) : (
                    <span className="muted">—</span>
                  )}
                </td>
                <td className={`ellipsis ${r.tone === "bad" ? "tone-danger" : r.tone === "need" ? "tone-warn" : "muted"}`} title={r.now}>
                  {r.now}
                </td>
                <td className="muted num nowrap" title={usdNote(cost.get(r.code ?? ""))}>
                  {usd(cost.get(r.code ?? ""))}
                </td>
                <td className="muted num nowrap">{r.waiting == null ? "—" : duration(r.waiting)}</td>
                <td className="muted num nowrap wide-only">{r.updated ? clock(r.updated) : "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {!shown.length && <p className="placeholder">{rows.length ? "没有符合条件的需求。" : "还没有需求。点左上角的“新建需求”开始。"}</p>}
        <HealthSection metrics={metrics} stats={stats} report={report} />
      </div>
    </>
  );
}
