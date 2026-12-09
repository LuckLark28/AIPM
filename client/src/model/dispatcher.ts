// 调度器是否在运行（docs/design/03-workbench.md 第 7 节）。数据只来自 aipm inbox --json 的 dispatcher，客户端不读调度锁。
//
// 设计里“在运行”要两件事都满足：定时任务装着而且启用着；现在有一次调度在跑，或者最近一次调度结束不超过 3 分钟。
// 第一件要客户端向系统查询定时任务，接入项目（下一批）时才装定时任务，这一批不查，只看第二件。
import type { Dispatcher } from "../engine/types";
import { duration, parseTime, clock } from "./time";

export type Tone = "ok" | "warn" | "off";

export interface DispatcherView {
  tone: Tone;
  text: string;
  detail: string | null;
}

export const RECENT_SECONDS = 3 * 60; // 三个定时任务的间隔
export const STUCK_SECONDS = 60 * 60; // 单次会话时限的两倍（起步值）

export function dispatcherView(d: Dispatcher | null | undefined, nowIso: string): DispatcherView {
  const now = parseTime(nowIso) ?? Date.now();
  if (!d) return { tone: "off", text: "调度器状态未知", detail: null };
  if (d.running) {
    const started = parseTime(d.current?.started_at);
    const ran = started == null ? null : (now - started) / 1000;
    if (ran != null && ran > STUCK_SECONDS)
      return {
        tone: "warn",
        text: `一次调度已经运行了 ${duration(ran)}，可能卡住了`,
        detail: `进程 ${d.current?.pid ?? "?"}，开始于 ${clock(d.current?.started_at)}。要不要结束它由你决定，锁随进程结束自动释放`,
      };
    return { tone: "ok", text: "AI 正在工作", detail: started ? `这次调度开始于 ${clock(d.current?.started_at)}` : null };
  }
  const last = d.last;
  const ended = parseTime(last?.ended_at);
  if (last && ended != null && (now - ended) / 1000 <= RECENT_SECONDS) {
    const fails = last.consecutive_failures ?? 0;
    if (last.ok === false || fails > 0)
      return {
        tone: "warn",
        text: fails > 1 ? `调度器在跑，但最近 ${fails} 次都出错` : "调度器在跑，但最近一次出错",
        detail: last.error ?? null,
      };
    return { tone: "ok", text: "调度器在运行", detail: `最近一次调度结束于 ${clock(last.ended_at)}` };
  }
  return {
    tone: "off",
    text: "调度器没有在运行",
    detail: ended != null ? `AI 不会自己往前走。最近一次调度结束于 ${clock(last?.ended_at)}` : "AI 不会自己往前走。还没有调度记录",
  };
}
