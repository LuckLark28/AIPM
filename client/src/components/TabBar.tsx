// 标签栏（36px，标签是 26px 的圆角块，画布 Tabs）：每个打开的需求一个，开多了一起变窄。空着的地方可以拖动窗口，双击放大或还原。
import type { ReactNode } from "react";
import type { EntryTone } from "../model/groups";
import type { Tab } from "../model/tabs";

interface Props {
  tabs: Tab[];
  active: string | null;
  title: (t: Tab) => string;
  /** 状态点；null 没有（设置这样的页面） */
  tone: (t: Tab) => EntryTone | "ok" | null;
  onActivate: (key: string) => void;
  onClose: (key: string) => void;
  /** 标签栏最右边的小字（浏览器预览的说明） */
  children?: ReactNode;
}

export default function TabBar({ tabs, active, title, tone, onActivate, onClose, children }: Props) {
  return (
    <div className="tabs" role="group" aria-label="打开的页面" data-tauri-drag-region>
      {tabs.map((t) => {
        const name = title(t);
        const dot = tone(t);
        return (
          <div
            key={t.key}
            className={`tab ${t.key === active ? "active" : ""}`}
            ref={(el) => {
              if (el && t.key === active) el.scrollIntoView({ block: "nearest", inline: "nearest" });
            }}
            onAuxClick={(e) => e.button === 1 && onClose(t.key)}
          >
            <button className="label" aria-current={t.key === active ? "page" : undefined} onClick={() => onActivate(t.key)} title={name}>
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
