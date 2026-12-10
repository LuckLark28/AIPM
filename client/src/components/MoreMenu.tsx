// “更多操作”下拉菜单（画布 More）：不常用的操作收在这里，一行一项，说明和不可点的原因在鼠标提示里。会改变进度的（暂缓、退回、废弃）点了先出确认框。
import { useEffect, useRef, useState } from "react";

export interface MenuItem {
  key: string;
  label: string;
  note: string;
  /** 不可点的原因；null 是可以点 */
  disabled: string | null;
  /** 前面画一条分隔线 */
  divide?: boolean;
  onSelect: () => void;
}

export default function MoreMenu({ items, disabled }: { items: MenuItem[]; disabled?: string | null }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement | null>(null);
  const trigger = useRef<HTMLButtonElement | null>(null);
  const list = useRef<HTMLUListElement | null>(null);
  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => !box.current?.contains(e.target as Node) && setOpen(false);
    const items = () => [...(list.current?.querySelectorAll<HTMLButtonElement>("button:enabled") ?? [])];
    items()[0]?.focus({ preventScroll: true });
    const esc = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        trigger.current?.focus();
      } else if (e.key === "Tab") setOpen(false);
      else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        const all = items();
        const at = all.indexOf(document.activeElement as HTMLButtonElement);
        all[(at + (e.key === "ArrowDown" ? 1 : -1) + all.length) % all.length]?.focus();
      }
    };
    window.addEventListener("mousedown", close);
    window.addEventListener("keydown", esc);
    return () => {
      window.removeEventListener("mousedown", close);
      window.removeEventListener("keydown", esc);
    };
  }, [open]);
  return (
    <div className="more" ref={box}>
      <button ref={trigger} className="btn icon" aria-label="更多操作" aria-haspopup="menu" aria-expanded={open} disabled={!!disabled} title={disabled ?? "更多操作"} onClick={() => setOpen(!open)}>
        <svg aria-hidden="true" width="15" height="4" viewBox="0 0 15 4" fill="currentColor">
          <circle cx="2" cy="2" r="1.4" />
          <circle cx="7.5" cy="2" r="1.4" />
          <circle cx="13" cy="2" r="1.4" />
        </svg>
      </button>
      {open && (
        <ul className="menu" role="menu" ref={list}>
          {items.map((it) => (
            <li key={it.key} role="none">
              {it.divide && <hr />}
              <button
                role="menuitem"
                disabled={!!it.disabled}
                title={it.disabled ?? it.note}
                onClick={() => {
                  setOpen(false);
                  it.onSelect();
                }}
              >
                <span>{it.label}</span>
                {it.disabled && <span className="s ellipsis">{it.disabled}</span>}
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
