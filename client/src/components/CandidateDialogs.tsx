// 新需求建议的三个确认框（列表和评审页共用）：批准（一条时可以改通道）、否决（理由必填）、合并到另一条。
import { useState } from "react";
import type { InboxItem } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import { candidateArgv, DRAFT_LANES, LANE_NOTES, type DraftLane } from "../model/actions";
import { Confirm } from "./setup/parts";

export interface CandidateAsk {
  kind: "approve" | "reject" | "merge";
  ids: string[];
}

interface Props {
  ask: CandidateAsk;
  /** 等你看的全部建议 */
  items: InboxItem[];
  actions: Actions;
  scope: string;
  onClose: () => void;
  /** 做成了：批准时带上新建的变更 */
  onDone?: (kind: CandidateAsk["kind"], changes: string[]) => void;
}

const idOf = (i: InboxItem) => String(i.detail?.candidate_id);

export default function CandidateDialogs({ ask, items, actions, scope, onClose, onDone }: Props) {
  const chosen = ask.ids.map((id) => items.find((i) => idOf(i) === id)).filter((x): x is InboxItem => !!x);
  const others = items.filter((i) => !ask.ids.includes(idOf(i)));
  const single = chosen.length === 1 ? chosen[0] : null;
  const docLane = single?.detail?.doc_lane ?? single?.detail?.suggested_lane ?? null;
  const [lane, setLane] = useState<string | null>(docLane);
  const [reason, setReason] = useState("");
  const [into, setInto] = useState<string | null>(others.length === 1 ? idOf(others[0]) : null);
  const names = chosen.map((i) => `${i.title}（${idOf(i)}）`);

  async function approve() {
    const args = single && lane !== docLane ? candidateArgv.approveLane(idOf(single), lane as DraftLane, reason) : candidateArgv.approve(ask.ids);
    if (!args) return;
    onClose();
    const out = await actions.run(scope, "批准", args);
    const rows: { ok?: boolean; change_id?: string }[] = Array.isArray(out?.output.results) ? out.output.results : [];
    const made = rows.filter((r) => r.ok && r.change_id).map((r) => String(r.change_id));
    if (made.length) onDone?.("approve", made);
  }

  async function reject() {
    onClose();
    // 引擎一次否决一条：一条一条来，有一条没做成就停下，引擎的原话留在页面上
    for (const id of ask.ids) {
      const args = candidateArgv.reject(id, reason);
      if (!args || !(await actions.run(scope, "否决", args))?.ok) return;
    }
    onDone?.("reject", []);
  }

  async function merge() {
    if (!into) return;
    onClose();
    if ((await actions.run(scope, "合并", candidateArgv.merge(into, ask.ids[0])))?.ok) onDone?.("merge", []);
  }

  if (ask.kind === "reject")
    return (
      <Confirm
        title={ask.ids.length > 1 ? `否决这 ${ask.ids.length} 条建议？` : "否决这条建议？"}
        lines={[...names, "不会建需求。理由会记下来，以后有类似的反馈，AI 会看到这次为什么没做。"]}
        confirm="否决"
        busy={!reason.trim()}
        onConfirm={() => void reject()}
        onCancel={onClose}
      >
        <label className="field">
          <span className="small">为什么不做（必填）</span>
          <textarea rows={3} autoFocus value={reason} onChange={(e) => setReason(e.target.value)} />
        </label>
      </Confirm>
    );

  if (ask.kind === "merge")
    return (
      <Confirm
        title="合并到另一条建议？"
        lines={[`${names[0] ?? ask.ids[0]} 的来源并进下面选的那一条，自己的需求文档不再用。`, "留下的那一条由 AI 按合并后的来源重新起草需求文档，起草好了再等你看。"]}
        confirm="合并"
        busy={!into}
        onConfirm={() => void merge()}
        onCancel={onClose}
      >
        <fieldset className="choices">
          <legend className="small">并进哪一条</legend>
          {others.length === 0 && <p className="small muted">没有别的建议可以合并。</p>}
          {others.map((i) => (
            <label key={i.key} className={into === idOf(i) ? "choice on" : "choice"}>
              <input type="radio" name="merge-into" checked={into === idOf(i)} onChange={() => setInto(idOf(i))} />
              {i.title}（{idOf(i)}）
            </label>
          ))}
        </fieldset>
      </Confirm>
    );

  const blocked = chosen.filter((i) => i.detail?.why_not);
  const changed = !!single && lane !== docLane;
  return (
    <Confirm
      title={ask.ids.length > 1 ? `批准这 ${ask.ids.length} 条建议？` : "批准，开始做？"}
      lines={[...names, "每一条：建一个需求，放进 AI 起草的需求文档，用你的密钥签名批准。之后 AI 接着写方案。"]}
      confirm="批准（签名）"
      busy={changed && !reason.trim()}
      onConfirm={() => void approve()}
      onCancel={onClose}
    >
      {blocked.map((i) => (
        <p key={i.key} className="small check-bad">
          {idOf(i)} 现在批准不了：{i.detail?.why_not}
        </p>
      ))}
      {single && (
        <fieldset className="choices">
          <legend className="small">通道（需求文档里写的是 {docLane ?? "—"}）</legend>
          {DRAFT_LANES.map((l) => (
            <label key={l} className={lane === l ? "choice on" : "choice"}>
              <input type="radio" name="candidate-lane" checked={lane === l} onChange={() => setLane(l)} />
              {LANE_NOTES[l]}
            </label>
          ))}
        </fieldset>
      )}
      {changed && (
        <label className="field">
          <span className="small">为什么改成 {lane}（必填，记进审批记录）</span>
          <textarea rows={2} value={reason} onChange={(e) => setReason(e.target.value)} />
        </label>
      )}
    </Confirm>
  );
}
