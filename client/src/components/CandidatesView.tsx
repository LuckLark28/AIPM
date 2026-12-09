// 新需求建议的列表（docs/design/03-workbench.md 3.9、第 4 节）。数据只用 aipm inbox --json 里 candidate 事项的 detail。
// 点进评审页、批准、否决、合并都是下一批。
import type { InboxItem } from "../engine/types";
import { NEXT_BATCH } from "../model/labels";
import { duration } from "../model/time";

export default function CandidatesView({ items }: { items: InboxItem[] }) {
  const cands = items.filter((i) => i.type === "candidate");
  return (
    <>
      <header className="page-head">
        <h1>新需求建议</h1>
        <p className="small muted">来自线上数据和用户反馈。AI 已经为每一条起草了需求文档。</p>
      </header>
      {cands.length === 0 && <div className="placeholder">现在没有新需求建议。</div>}
      {cands.map((c) => {
        const d = c.detail ?? {};
        const gates = Object.entries((d.gates ?? {}) as Record<string, string>);
        const failed = gates.filter(([, v]) => v !== "pass").map(([k]) => k);
        return (
          <section key={c.key} className="cand">
            <div style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
              <h3>{c.title}</h3>
              <span className="small muted">
                {d.candidate_id} · 等了 {duration(c.waiting_seconds)}
              </span>
            </div>
            {c.text && <p>{c.text}</p>}
            {(d.sources ?? []).map((s: { signal: string; type: string; summary: string }) => (
              <p key={s.signal} className="small muted">
                来源 {s.signal}（{s.type}）：{s.summary}
              </p>
            ))}
            <p className="small">
              建议通道 {d.doc_lane ?? d.suggested_lane ?? "—"} ·{" "}
              {gates.length ? (failed.length ? <span className="check-bad">自动检查没通过：{failed.join("、")}</span> : "自动检查通过") : "还没有自动检查结果"}
              {d.open_questions?.count ? ` · 还有 ${d.open_questions.count} 个待定问题` : ""}
            </p>
            {d.why_not && <p className="small check-bad">现在不能批准：{d.why_not}</p>}
            {(d.previously_rejected ?? []).length > 0 && <p className="small muted">类似的建议以前被否决过。</p>}
            <div className="actions" style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
              <button className="btn" disabled title={NEXT_BATCH}>
                看需求文档
              </button>
              <button className="btn" disabled title={NEXT_BATCH}>
                否决
              </button>
              <button className="btn" disabled title={NEXT_BATCH}>
                合并
              </button>
              <button className="btn primary" disabled title={NEXT_BATCH}>
                批准
              </button>
            </div>
          </section>
        );
      })}
    </>
  );
}
