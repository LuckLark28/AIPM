// “现在要你做的事”（docs/design/03-workbench.md 第 2 节、3.2、第 7 节）。这一批只读：按钮都显示出来但不可点。
import { checksLine, type CardModel } from "../model/card";
import { NEXT_BATCH } from "../model/labels";

export default function ActionCard({ card, commands }: { card: CardModel; commands?: string[] }) {
  const cls = card.urgent ? "card urgent" : card.needsYou ? "card" : "card calm";
  const main = card.actions[card.actions.length - 1];
  const rest = card.actions.slice(0, -1);
  return (
    <section className={cls} aria-label="现在要你做的事">
      <span className="eyebrow">{card.needsYou ? "现在要你做的事" : "现在不需要你"}</span>
      {card.needsYou && <h2>{card.headline}</h2>}
      {card.quote && <p className="quote">{card.quote}</p>}
      {card.lines.map((l) => (
        <p key={l} className={card.needsYou ? "small" : undefined}>
          {l}
        </p>
      ))}
      {(card.checks || card.actions.length > 0 || card.discuss) && (
        <div className="row">
          <div className="facts">
            {card.checks &&
              (card.checks.passed ? (
                <span className="check-ok">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="#1A7F47" strokeWidth="2" aria-hidden="true">
                    <path d="M3 8.5l3.2 3.2L13 5" />
                  </svg>
                  {checksLine(card.checks)}
                </span>
              ) : (
                <span className="check-bad">{checksLine(card.checks)}</span>
              ))}
            {card.discuss?.note && <span className="muted">讨论暂时开不了：{card.discuss.note}</span>}
          </div>
          <div className="actions">
            {card.discuss && (
              <button className="btn" disabled title={NEXT_BATCH}>
                {card.discuss.label}
              </button>
            )}
            {rest.map((a) => (
              <button key={a} className="btn" disabled title={NEXT_BATCH}>
                {a}
              </button>
            ))}
            {main && (
              <button className="btn primary" disabled title={NEXT_BATCH}>
                {main}
              </button>
            )}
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
