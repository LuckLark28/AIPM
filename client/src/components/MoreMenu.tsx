// “更多操作”菜单（画布“更多操作和确认框”）：不常用的操作收在这里。会改变进度的（暂缓、退回、废弃）点了先出确认框。
import { useEffect, useRef, useState } from "react";
import { NEXT_BATCH } from "../model/labels";

export interface MenuItem {
  key: string;
  label: string;
  note: string;
  /** 不可点的原因；null 是可以点 */
  disabled: string | null;
  danger?: boolean;
  onSelect: () => void;
}

export function laterItem(key: string, label: string, note: string): MenuItem {
  return { key, label, note, disabled: NEXT_BATCH, onSelect: () => undefined };
}

export default function MoreMenu({ items, disabled }: { items: MenuItem[]; disabled?: string | null }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => !box.current?.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    window.addEventListener("mousedown", close);
    window.addEventListener("keydown", esc);
    return () => {
      window.removeEventListener("mousedown", close);
      window.removeEventListener("keydown", esc);
    };
  }, [open]);
  return (
    <div className="more" ref={box}>
      <button className="btn" aria-haspopup="menu" aria-expanded={open} disabled={!!disabled} title={disabled ?? undefined} onClick={() => setOpen(!open)}>
        更多操作
      </button>
      {open && (
        <ul className="menu" role="menu">
          {items.map((it) => (
            <li key={it.key} role="none">
              <button
                role="menuitem"
                className={it.danger ? "danger" : undefined}
                disabled={!!it.disabled}
                title={it.disabled ?? undefined}
                onClick={() => {
                  setOpen(false);
                  it.onSelect();
                }}
              >
                <span className="t">{it.label}</span>
                <span className="s">{it.disabled && it.disabled !== NEXT_BATCH ? it.disabled : it.note}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
