// 每一页顶上的标题行（36px）：标题、通道标签、一行说明、这一页自己的按钮、显示或隐藏右栏。按钮以外的地方（包括标题文字）可以拖动窗口，双击放大或还原（macOS 的融合式标题栏）。
import { createContext, useContext, type ReactNode } from "react";
import { key } from "../platform";

export interface AsideControl {
  /** 这一页有没有右栏（需求、草稿、新需求建议有） */
  available: boolean;
  open: boolean;
  toggle: () => void;
}

export const AsideContext = createContext<AsideControl>({ available: false, open: false, toggle: () => undefined });

export function Lane({ lane }: { lane: string | null | undefined }) {
  return lane ? (
    <span className={`lane ${lane}`} title={`通道 ${lane}`}>
      {lane}
    </span>
  ) : null;
}

interface Props {
  title: string;
  lane?: string | null;
  meta?: ReactNode;
  /** 说明的全文（放不下时看鼠标提示） */
  metaTitle?: string;
  /** 下面没有阶段条时自己画一条线 */
  ruled?: boolean;
  /** 紧跟标题的控件（总览的筛选） */
  lead?: ReactNode;
  children?: ReactNode;
}

export default function PageHead({ title, lane, meta, metaTitle, ruled, lead, children }: Props) {
  const aside = useContext(AsideContext);
  return (
    <header className={ruled ? "page-head ruled" : "page-head"} data-tauri-drag-region="deep">
      <h1 className="ellipsis" title={title}>
        {title}
      </h1>
      <Lane lane={lane} />
      {lead}
      <span className="meta ellipsis" title={metaTitle}>
        {meta}
      </span>
      <div className="head-tools" data-tauri-drag-region="false">
        {children}
        {aside.available && (
          <button className="btn icon" aria-label="显示或隐藏右栏" title={`右栏 ${key("0", true)}`} aria-pressed={aside.open} onClick={aside.toggle}>
            <svg aria-hidden="true" width="16" height="13" viewBox="0 0 16 13" fill="none" stroke="currentColor" strokeWidth="1.3">
              <rect x="1" y="1" width="14" height="11" rx="2" />
              <path d="M10.5 1v11" />
            </svg>
          </button>
        )}
      </div>
    </header>
  );
}
