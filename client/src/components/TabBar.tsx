// 标签栏（36px，标签是 26px 的圆角块，画布 Tabs）：每个打开的需求一个，开多了一起变窄，左右拖动改变顺序。空着的地方可以拖动窗口，双击放大或还原。
import { useRef, useState, type PointerEvent, type ReactNode } from "react";
import type { EntryTone } from "../model/groups";
import { dragTo, type Span, type Tab } from "../model/tabs";

/** 横着移动超过这么多像素才算拖动，不然是点击 */
const DRAG_START = 5;

/** 按下时记住的：所有标签当时的位置，拖动中按它算 */
interface Press {
  key: string;
  from: number;
  x: number;
  spans: Span[];
}

interface Drag {
  key: string;
  from: number;
  to: number;
  dx: number;
  /** 让位的标签移动多少：被拖的标签的宽度加间距 */
  step: number;
}

interface Props {
  tabs: Tab[];
  active: string | null;
  title: (t: Tab) => string;
  /** 状态点；null 没有（设置这样的页面） */
  tone: (t: Tab) => EntryTone | "ok" | null;
  onActivate: (key: string) => void;
  onClose: (key: string) => void;
  /** 拖动松手：移到第 to 个位置 */
  onMove: (key: string, to: number) => void;
  /** 标签栏最右边的小字（浏览器预览的说明） */
  children?: ReactNode;
}

export default function TabBar({ tabs, active, title, tone, onActivate, onClose, onMove, children }: Props) {
  const bar = useRef<HTMLDivElement>(null);
  const press = useRef<Press | null>(null);
  /** 刚拖过：松手时浏览器还会发一次 click，不当成点击 */
  const dragged = useRef(false);
  const [dragState, setDrag] = useState<Drag | null>(null);
  // 拖到一半标签变了（比如草稿刚变成需求），位置对不上就不再显示拖动
  const drag = dragState && tabs[dragState.from]?.key === dragState.key ? dragState : null;

  // 用指针事件，不用 HTML 的拖放：Tauri 的窗口默认会拦下网页里的拖放
  function down(e: PointerEvent<HTMLButtonElement>, key: string, from: number) {
    dragged.current = false;
    if (e.button !== 0 || e.ctrlKey || !bar.current) return;
    const spans = [...bar.current.querySelectorAll(".tab")].map((el) => el.getBoundingClientRect()).map(({ left, right }) => ({ left, right }));
    press.current = { key, from, x: e.clientX, spans };
    e.currentTarget.setPointerCapture(e.pointerId);
  }

  function move(e: PointerEvent) {
    const p = press.current;
    if (!p || p.spans.length < 2) return;
    const dx = e.clientX - p.x;
    if (!dragged.current && Math.abs(dx) < DRAG_START) return;
    dragged.current = true;
    const me = p.spans[p.from];
    const gap = p.spans[1].left - p.spans[0].right;
    setDrag({ key: p.key, from: p.from, step: me.right - me.left + gap, ...dragTo(p.spans, p.from, dx) });
  }

  function end(drop: boolean) {
    press.current = null;
    if (drop && drag) onMove(drag.key, drag.to);
    setDrag(null);
  }

  function shift(i: number): number {
    if (!drag) return 0;
    if (i === drag.from) return drag.dx;
    if (i > drag.from && i <= drag.to) return -drag.step;
    if (i < drag.from && i >= drag.to) return drag.step;
    return 0;
  }

  return (
    <div ref={bar} className={drag ? "tabs sorting" : "tabs"} role="group" aria-label="打开的页面" data-tauri-drag-region>
      {tabs.map((t, i) => {
        const name = title(t);
        const dot = tone(t);
        return (
          <div
            key={t.key}
            className={`tab ${t.key === active ? "active" : ""} ${drag?.key === t.key ? "dragging" : ""}`}
            style={drag ? { transform: `translateX(${shift(i)}px)` } : undefined}
            ref={(el) => {
              if (el && !drag && t.key === active) el.scrollIntoView({ block: "nearest", inline: "nearest" });
            }}
            onAuxClick={(e) => e.button === 1 && onClose(t.key)}
          >
            <button
              className="label"
              aria-current={t.key === active ? "page" : undefined}
              // 键盘触发的 click 的 detail 是 0，不受刚拖过的影响
              onClick={(e) => (e.detail === 0 || !dragged.current) && onActivate(t.key)}
              onPointerDown={(e) => down(e, t.key, i)}
              onPointerMove={move}
              onPointerUp={() => end(true)}
              onPointerCancel={() => end(false)}
              title={name}
            >
              {dot && <span aria-hidden="true" className={`dot ${dot}`} />}
              <span className="ellipsis">{name}</span>
            </button>
            <button className="close" aria-label={`关闭“${name}”`} title="关闭" onClick={() => onClose(t.key)}>
              ×
            </button>
          </div>
        );
      })}
      <div className="tabs-rest" data-tauri-drag-region="deep">
        {children}
      </div>
    </div>
  );
}
