// “现在要你做的事”（docs/design/03-workbench.md 第 2 节、3.2、第 4 节、第 7 节）。按钮点了交给上层运行命令（onAction）；
// 运行中的按钮写“正在……”，同一个需求的别的按钮先不可点；做完之后结果写在卡片下面，引擎拒绝时是它的原话。
import { useEffect, useState, type ReactNode } from "react";
import type { ScopeState } from "../hooks/useActions";
import type { ActionId } from "../model/actions";
import { checksLine, type CardAction, type CardModel } from "../model/card";

interface Props {
  /** 卡片在页面里的 id：左栏点哪一件事就滚到哪一张 */
  id?: string;
  card: CardModel;
  /** 同一页有几张卡片：不吸顶，免得叠在一起 */
  several?: boolean;
  commands?: string[];
  scope: ScopeState;
  /** text：回答问题时写的回答 */
  onAction: (id: ActionId, text?: string) => void;
  onDismiss: () => void;
  onJumpToQuestions?: () => void;
  onRecheck?: () => void;
  onShowReview?: () => void;
  onSettings?: () => void;
  /** 点了“先和 AI 讨论”：打开右栏的讨论 */
  onDiscuss?: () => void;
  /** 引擎说这个需求的讨论开着 */
  discussing?: boolean;
  children?: ReactNode;
}

const Check = () => (
  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="#1A7F47" strokeWidth="2" aria-hidden="true">
    <path d="M3 8.5l3.2 3.2L13 5" />
  </svg>
);

export default function ActionCard({ id, card, several, commands, scope, onAction, onDismiss, onJumpToQuestions, onRecheck, onShowReview, onSettings, onDiscuss, discussing, children }: Props) {
  const [answer, setAnswer] = useState("");
  useEffect(() => {
    if (scope.result?.tone === "ok") setAnswer(""); // 发出去了，清掉
  }, [scope.result]);
  const busy = scope.running != null;
  const tall = several || card.kind === "question" || card.kind === "change_request" || card.checkFailures.length > 0 || card.details.length > 0 || children != null;
  let cls = card.urgent ? "card urgent" : card.needsYou ? "card" : "card calm";
  if (tall) cls += " tall";

  function button(a: CardAction) {
    const running = scope.running === a.label;
    const needsText = a.id === "answer" && !answer.trim();
    const why = a.disabled ?? (needsText ? "先写回答" : busy && !running ? `正在${scope.running}` : null);
    return (
      <button
        key={a.label}
        className={a.primary ? "btn primary" : "btn"}
        disabled={!!why || busy}
        title={why ?? undefined}
        aria-busy={running || undefined}
        onClick={() => {
          if (a.id === "answer" || a.id === "allow-write") onAction(a.id, answer.trim());
          else onAction(a.id);
        }}
      >
        {running ? `正在${a.label}……` : a.label}
      </button>
    );
  }

  return (
    <section className={cls} id={id} aria-label="现在要你做的事">
      <span className="eyebrow">{card.needsYou ? "现在要你做的事" : "现在不需要你"}</span>
      {card.needsYou && <h2>{card.headline}</h2>}
      {card.quote && <p className="quote">{card.quote}</p>}
      {card.details.length > 0 && (
        <dl className="details">
          {card.details.map((d, i) => (
            <div key={i}>
              <dt>{d.label}</dt>
              <dd>{d.text}</dd>
            </div>
          ))}
        </dl>
      )}
      {card.lines.map((l) => (
        <p key={l} className={card.needsYou ? "small" : undefined}>
          {l}
        </p>
      ))}
      {card.checkFailures.length > 0 && (
        <ul className="failures small">
          {card.checkFailures.map((f) => (
            <li key={f}>{f}</li>
          ))}
        </ul>
      )}
      {card.kind === "question" && (
        <label className="field">
          <span className="small">你的回答</span>
          <textarea rows={3} value={answer} disabled={busy} onChange={(e) => setAnswer(e.target.value)} />
          <span className="small muted">回答会带给这个需求的每个角色，它们按你的回答接着做。回答不改任何已批准的文档，也不算批准。</span>
        </label>
      )}
      {discussing && (
        <p className="small tone-warn">讨论开着：批准、退回、回答等要先在右栏结束讨论，否则引擎会拒绝（暂缓、废弃除外）。</p>
      )}
      {children}
      {busy && !card.actions.some((a) => a.label === scope.running) && (
        <p className="small muted" role="status">
          正在{scope.running}……
        </p>
      )}
      {scope.result && (
        <div className={`result ${scope.result.tone}`} role="status">
          <div>
            <p>{scope.result.text}</p>
            {scope.result.lines.map((l, i) => (
              <p key={i} className="small">
                {l}
              </p>
            ))}
          </div>
          <button className="link" onClick={onDismiss} aria-label="关掉这条结果">
            知道了
          </button>
        </div>
      )}
      {(card.checks || card.actions.length > 0 || card.discuss || card.checking) && (
        <div className="row">
          <div className="facts">
            {card.checking && <span className="muted">正在运行自动检查……</span>}
            {!card.checking &&
              card.checks &&
              (card.checks.passed ? (
                <span className="check-ok">
                  <Check />
                  {checksLine(card.checks)}
                </span>
              ) : (
                <span className="check-bad">{checksLine(card.checks)}</span>
              ))}
            {onRecheck && !card.checking && (
              <button className="link" onClick={onRecheck} disabled={busy}>
                重新检查
              </button>
            )}
            {card.openQuestions > 0 && onJumpToQuestions && (
              <button className="link" onClick={onJumpToQuestions}>
                去回答
              </button>
            )}
            {card.reviewKind && onShowReview && (
              <button className="link" onClick={onShowReview}>
                看审查意见
              </button>
            )}
            {card.settings && onSettings && (
              <button className="link" onClick={onSettings}>
                去设置改配置
              </button>
            )}
            {card.discuss?.note && <span className="muted">讨论暂时开不了：{card.discuss.note}</span>}
          </div>
          <div className="actions">
            {card.discuss && (
              <button className="btn" disabled={!!card.discuss.note || !onDiscuss} title={card.discuss.note ?? undefined} onClick={onDiscuss}>
                {card.discuss.label}
              </button>
            )}
            {card.actions.map(button)}
          </div>
        </div>
      )}
      {commands && commands.length > 0 && (
        <details className="commands">
          <summary>在命令行里做</summary>
          <ul>
            {commands.map((c) => (
              <li key={c}>
                <code>{c}</code>
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}
