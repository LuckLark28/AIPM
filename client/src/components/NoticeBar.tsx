// 标签栏下面的一行提示（签名、项目初始化、调度器、读取出错）：标题、一行放得下的说明、按钮；放不下的点“展开”看全文。
import { useState, type ReactNode } from "react";

interface Props {
  label: string;
  tone: "info" | "ok" | "warn" | "danger";
  title: string;
  lines: string[];
  more?: string | null;
  children?: ReactNode;
}

const DOT = { info: "ai", ok: "ok", warn: "warn", danger: "bad" };

export default function NoticeBar({ label, tone, title, lines, more, children }: Props) {
  const [open, setOpen] = useState(false);
  const has = lines.length > 0 || !!more;
  return (
    <section className={`strip ${tone}`} aria-label={label} role="status">
      <div className="strip-row">
        <span aria-hidden="true" className={`dot ${DOT[tone]}`} />
        <b className={open ? undefined : "ellipsis"} title={title}>
          {title}
        </b>
        <span className="grow ellipsis muted">{open ? "" : lines.join(" ")}</span>
        {has && (
          <button className="link" aria-expanded={open} onClick={() => setOpen(!open)}>
            {open ? "收起" : "展开"}
          </button>
        )}
        {children}
      </div>
      {open && (
        <div className="strip-more">
          {lines.map((l, i) => (
            <p key={i}>{l}</p>
          ))}
          {more && <pre className="plist">{more}</pre>}
        </div>
      )}
    </section>
  );
}
