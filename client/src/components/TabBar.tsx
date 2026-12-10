import type { Tab } from "../model/tabs";

export default function TabBar({ tabs, active, title, onActivate, onClose }: { tabs: Tab[]; active: string | null; title: (t: Tab) => string; onActivate: (key: string) => void; onClose: (key: string) => void }) {
  if (!tabs.length) return null;
  return (
    <div className="tabs" role="tablist" aria-label="打开的页面">
      {tabs.map((t) => {
        const name = title(t);
        return (
          <div key={t.key} className={`tab ${t.key === active ? "active" : ""}`}>
            <button className="label" role="tab" aria-selected={t.key === active} onClick={() => onActivate(t.key)} title={name}>
              {name}
            </button>
            <button className="close" aria-label={`关闭“${name}”`} onClick={() => onClose(t.key)}>
              ×
            </button>
          </div>
        );
      })}
    </div>
  );
}
