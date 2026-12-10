// 审查意见（9.4、第 7 节“批准后重新审查不通过”）：aipm review show 里最后一轮不满足的条目和还没解决的意见。
import type { ReviewShow } from "../engine/types";

export function reviewLines(r: ReviewShow): string[] {
  const out: string[] = [];
  const last = r.rounds[r.rounds.length - 1];
  const items = new Map(r.items.map((i) => [i.id, i.text]));
  for (const [id, v] of Object.entries(last?.verdicts ?? {})) {
    if (v.verdict !== "pass") out.push(`${id}${items.get(id) ? `（${items.get(id)}）` : ""}不满足${v.note ? `：${v.note}` : ""}`);
  }
  for (const c of r.comments) {
    if (c.status !== "已解决") out.push(`${c.id}（${c.level}，${c.status}）：${c.text}`);
  }
  return out;
}

export default function ReviewNotes({ review, error, onClose }: { review: ReviewShow | null; error: string | null; onClose: () => void }) {
  const lines = review ? reviewLines(review) : [];
  return (
    <section className="review-notes" aria-label="审查意见">
      <div className="oq-title">
        <h3 className="grow">审查意见</h3>
        <button className="link" onClick={onClose}>
          收起
        </button>
      </div>
      {error && <p className="small check-bad">{error}</p>}
      {!review && !error && <p className="small muted">正在读取……</p>}
      {review && !lines.length && <p className="small muted">没有不满足的条目和没解决的意见。</p>}
      <ul>
        {lines.map((l) => (
          <li key={l} className="small">
            {l}
          </li>
        ))}
      </ul>
    </section>
  );
}
