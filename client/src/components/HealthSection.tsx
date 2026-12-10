// 总览下面的系统健康（画布 Overview；docs/design/03-workbench.md 第 6 节）：服务和费用、流程指标、各阶段用时、需要注意的事。
import { errorText } from "../engine/api";
import type { HealthReport, Metrics, Stats } from "../engine/types";
import type { AsyncState } from "../hooks/useAsync";
import { processRows, serviceRows, type HealthRow } from "../model/health";
import { stageName } from "../model/labels";
import { duration } from "../model/time";
import { Lane } from "./PageHead";

function Rows({ rows, label }: { rows: HealthRow[]; label: string }) {
  return (
    <table className="table" aria-label={label}>
      <colgroup>
        <col style={{ width: 128 }} />
        <col style={{ width: 80 }} />
        <col />
      </colgroup>
      <tbody>
        {rows.map((r) => (
          <tr key={r.label}>
            <th scope="row">{r.label}</th>
            <td className={r.tone && `tone-${r.tone}`}>{r.value}</td>
            <td className="muted">{r.note}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

interface Props {
  metrics: AsyncState<Metrics>;
  stats: AsyncState<Stats>;
  report: AsyncState<HealthReport>;
}

export default function HealthSection({ metrics, stats, report }: Props) {
  const errors = [metrics, stats, report].flatMap((x) => (x.error != null ? [errorText(x.error)] : []));
  const service = serviceRows(report.value, metrics.value, stats.value);
  const process = processRows(metrics.value);
  const flow = metrics.value?.flow_times ?? [];
  const attention = stats.value?.attention ?? [];
  return (
    <section className="health" aria-label="系统健康">
      <h2>系统健康</h2>
      {[...new Set(errors)].map((e) => (
        <p key={e} className="small check-bad">
          读不了：{e}
        </p>
      ))}
      {!service.length && !process.length && !errors.length && <p className="small muted">正在读取……</p>}
      <div className="health-grid">
        {service.length > 0 && <Rows rows={service} label="服务和费用" />}
        {process.length > 0 && <Rows rows={process} label="流程" />}
      </div>
      {flow.length > 0 && (
        <details>
          <summary className="small">各阶段用时</summary>
          <table className="table">
            <colgroup>
              <col style={{ width: 88 }} />
              <col />
              <col style={{ width: 72 }} />
              <col style={{ width: 120 }} />
              <col style={{ width: 120 }} />
              <col style={{ width: 120 }} />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">通道</th>
                <th scope="col">阶段</th>
                <th scope="col" className="num">走完</th>
                <th scope="col" className="num">用时中位数</th>
                <th scope="col" className="num">最长</th>
                <th scope="col" className="num">其中等人</th>
              </tr>
            </thead>
            <tbody>
              {flow.map((f) => (
                <tr key={`${f.lane}:${f.stage}`}>
                  <td>
                    <Lane lane={f.lane} />
                  </td>
                  <th scope="row">{stageName(f.stage)}</th>
                  <td className="num">{f.visits} 次</td>
                  <td className="num">{duration(f.total_seconds.median)}</td>
                  <td className="num">{duration(f.total_seconds.max)}</td>
                  <td className="num">{duration(f.human_wait_seconds.median)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </details>
      )}
      {attention.length > 0 && (
        <details>
          <summary className="small">需要注意的 {attention.length} 条</summary>
          <ul className="attention small">
            {attention.map((a, i) => (
              <li key={i}>{a}</li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}
