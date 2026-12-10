// 阶段进度条（2026-12-09 定）：做完的阶段可以点，切到那一阶段的文档回看；点当前阶段回来；没开始的不能点。
import type { StageItem } from "../model/stages";

const Check = () => (
  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
    <path d="M3 8.5l3.2 3.2L13 5" />
  </svg>
);

export default function StageBar({ items, reviewing, onClick }: { items: StageItem[]; reviewing: string | null; onClick: (stage: string) => void }) {
  return (
    <ol className="stages" aria-label="阶段">
      {items.map((s, i) => {
        const viewing = reviewing === s.stage;
        let cls = `stage ${s.status}`;
        if (viewing) cls += " viewing";
        if (s.status === "current" && reviewing) cls += " not-viewing";
        const label =
          s.status === "current" ? `${s.label} · ${s.note}` : viewing ? `${s.label} · 回看中` : s.label;
        const title =
          s.status === "done"
            ? s.clickable
              ? `回看${s.label}的文档，只读`
              : "这一阶段没有可回看的文档"
            : s.status === "current"
              ? reviewing
                ? "回到现在的阶段"
                : undefined
              : "还没开始";
        return (
          <li key={s.stage} style={{ display: "contents" }}>
            {i > 0 && <span aria-hidden="true" className="sep" />}
            <button
              className={cls}
              disabled={!s.clickable}
              aria-current={s.status === "current" ? "step" : viewing ? "page" : undefined}
              title={title}
              onClick={() => onClick(s.stage)}
            >
              {s.status === "done" && <Check />}
              {label}
            </button>
          </li>
        );
      })}
    </ol>
  );
}
