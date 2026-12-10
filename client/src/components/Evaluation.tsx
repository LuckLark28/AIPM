// 上线评估（docs/design/03-workbench.md 3.7；画布 Evaluation）：没有线上指标的成功标准一条一张，写依据，选达成或没达成。
// 每条一次 aipm outcome set，要签名；全部有结论之后引擎关闭这个需求，没达成的由引擎生成信号。
import { useState } from "react";
import type { ScopeState } from "../hooks/useActions";

export interface Criterion {
  id: string;
  statement: string;
  how?: string | null;
  by?: string | null;
  when?: string | null;
}

function One({ c, busy, onSet }: { c: Criterion; busy: boolean; onSet: (met: boolean, note: string) => void }) {
  const [note, setNote] = useState("");
  const ok = !!note.trim() && !busy;
  const why = note.trim() ? undefined : "先写依据";
  return (
    <li className="criterion">
      <p>
        <b>{c.id}</b> {c.statement}
      </p>
      {(c.how || c.by || c.when) && (
        <p className="small muted">{[c.how, c.by && `约定由 ${c.by} 评估`, c.when && `时间：${c.when}`].filter(Boolean).join(" · ")}</p>
      )}
      <label className="field">
        <span className="small">你的结论和依据（必填）</span>
        <textarea rows={2} value={note} disabled={busy} onChange={(e) => setNote(e.target.value)} />
      </label>
      <div className="row-buttons">
        <button className="btn" disabled={!ok} title={why} onClick={() => onSet(false, note.trim())}>
          没达成
        </button>
        <button className="btn primary" disabled={!ok} title={why} onClick={() => onSet(true, note.trim())}>
          达成
        </button>
      </div>
    </li>
  );
}

export default function Evaluation({ criteria, scope, onSet }: { criteria: Criterion[]; scope: ScopeState; onSet: (criterion: string, met: boolean, note: string) => void }) {
  return (
    <ul className="criteria" aria-label="等你评估的成功标准">
      {criteria.map((c) => (
        <One key={c.id} c={c} busy={scope.running != null} onSet={(met, note) => onSet(c.id, met, note)} />
      ))}
    </ul>
  );
}
