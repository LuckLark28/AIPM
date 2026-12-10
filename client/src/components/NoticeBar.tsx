// 主窗口顶上的提示条：标题、几句话、太长的原话折叠、按钮（签名、项目初始化用）。
import type { ReactNode } from "react";

interface Props {
  label: string;
  tone: "info" | "ok" | "warn" | "danger";
  title: string;
  lines: string[];
  more?: string | null;
  children?: ReactNode;
}

export default function NoticeBar({ label, tone, title, lines, more, children }: Props) {
  return (
    <section className={`notice-bar ${tone}`} aria-label={label} role="status">
      <div>
        <p>
          <b>{title}</b>
        </p>
        {lines.map((l, i) => (
          <p key={i} className="small">
            {l}
          </p>
        ))}
        {more && (
          <details>
            <summary className="small">看全部</summary>
            <pre className="plist">{more}</pre>
          </details>
        )}
      </div>
      {children && <div className="row-buttons">{children}</div>}
    </section>
  );
}
