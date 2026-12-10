// 上线评估（docs/design/03-workbench.md 3.7；画布 Evaluation）：没有线上指标的成功标准一条一行，选达成或没达成；达成可以不写依据，没达成要写原因。
// 选过的留在原来的位置、写着结论，不让下一条顶上来。
// 每条一次 aipm outcome set，要签名；全部有结论之后引擎关闭这个需求，没达成的由引擎生成信号。
import { useState } from "react";
import type { ScopeState } from "../hooks/useActions";
import { MET_NOTE } from "../model/actions";

export interface Criterion {
  id: string;
  statement: string;
  how?: string | null;
  by?: string | null;
  when?: string | null;
  /** 已经选过的结论；还没选的是 null（旧版引擎不给，也不列选过的） */
  verdict?: "met" | "not_met" | null;
  note?: string | null;
}

function One({ c, busy, onSet }: { c: Criterion; busy: boolean; onSet: (met: boolean, note: string) => void }) {
  const [note, setNote] = useState("");
  const what = (
    <th scope="row">
      {c.id} {c.statement}
      {!c.verdict && (c.how || c.by || c.when) && <p className="tiny muted">{[c.how, c.by && `约定由 ${c.by} 评估`, c.when && `时间：${c.when}`].filter(Boolean).join(" · ")}</p>}
    </th>
  );
  if (c.verdict)
    return (
      <tr>
        {what}
        <td>{c.note && c.note !== MET_NOTE ? c.note : ""}</td>
        <td className={`num ${c.verdict === "met" ? "tone-ok" : "tone-danger"}`}>{c.verdict === "met" ? "✓ 你已验收：达成" : "✗ 你已验收：没达成"}</td>
      </tr>
    );
  return (
    <tr>
      {what}
      <td>
        <div className="field">
          <textarea rows={2} value={note} disabled={busy} aria-label={`${c.id} 的说明，没达成时必填`} placeholder="说明。没达成时必填：哪里不对" onChange={(e) => setNote(e.target.value)} />
        </div>
      </td>
      <td className="num">
        <div className="row-buttons" style={{ justifyContent: "flex-end" }}>
          <button className="btn" disabled={busy || !note.trim()} title={note.trim() ? undefined : "先写哪里不对"} onClick={() => onSet(false, note.trim())}>
            没达成
          </button>
          <button className="btn primary" disabled={busy} onClick={() => onSet(true, note.trim() || MET_NOTE)}>
            达成
          </button>
        </div>
      </td>
    </tr>
  );
}

export default function Evaluation({ criteria, scope, onSet }: { criteria: Criterion[]; scope: ScopeState; onSet: (criterion: string, met: boolean, note: string) => void }) {
  return (
    <table className="table" aria-label="要你验收的成功标准">
      <colgroup>
        <col style={{ width: "38%" }} />
        <col />
        <col style={{ width: 160 }} />
      </colgroup>
      <tbody>
        {criteria.map((c) => (
          <One key={c.id} c={c} busy={scope.running != null} onSet={(met, note) => onSet(c.id, met, note)} />
        ))}
      </tbody>
    </table>
  );
}
