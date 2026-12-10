// 待定问题（3.2 第 2 点、9.9）：批准前要全部答完。有候选答案的点一下选，AI 建议的那个标出来；没有候选的写答案。
// 回答由引擎写回文档的“待定问题”一节并单独提交（aipm open-question resolve，要签名），不算编辑方案。
import { useState } from "react";
import type { OpenQuestion, OpenQuestionList } from "../engine/types";
import { Check } from "./Task";

interface Props {
  list: OpenQuestionList;
  /** 只列这几份文档里的问题（当前阶段的文档） */
  docs: string[];
  busy: string | null;
  onResolve: (q: OpenQuestion, how: { option: number } | { text: string }) => void;
  /** 没回答的都按 AI 的建议来（草稿用）。没有给就不显示这个按钮 */
  onAllSuggested?: () => void;
}

function Question({ q, canResolve, busy, onResolve }: { q: OpenQuestion; canResolve: boolean; busy: string | null; onResolve: Props["onResolve"] }) {
  const [text, setText] = useState("");
  const open = !q.answered && q.resolvable && canResolve;
  return (
    <li className={q.answered ? "oq answered" : "oq"}>
      {q.answered && (
        <span className="check-ok">
          <Check />
          <span className="sr-only">已回答</span>
        </span>
      )}
      <div className="q">
        {q.answered ? q.text : <b>{q.text}</b>}
        {q.answered && q.answer && <span className="muted">　{q.answer}</span>}
        {!q.answered && !q.resolvable && q.why_not && <p className="check-bad">不能在这里回答：{q.why_not}</p>}
        {!q.answered && q.suggestion && !q.options.length && <p className="muted">AI 的建议：{q.suggestion}</p>}
      </div>
      {open && q.options.length > 0 && (
        <div className="oq-options">
          {q.options.map((o, i) => (
            <button key={o.text} className={o.suggested ? "btn suggested" : "btn"} disabled={!!busy} onClick={() => onResolve(q, { option: i + 1 })}>
              {o.text}
              {o.suggested ? " · AI 建议" : ""}
            </button>
          ))}
        </div>
      )}
      {open && (
        <div className="oq-text">
          <input
            type="text"
            value={text}
            disabled={!!busy}
            placeholder={q.options.length ? "都不合适？写你的答案" : "写你的答案"}
            aria-label={`回答：${q.text}`}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && text.trim() && !busy && onResolve(q, { text: text.trim() })}
          />
          <button className="btn" disabled={!text.trim() || !!busy} onClick={() => onResolve(q, { text: text.trim() })}>
            回答
          </button>
        </div>
      )}
    </li>
  );
}

export default function OpenQuestions({ list, docs, busy, onResolve, onAllSuggested }: Props) {
  const qs = list.questions.filter((q) => docs.includes(q.doc));
  if (!qs.length) return null;
  const left = qs.filter((q) => !q.answered).length;
  return (
    <section className="open-questions" id="open-questions" aria-label="待定问题">
      <div className="oq-title">
        <h2>待定问题</h2>
        <span className="small muted">{left ? `还有 ${left} 个没回答，答完才能批准` : "都答完了"}</span>
        {onAllSuggested && list.can_resolve && qs.some((q) => !q.answered && q.resolvable && q.suggestion) && (
          <button className="btn" disabled={!!busy} onClick={onAllSuggested}>
            都按 AI 的建议
          </button>
        )}
      </div>
      {!list.can_resolve && list.why_not && <p className="small check-bad">现在不能回答：{list.why_not}</p>}
      {busy && <p className="small muted">正在{busy}……</p>}
      <ul>
        {qs.map((q) => (
          <Question key={q.id} q={q} canResolve={list.can_resolve} busy={busy} onResolve={onResolve} />
        ))}
      </ul>
      <p className="small muted">
        答案要求正文跟着改的，在右栏的讨论里让 AI 改；回答只写进“待定问题”这一节。
      </p>
    </section>
  );
}
