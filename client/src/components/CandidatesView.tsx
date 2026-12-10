// 新需求建议的列表（docs/design/03-workbench.md 3.9、第 4 节；画布 Candidates）。数据是 aipm inbox --json 里 candidate 事项的 detail。
// 每条可以直接批准、否决、合并，也可以勾几条一起批准、否决；点标题进评审页看需求文档、和 AI 讨论。
import { useState } from "react";
import type { InboxItem } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import { duration } from "../model/time";
import CandidateDialogs, { type CandidateAsk } from "./CandidateDialogs";
import PageHead, { Lane } from "./PageHead";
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
      <PageHead title="新需求建议" meta="来自线上数据、用户反馈和事故复盘。AI 为每一条起草需求文档，做不做由你定" />
      <section className={cands.length ? "action-bar ready" : "action-bar calm"} aria-label="现在要你做的事">
        <div className="what">
          <strong>{cands.length ? `有 ${cands.length} 条建议等你看` : "现在没有新需求建议"}</strong>
          {cands.length > 1 && <span className="tiny muted">{chosen.length ? `勾了 ${chosen.length} 条` : "勾几条可以一起处理"}</span>}
        </div>
        {cands.length > 1 && (
          <div className="actions">
            <button className="btn" disabled={!chosen.length || busy} onClick={() => setAsk({ kind: "reject", ids: chosen })}>
              否决勾选的…
            </button>
            <button className="btn primary" disabled={!chosen.length || busy} onClick={() => setAsk({ kind: "approve", ids: chosen })}>
              批准勾选的…
            </button>
          </div>
        )}
      </section>
      <div className="page-body">
        <ResultBox scope={state} onDismiss={() => actions.dismiss(SCOPE)} />
        {cands.length > 0 && (
          <table className="table">
            <colgroup>
              {cands.length > 1 && <col style={{ width: 32 }} />}
              <col />
              <col style={{ width: 80 }} />
              <col style={{ width: 236 }} />
            </colgroup>
            <thead>
              <tr>
                {cands.length > 1 && <th scope="col" aria-label="勾选" />}
                <th scope="col">建议</th>
                <th scope="col">通道</th>
                <th scope="col" aria-label="操作" />
              </tr>
            </thead>
            <tbody>
              {cands.map((c) => {
                const id = idOf(c);
                const lane = c.detail?.doc_lane ?? c.detail?.suggested_lane;
                return (
                  <tr key={c.key}>
                    {cands.length > 1 && (
                      <td>
                        <input
                          type="checkbox"
                          aria-label={`勾选 ${c.title}`}
                          checked={chosen.includes(id)}
                          disabled={busy}
                          onChange={(e) => setPicked(e.target.checked ? [...chosen, id] : chosen.filter((x) => x !== id))}
                        />
                      </td>
                    )}
                    <th scope="row">
                      <button className="title-link" title="看需求文档，和 AI 讨论" onClick={() => onOpen(id)}>
                        {c.title}
                      </button>
                      <div className="cand-facts">
                        <p className="tiny muted">
                          {id} · 等了 {duration(c.waiting_seconds)}
                        </p>
                        {c.text && <p className="small">{c.text}</p>}
                        <CandidateFacts item={c} />
                      </div>
                    </th>
                    <td>{lane ? <Lane lane={lane} /> : "—"}</td>
                    <td className="num">
                      <div className="row-buttons end">
                        <button className="btn" disabled={busy} onClick={() => setAsk({ kind: "reject", ids: [id] })}>
                          否决…
                        </button>
                        <button className="btn" disabled={busy || cands.length < 2} title={cands.length < 2 ? "没有别的建议可以合并" : "合并到另一条建议"} onClick={() => setAsk({ kind: "merge", ids: [id] })}>
                          合并…
                        </button>
                        <button className="btn primary" disabled={busy || c.detail?.ready === false} title={c.detail?.why_not ?? undefined} onClick={() => setAsk({ kind: "approve", ids: [id] })}>
                          批准…
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
        {cands.length > 0 && (
          <section className="block">
            <h2>处理之后</h2>
            <table className="table">
              <colgroup>
                <col style={{ width: 80 }} />
                <col />
              </colgroup>
              <tbody>
                <tr>
                  <th scope="row">批准</th>
                  <td>变成一个需求，AI 接着写方案。想改的话，先点标题进去和 AI 讨论</td>
                </tr>
                <tr>
                  <th scope="row">否决</th>
                  <td>要填理由，这条建议关闭</td>
                </tr>
                <tr>
                  <th scope="row">合并</th>
                  <td>两条说的是同一件事时并成一条，AI 重新起草一份需求文档，再等你看</td>
                </tr>
              </tbody>
            </table>
          </section>
        )}
      </div>
      {ask && <CandidateDialogs key={`${ask.kind}:${ask.ids.join()}`} ask={ask} items={cands} actions={actions} scope={SCOPE} onClose={() => setAsk(null)} onDone={() => setPicked([])} />}
    </>
  );
}
