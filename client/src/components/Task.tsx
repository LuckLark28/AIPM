// “现在要你做的事”分成两块（docs/design/03-workbench.md 第 2 节、3.2、第 4 节、第 7 节）：
// 操作栏（ActionBar）固定在阶段条下面，一句话和按钮；内容（TaskBody）在文档前面，跟着文档滚。一个需求有几件事时各有一条操作栏、一块内容。
// 按钮点了交给上层运行命令（onAction）；运行中的按钮写“正在……”，同一个需求的别的按钮先不可点；结果写在内容里，引擎拒绝时是它的原话。
import type { ReactNode } from "react";
import type { ScopeState } from "../hooks/useActions";
import type { ActionId } from "../model/actions";
import { checksLine, type CardAction, type CardModel } from "../model/card";
import { barActions, type CardOptions } from "../model/options";
import { ResultBox } from "./setup/parts";

export const Check = () => (
  <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
    <path d="M3 8.5l3.2 3.2L13 5" />
  </svg>
);

/** 操作栏的底色：红 紧急，蓝 可以批准了，橙 要你处理，灰 不需要你 */
function barTone(card: CardModel): string {
  if (card.urgent) return "urgent";
  if (!card.needsYou) return "calm";
  return card.kind === "approval" && card.actions.some((a) => a.primary && !a.disabled) ? "ready" : "";
}

/** 点了马上运行的；别的先出确认框，按钮上带“…” */
const DIRECT: ActionId[] = ["approve", "answer", "allow-write", "needs-plan-change"];

function ActionButton({ a, label, scope, answer = "", onAction }: { a: CardAction; label?: string; scope: ScopeState; answer?: string; onAction: (id: ActionId, text?: string) => void }) {
  const busy = scope.running != null;
  const running = scope.running === a.label;
  const needsText = a.id === "answer" && !answer.trim();
  const why = a.disabled ?? (needsText ? "先写回答" : busy && !running ? `正在${scope.running}` : null);
  const text = label ?? a.label;
  return (
    <button
      className={a.primary ? "btn primary" : "btn"}
      disabled={!!why || busy}
      title={why ?? undefined}
      aria-busy={running || undefined}
      onClick={() => {
        if (a.id === "answer" || a.id === "allow-write") onAction(a.id, answer.trim());
        else onAction(a.id);
      }}
    >
      {running ? `正在${text}……` : DIRECT.includes(a.id) || text.endsWith("…") ? text : `${text}…`}
    </button>
  );
}

interface BarProps {
  id?: string;
  card: CardModel;
  /** 排在内容里的几条路：它们的按钮不在操作栏重复 */
  options?: CardOptions | null;
  scope: ScopeState;
  /** 回答问题时写的回答（写在内容里，按钮在操作栏） */
  answer?: string;
  onAction: (id: ActionId, text?: string) => void;
  onJumpToQuestions?: () => void;
  onRecheck?: () => void;
  onShowReview?: () => void;
  onSettings?: () => void;
  /** 点了“先和 AI 讨论”：打开右栏的讨论 */
  onDiscuss?: () => void;
  /** 有几件事时，点标题滚到它的内容 */
  onJump?: () => void;
}

export function ActionBar({ id, card, options, scope, answer = "", onAction, onJumpToQuestions, onRecheck, onShowReview, onSettings, onDiscuss, onJump }: BarProps) {
  const busy = scope.running != null;
  const buttons = barActions(card, options ?? null);

  return (
    <section className={`action-bar ${barTone(card)}`} id={id} aria-label={card.needsYou ? "现在要你做的事" : "现在不需要你"}>
      <div className="what">
        {card.needsYou ? (
          <>
            <strong>{card.headline}</strong>
            {onJump && (
              <button className="link" onClick={onJump}>
                看内容
              </button>
            )}
          </>
        ) : (
          <>
            <span className="tag plain">现在不需要你</span>
            <span>{card.lines[0]}</span>
          </>
        )}
        <span className="facts">
          {card.checking && <span className="muted">正在运行自动检查……</span>}
          {!card.checking &&
            card.checks &&
            (card.checks.passed ? (
              <span className="check-ok">
                <Check /> {checksLine(card.checks)}
              </span>
            ) : (
              <span className="check-bad">{checksLine(card.checks)}</span>
            ))}
        </span>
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
      </div>
      {(card.discuss || buttons.length > 0) && (
        <div className="actions">
          {card.discuss && (
            <button className="btn" disabled={!!card.discuss.note || !onDiscuss} title={card.discuss.note ? `讨论暂时开不了：${card.discuss.note}` : undefined} onClick={onDiscuss}>
              {card.discuss.label}
            </button>
          )}
          {buttons.map((a) => (
            <ActionButton key={a.id} a={a} scope={scope} answer={answer} onAction={onAction} />
          ))}
        </div>
      )}
    </section>
  );
}

/** 同一件事在命令行里怎么做（引擎给出的命令）。需求的放在右栏的“信息”里，没有右栏的页面放在内容最后 */
export function Commands({ list }: { list: string[] }) {
  if (!list.length) return null;
  return (
    <details className="commands">
      <summary>在命令行里做</summary>
      <ul>
        {list.map((c) => (
          <li key={c}>
            <code>{c}</code>
          </li>
        ))}
      </ul>
    </details>
  );
}

interface BodyProps {
  id?: string;
  card: CardModel;
  /** 同一页有几件事：内容前面写明是哪一件 */
  several?: boolean;
  commands?: string[];
  options?: CardOptions | null;
  onAction?: (id: ActionId, text?: string) => void;
  scope: ScopeState;
  answer?: string;
  onAnswer?: (text: string) => void;
  onDismiss: () => void;
  /** 引擎说这个需求的讨论开着 */
  discussing?: boolean;
  children?: ReactNode;
}

export function TaskBody({ id, card, several, commands, options, onAction, scope, answer = "", onAnswer, onDismiss, discussing, children }: BodyProps) {
  const busy = scope.running != null;
  const lines = card.needsYou ? card.lines : card.lines.slice(1); // 不需要你的第一句已经在操作栏里
  const elsewhere = busy && !card.actions.some((a) => a.label === scope.running);
  const empty =
    !card.quote && !card.details.length && !lines.length && !card.checkFailures.length && !card.discuss?.note && card.kind !== "question" && !discussing && !children && !options && !scope.result && !elsewhere && !commands?.length;
  if (empty) return null;
  return (
    <section className="task" id={id} aria-label={card.headline}>
      {several && card.needsYou && <h2>{card.headline}</h2>}
      {card.quote && <p className="quote">{card.quote}</p>}
      {card.details.length > 0 && (
        <table className="table">
          <colgroup>
            <col style={{ width: 116 }} />
            <col />
          </colgroup>
          <tbody>
            {card.details.map((d, i) => (
              <tr key={i}>
                <th scope="row">{d.label}</th>
                <td style={{ whiteSpace: "pre-wrap" }}>{d.text}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {lines.map((l) => (
        <p key={l} className="small muted">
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
          <textarea rows={3} value={answer} disabled={busy} onChange={(e) => onAnswer?.(e.target.value)} />
          <span className="small muted">回答会带给这个需求的每个角色，它们按你的回答接着做。回答不改任何已批准的文档，也不算批准。</span>
        </label>
      )}
      {options && (
        <section className="block">
          <h3>{options.title}</h3>
          <table className="table">
            <colgroup>
              <col style={{ width: 136 }} />
              <col />
              {options.rows.some((r) => r.action) && <col style={{ width: 136 }} />}
            </colgroup>
            <tbody>
              {options.rows.map((r) => (
                <tr key={r.name}>
                  <th scope="row">{r.name}</th>
                  <td>{r.after}</td>
                  {r.action && (
                    <td className="num">
                      <ActionButton a={r.action} label={r.action.id === "needs-plan-change" ? "提修改请求" : undefined} scope={scope} onAction={(x, t) => onAction?.(x, t)} />
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
      {card.discuss?.note && <p className="small muted">讨论暂时开不了：{card.discuss.note}</p>}
      {discussing && <p className="small tone-warn">讨论开着：批准、退回、回答等要先在右栏结束讨论，否则引擎会拒绝（暂缓、废弃除外）。</p>}
      {children}
      {elsewhere && (
        <p className="small muted" role="status">
          正在{scope.running}……
        </p>
      )}
      {!busy && <ResultBox scope={scope} onDismiss={onDismiss} />}
      {commands && <Commands list={commands} />}
    </section>
  );
}
