// 确认框（画布“更多操作和确认框”）：会改变进度的操作再确认一次。理由框、单选、确认按钮；Esc 或“取消”关掉。
import { useEffect, useRef, useState } from "react";
import type { DialogSpec } from "../model/actions";

interface Props {
  spec: DialogSpec;
  /** 填好的内容 → 命令的参数；null 时确认按钮不可点。list 是第二个文字框（一行一条） */
  toArgs: (text: string, choice: string | null, list: string) => string[] | null;
  onConfirm: (args: string[]) => void;
  onCancel: () => void;
}

export default function Dialog({ spec, toArgs, onConfirm, onCancel }: Props) {
  const [text, setText] = useState("");
  const [choice, setChoice] = useState<string | null>(spec.choices?.length === 1 ? spec.choices[0].value : null);
  const [list, setList] = useState("");
  const first = useRef<HTMLTextAreaElement | null>(null);
  const args = toArgs(text, choice, list);

  const cancel = useRef(onCancel);
  cancel.current = onCancel;
  useEffect(() => {
    first.current?.focus();
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && cancel.current();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  return (
    <div className="overlay" onMouseDown={(e) => e.target === e.currentTarget && onCancel()}>
      <div className={spec.facts ? "dialog wide" : "dialog"} role="dialog" aria-modal="true" aria-labelledby="dialog-title">
        <h2 id="dialog-title">{spec.title}</h2>
        {spec.facts && (
          <dl className="release-facts">
            {spec.facts.map((f) => (
              <div key={f.label}>
                <dt>{f.label}</dt>
                <dd>{f.code ? <code>{f.text}</code> : f.text}</dd>
              </div>
            ))}
          </dl>
        )}
        {spec.choices && (
          <fieldset className="choices">
            <legend className="sr-only">选一个</legend>
            {spec.choices.length === 0 && <p className="small muted">这条通道在现在的阶段之前没有可以退回的阶段。</p>}
            {spec.choices.map((c) => (
              <label key={c.value} className={choice === c.value ? "choice on" : "choice"}>
                <input type="radio" name="dialog-choice" value={c.value} checked={choice === c.value} onChange={() => setChoice(c.value)} />
                {c.label}
              </label>
            ))}
          </fieldset>
        )}
        {spec.field && (
          <label className="field">
            <span className="small">{spec.field.label}</span>
            <textarea ref={first} rows={3} value={text} placeholder={spec.field.placeholder} onChange={(e) => setText(e.target.value)} />
          </label>
        )}
        {spec.list && (
          <label className="field">
            <span className="small">{spec.list.label}</span>
            <textarea rows={2} value={list} onChange={(e) => setList(e.target.value)} />
          </label>
        )}
        {spec.lines.map((l) => (
          <p key={l} className="small muted">
            {l}
          </p>
        ))}
        <div className="dialog-actions">
          <button className="btn" onClick={onCancel}>
            取消
          </button>
          <button className={spec.danger ? "btn primary danger" : "btn primary"} disabled={!args} onClick={() => args && onConfirm(args)}>
            {spec.confirm}
          </button>
        </div>
      </div>
    </div>
  );
}
