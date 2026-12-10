// 打开项目页的卡片：首字图标、颜色、待办数、上次打开的时间
import { EngineFailure } from "../engine/api";
import type { Inbox } from "../engine/types";

export interface ProjectNow {
  text: string;
  tone: "warn" | "muted" | "danger";
  /** 读不了：图标变灰 */
  off: boolean;
}

export const READING: ProjectNow = { text: "正在读取……", tone: "muted", off: false };

export function projectNow(inbox: Inbox): ProjectNow {
  const n = inbox.items.length;
  return n ? { text: `${n} 件事等你处理`, tone: "warn", off: false } : { text: "现在没有事等你", tone: "muted", off: false };
}

/** 只有命令层明确说目录不存在时才写“找不到”，别的原因一律“打不开”。 */
export function projectFailed(e: unknown): ProjectNow {
  const missing = e instanceof EngineFailure && e.error.kind === "missing_project";
  return { text: missing ? "找不到这个目录" : "打不开", tone: "danger", off: true };
}

// 白字在上面都看得清；不用橙色（等你处理）和红色（出错）
export const TILES = ["#3a6fd8", "#7a55b8", "#2b7d6b", "#5f6672", "#22748f", "#4c7a2f", "#9a4488", "#4f5bb0"];

/** 同一个路径每次都是同一个颜色。 */
export function tileColor(path: string): string {
  let h = 0;
  for (const c of path) h = (h * 31 + c.codePointAt(0)!) >>> 0;
  return TILES[h % TILES.length];
}

export function tileLetter(name: string): string {
  const first = [...name].find((c) => /[\p{L}\p{N}]/u.test(c)) ?? [...name][0] ?? "?";
  return first.toUpperCase();
}

/** 上次打开（opened_at 是秒）：“刚刚”“10 分钟前”“3 小时前”“昨天”“12 月 3 日”，不是今年的带年份。没有记录是空。 */
export function openedAgo(openedAt: number, now: Date): string {
  if (!openedAt) return "";
  const d = new Date(openedAt * 1000);
  const day = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const days = Math.round((day(now) - day(d)) / 86_400_000);
  if (days <= 0) {
    const minutes = Math.floor((now.getTime() - d.getTime()) / 60_000);
    return minutes < 1 ? "刚刚" : minutes < 60 ? `${minutes} 分钟前` : `${Math.floor(minutes / 60)} 小时前`;
  }
  if (days === 1) return "昨天";
  return `${d.getFullYear() === now.getFullYear() ? "" : `${d.getFullYear()} 年 `}${d.getMonth() + 1} 月 ${d.getDate()} 日`;
}
