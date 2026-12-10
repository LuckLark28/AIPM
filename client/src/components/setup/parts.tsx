// 设置页、令牌页、提示条共用的小块：一次操作的结果、确认框、一行检查结果。
import { useEffect, useRef, type ReactNode } from "react";
import type { ScopeState } from "../../hooks/useActions";
import type { Tone } from "../../model/setup";

export function ResultBox({ scope, onDismiss }: { scope: ScopeState; onDismiss: () => void }) {
  if (scope.running) return <p className="small muted" role="status">正在{scope.running}……</p>;
  if (!scope.result) return null;
  return (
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
  );
}

export function ErrorLine({ text }: { text: string | null | undefined }) {
  return text ? <div className="error-box">{text}</div> : null;
}

const Mark = ({ tone }: { tone: Tone }) =>
  tone === "ok" ? (
    <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
      <path d="M3 8.5l3.2 3.2L13 5" />
    </svg>
  ) : (
    <span aria-hidden="true" className={`dot ${tone === "danger" ? "bad" : tone === "warn" ? "warn" : ""}`} />
  );

export function CheckRow({ tone, text, detail, children }: { tone: Tone; text: string; detail?: string | null; children?: ReactNode }) {
  return (
    <div className="check-row">
      <span className={`check-text tone-${tone}`}>
        <Mark tone={tone} />
        {text}
      </span>
      {detail && <span className="small muted">{detail}</span>}
      {children}
    </div>
  );
}

/** 设置页的一行：左边标题和说明，右边控件；展开编辑、结果这些放在下面一整行。 */
export function SettingRow({ title, desc, warn, control, children }: { title: ReactNode; desc?: ReactNode; warn?: ReactNode; control?: ReactNode; children?: ReactNode }) {
  return (
    <div className="set-row">
      <div className="set-main">
        <div className="set-text">
          <h3>{title}</h3>
          {desc && <p>{desc}</p>}
          {warn && <p className="tone-warn">{warn}</p>}
        </div>
        {control && <div className="set-control">{control}</div>}
      </div>
      {children}
    </div>
  );
}

/** 右边的状态：几个字，颜色和检查结果一样 */
export const Status = ({ tone, children }: { tone: Tone; children: ReactNode }) => (
  <span className={`set-status tone-${tone}`}>
    {tone === "ok" ? "✓ " : ""}
    {children}
  </span>
);

/** 确认框：标题、说明、内容；Esc 或“取消”关掉。 */
export function Confirm({ title, lines, confirm, danger, busy, onConfirm, onCancel, children }: {
  title: string;
  lines: string[];
  confirm: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
  children?: ReactNode;
}) {
  const cancel = useRef(onCancel);
  cancel.current = onCancel;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && cancel.current();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  return (
    <div className="overlay" onMouseDown={(e) => e.target === e.currentTarget && onCancel()}>
      <div className="dialog wide" role="dialog" aria-modal="true" aria-labelledby="confirm-title">
        <h2 id="confirm-title">{title}</h2>
        {lines.map((l) => (
          <p key={l} className="small muted">
            {l}
          </p>
        ))}
        {children}
        <div className="dialog-actions">
          <button className="btn" onClick={onCancel}>
            取消
          </button>
          <button className={danger ? "btn primary danger" : "btn primary"} disabled={busy} onClick={onConfirm}>
            {confirm}
          </button>
        </div>
      </div>
    </div>
  );
}
