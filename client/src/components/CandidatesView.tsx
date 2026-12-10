// 新需求建议的列表（docs/design/03-workbench.md 3.9、第 4 节；画布 Candidates）。数据是 aipm inbox --json 里 candidate 事项的 detail。
// 每条可以直接批准、否决、合并，也可以勾几条一起批准、否决；点标题进评审页看需求文档、和 AI 讨论。
import { useState } from "react";
import type { InboxItem } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import { duration } from "../model/time";
import CandidateDialogs, { type CandidateAsk } from "./CandidateDialogs";
import { ResultBox } from "./setup/parts";

export const isCandidate = (i: InboxItem) => i.type === "candidate" || i.type === "postmortem_overdue";
const SCOPE = "candidates";

export function CandidateFacts({ item }: { item: InboxItem }) {
  const d = item.detail ?? {};
  const gates = Object.entries((d.gates ?? {}) as Record<string, string>);
  const failed = gates.filter(([, v]) => v !== "pass").map(([k]) => k);
  return (
    <>
      {d.postmortem && <p className={item.type === "postmortem_overdue" ? "small check-bad" : "small"}>紧急修复之后的复盘{item.type === "postmortem_overdue" ? "，已经逾期：处理之前不能再开新的紧急修复" : ""}。</p>}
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
    </>
  );
}

export default function CandidatesView({ items, actions, onOpen }: { items: InboxItem[]; actions: Actions; onOpen: (id: string) => void }) {
  const cands = items.filter(isCandidate);
  const [picked, setPicked] = useState<string[]>([]);
  const [ask, setAsk] = useState<CandidateAsk | null>(null);
  const state = actions.state(SCOPE);
  const busy = state.running != null;
  const idOf = (i: InboxItem) => String(i.detail?.candidate_id);
  const chosen = picked.filter((p) => cands.some((c) => idOf(c) === p)); // 处理掉的自然不算
  return (
    <>
      <header className="page-head">
        <h1>{cands.length ? `有 ${cands.length} 条建议等你看` : "新需求建议"}</h1>
        <p className="small muted">来自线上数据和用户反馈。AI 为每一条起草需求文档，做不做由你定。</p>
      </header>
      <ResultBox scope={state} onDismiss={() => actions.dismiss(SCOPE)} />
      {cands.length === 0 && <div className="placeholder">现在没有新需求建议。</div>}
      {cands.length > 1 && (
        <div className="cand-batch">
          <span className="small muted">{chosen.length ? `勾了 ${chosen.length} 条` : "勾几条可以一起处理"}</span>
          <div className="row-buttons">
            <button className="btn" disabled={!chosen.length || busy} onClick={() => setAsk({ kind: "reject", ids: chosen })}>
              否决勾选的
            </button>
            <button className="btn primary" disabled={!chosen.length || busy} onClick={() => setAsk({ kind: "approve", ids: chosen })}>
              批准勾选的
            </button>
          </div>
        </div>
      )}
      {cands.map((c) => {
        const id = idOf(c);
        return (
          <section key={c.key} className="cand">
            <div style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
              <h3>
                {cands.length > 1 && (
                  <input
                    type="checkbox"
                    aria-label={`勾选 ${c.title}`}
                    checked={chosen.includes(id)}
                    disabled={busy}
                    onChange={(e) => setPicked(e.target.checked ? [...chosen, id] : chosen.filter((x) => x !== id))}
                  />
                )}{" "}
                {c.title}
              </h3>
              <span className="small muted">
                {id} · 等了 {duration(c.waiting_seconds)}
              </span>
            </div>
            {c.text && <p>{c.text}</p>}
            <CandidateFacts item={c} />
            <div className="cand-actions">
              <button className="link" onClick={() => onOpen(id)}>
                看需求文档，和 AI 讨论
              </button>
              <div className="row-buttons">
                <button className="btn" disabled={busy} onClick={() => setAsk({ kind: "reject", ids: [id] })}>
                  否决
                </button>
                <button className="btn" disabled={busy || cands.length < 2} title={cands.length < 2 ? "没有别的建议可以合并" : undefined} onClick={() => setAsk({ kind: "merge", ids: [id] })}>
                  合并到另一条建议
                </button>
                <button className="btn primary" disabled={busy || c.detail?.ready === false} title={c.detail?.why_not ?? undefined} onClick={() => setAsk({ kind: "approve", ids: [id] })}>
                  批准
                </button>
              </div>
            </div>
          </section>
        );
      })}
      {cands.length > 0 && (
        <p className="small muted">处理之后：批准的变成一个需求，AI 接着写方案；否决的记下理由；合并的由 AI 重新起草一份需求文档，再等你看。</p>
      )}
      {ask && <CandidateDialogs key={`${ask.kind}:${ask.ids.join()}`} ask={ask} items={cands} actions={actions} scope={SCOPE} onClose={() => setAsk(null)} onDone={() => setPicked([])} />}
    </>
  );
}
