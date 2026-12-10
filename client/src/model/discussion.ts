// 讨论窗格里显示什么：把 aipm discuss 的输出（02-engine.md 30.3）一行一行地变成对话气泡和说明。纯函数，有测试。
// 引擎的原话（拒绝的理由、出错的说明）原样显示，客户端不自己判断能不能讨论。
import type { DiscussEvent, DiscussLine } from "../engine/types";

export interface ChatEntry {
  key: string;
  /** you：人说的话；ai：AI 的回答；tool：AI 在用工具；note：说明（开始、一轮的花费、结束）；error：引擎的出错和拒绝 */
  who: "you" | "ai" | "tool" | "note" | "error";
  text: string;
  at?: string;
  messageId?: string;
  /** 人说的话还没被引擎收下 */
  pending?: boolean;
}

export interface DiscussionState {
  /** none：没开；starting：正在开；open：开着；closing：请它结束了；closed：结束了；refused：引擎拒绝了 */
  status: "none" | "starting" | "open" | "closing" | "closed" | "refused";
  token: string | null;
  opened: DiscussLine | null;
  /** 进行中的那一轮（消息的编号） */
  running: string | null;
  /** 排着队、还没开始的消息 */
  queued: string[];
  entries: ChatEntry[];
  /** 这次讨论已花的钱（各轮记的账加起来） */
  spentUsd: number;
  /** 讨论结束、被拒绝时的说明 */
  endedText: string | null;
}

export const EMPTY: DiscussionState = {
  status: "none",
  token: null,
  opened: null,
  running: null,
  queued: [],
  entries: [],
  spentUsd: 0,
  endedText: null,
};

let seq = 0;
const nextKey = () => `e${++seq}`;

function push(s: DiscussionState, e: Omit<ChatEntry, "key">): DiscussionState {
  return { ...s, entries: [...s.entries, { key: nextKey(), ...e }] };
}

export function money(usd: number | null | undefined): string {
  if (usd == null || !Number.isFinite(usd)) return "—";
  return `${usd < 0.1 ? usd.toFixed(3) : usd.toFixed(2)} 美元`;
}

const ROLE: Record<string, string> = {
  planner: "需求",
  designer: "功能方案",
  architect: "技术方案",
  releaser: "发布",
  dev: "开发",
  test: "测试",
  e2e: "端到端测试",
  reviewer: "审查",
};

export function roleName(role: string | null | undefined): string {
  return role ? `${ROLE[role] ?? role}的 AI（${role}）` : "AI";
}

const ISOLATION: Record<string, string> = {
  unisolated: "没有隔离（isolation.mode 是 warn，隔离用不上）",
  legacy: "没有隔离（aipm.yaml 没有 isolation 这一节）",
  refused: "隔离用不上，会话不会运行（isolation.mode 是 required）",
};

/** 开始时的一句话。 */
export function openedText(o: DiscussLine): string {
  const parts = [`讨论开始：${roleName(o.role)}`];
  if (o.read_only) parts.push("只读，AI 只能看、解释、建议");
  parts.push(o.resumed ? "接着上次的会话，AI 记得之前聊过的" : "新的会话");
  if (o.cache_ttl) parts.push(`缓存保留 ${o.cache_ttl === "1h" ? "1 小时" : o.cache_ttl}`);
  if (o.limit_usd != null) parts.push(`已花 ${money(o.spent_usd)}，上限 ${money(o.limit_usd)}`);
  const iso = ISOLATION[String(o.isolation ?? "")];
  if (iso) parts.push(iso);
  return parts.join(" · ");
}

function tokens(n: number | null | undefined): string {
  return n == null ? "—" : n >= 10_000 ? `${(n / 1000).toFixed(0)}k` : n.toLocaleString("en-US");
}

/** 一轮结束时的一句话：用时、花费、缓存。 */
export function turnText(t: DiscussLine): string {
  const parts: string[] = [];
  if (t.interrupted) parts.push("这一轮停下了");
  else if (t.timed_out) parts.push("这一轮超时，被打断了");
  else if (t.ok === false) parts.push(`这一轮出错了${t.exit != null ? `（退出码 ${t.exit}）` : ""}`);
  if (t.seconds != null) parts.push(`${t.seconds} 秒`);
  if (t.cost_usd != null) parts.push(money(t.cost_usd));
  else if (t.cost_assumed_usd != null) parts.push(`费用读不出，按 ${money(t.cost_assumed_usd)}记账${t.usage_problem ? `（${t.usage_problem}）` : ""}`);
  const c = t.cache;
  if (c && typeof c === "object" && c.first) {
    parts.push(`缓存：第一次请求读 ${tokens(c.first.read)}、写 ${tokens(c.first.write)}${c.ttl_observed ? `，保留 ${c.ttl_observed}` : ""}`);
  }
  return parts.join(" · ");
}

const CLOSED: Record<string, string> = {
  end: "讨论已结束",
  eof: "讨论已结束",
  idle: "太久没说话，讨论自动结束了",
  expired: "讨论的时限到了，自动结束了",
  no_longer_allowed: "这个阶段现在不能讨论了，讨论结束",
  over_budget: "费用到了上限，讨论结束",
  error: "出错了，讨论结束",
};

export function closedText(line: DiscussLine): string {
  const why = CLOSED[String(line.reason)] ?? `讨论结束（${line.reason}）`;
  return line.cost_usd != null ? `${why}，这次讨论共花 ${money(line.cost_usd)}` : why;
}

/** 工具调用：用了哪个工具、对哪个文件。 */
function toolText(line: DiscussLine): string {
  const blocks: any[] = line.data?.message?.content ?? [];
  const uses = blocks.filter((b) => b?.type === "tool_use");
  if (!uses.length) return `AI 在用 ${line.text ?? "工具"}`;
  return uses
    .map((b) => {
      const input = b.input ?? {};
      const target = input.file_path ?? input.path ?? input.pattern ?? input.command ?? "";
      const short = String(target).split("/").pop() || String(target);
      return `AI 在用 ${b.name}${short ? `：${short.length > 80 ? `${short.slice(0, 80)}…` : short}` : ""}`;
    })
    .join("\n");
}

/** 引擎输出的一行。 */
export function reduceLine(s: DiscussionState, line: DiscussLine): DiscussionState {
  switch (line.type) {
    case "opened":
      return push({ ...s, status: s.status === "closing" ? "closing" : "open", opened: line, endedText: null }, { who: "note", text: openedText(line), at: line.at });
    case "allowed":
    case "pong":
      return s;
    case "refused":
      return push({ ...s, status: "refused", running: null, queued: [], endedText: String(line.reason ?? "引擎拒绝了") }, { who: "error", text: `讨论开不了：${line.reason ?? ""}`, at: line.at });
    case "accepted": {
      const id = String(line.message_id ?? "");
      const entries = s.entries.map((e) => (e.who === "you" && e.messageId === id ? { ...e, pending: false } : e));
      // 引擎在这一轮开始时（排在前面的那一轮结束之后）发 accepted
      return { ...s, entries, running: id, queued: s.queued.filter((q) => q !== id) };
    }
    case "output": {
      const id = line.message_id ? String(line.message_id) : undefined;
      const running = id ?? s.running;
      const next = { ...s, running, queued: s.queued.filter((q) => q !== running) };
      if (line.kind === "text" && line.text) {
        const last = next.entries[next.entries.length - 1];
        if (last && last.who === "ai" && last.messageId === id && last.at === "delta") {
          // 前面是一段一段到的（stream_event）：整段到了，换成整段
          return { ...next, entries: [...next.entries.slice(0, -1), { ...last, text: String(line.text), at: line.at }] };
        }
        return push(next, { who: "ai", text: String(line.text), at: line.at, messageId: id });
      }
      if (line.kind === "delta" && line.text) {
        const last = next.entries[next.entries.length - 1];
        if (last && last.who === "ai" && last.messageId === id && last.at === "delta") {
          return { ...next, entries: [...next.entries.slice(0, -1), { ...last, text: last.text + String(line.text) }] };
        }
        return push(next, { who: "ai", text: String(line.text), at: "delta", messageId: id });
      }
      if (line.kind === "tool") return push(next, { who: "tool", text: toolText(line), at: line.at, messageId: id });
      return next; // system、tool_result、result（和最后一段回答重复）、raw 不显示
    }
    case "turn_done": {
      const charged = Number(line.charged_usd ?? line.cost_usd ?? 0);
      const done = { ...s, running: null, spentUsd: s.spentUsd + (Number.isFinite(charged) ? charged : 0) };
      return push(done, { who: line.ok === false && !line.interrupted ? "error" : "note", text: turnText(line), at: line.at, messageId: line.message_id });
    }
    case "error": {
      const id = line.message_id ? String(line.message_id) : undefined;
      const entries = id ? s.entries.map((e) => (e.who === "you" && e.messageId === id ? { ...e, pending: false } : e)) : s.entries;
      return push({ ...s, entries, queued: id ? s.queued.filter((q) => q !== id) : s.queued }, { who: "error", text: String(line.error ?? "出错了"), at: line.at });
    }
    case "closed": {
      const text = closedText(line);
      return push({ ...s, status: "closed", running: null, queued: [], endedText: text }, { who: "note", text, at: line.at });
    }
    default:
      return s;
  }
}

/** 命令层转来的一个事件（一行、不是 JSON 的一行、进程结束）。 */
export function reduceEvent(s: DiscussionState, ev: DiscussEvent): DiscussionState {
  if (ev.kind === "line") return reduceLine(s, ev.line);
  if (ev.kind === "raw") return ev.text.trim() ? push(s, { who: "note", text: ev.text }) : s;
  // 进程结束了
  let next: DiscussionState = { ...s, token: null, running: null, queued: [] };
  if (s.status === "closed" || s.status === "refused") return next;
  const pending = next.entries.map((e) => (e.pending ? { ...e, pending: false } : e));
  next = { ...next, entries: pending, status: "closed" };
  const why =
    ev.reason === "timeout"
      ? "引擎很久没有输出，客户端结束了这次讨论"
      : ev.reason === "killed"
        ? "引擎没有按时收尾，客户端结束了它的进程"
        : `讨论的进程退出了${ev.exit_code != null ? `（退出码 ${ev.exit_code}）` : ""}`;
  const said = engineWords(ev.stderr);
  return push({ ...next, endedText: said || why }, { who: "error", text: said ? `${why}：${said}` : why });
}

/** 标准错误里引擎的原话（从第一个“错误：”开始）。 */
export function engineWords(stderr: string): string {
  const t = (stderr ?? "").trim();
  const at = t.indexOf("错误：");
  return at >= 0 ? t.slice(at + 3).replace(/\n错误：/g, "\n").trim() : t;
}

/** 人说了一句（引擎收下之前先显示出来）。 */
export function addOwn(s: DiscussionState, id: string, text: string): DiscussionState {
  const busy = s.running != null || s.queued.length > 0;
  return push({ ...s, queued: busy || s.status !== "open" ? [...s.queued, id] : s.queued }, { who: "you", text, messageId: id, pending: true, at: new Date().toISOString() });
}

/** 引擎的讨论记录（.aipm/agents/discussions/<对象>.jsonl）→ 之前说过的话。最后一次讨论要是还开着，状态留给接上的那一次。 */
export function fromHistory(records: (DiscussLine & { dir?: string; line?: string })[]): DiscussionState {
  let s: DiscussionState = { ...EMPTY };
  for (const r of records) {
    if (r.dir === "in") {
      let msg: any = null;
      try {
        msg = JSON.parse(String(r.line ?? ""));
      } catch {
        continue;
      }
      if (msg?.type === "message" && typeof msg.text === "string") {
        s = push(s, { who: "you", text: msg.text, messageId: msg.id, at: r.at });
      }
      continue;
    }
    if (r.dir === "out") s = reduceLine(s, r);
  }
  // 记录里的是过去的：不算开着，也没有进行中的一轮
  return { ...s, status: "none", token: null, running: null, queued: [], opened: null, spentUsd: 0, endedText: null };
}

/** 发给 AI 的第一条消息：上传的已有需求文档，请它整理成 intent.md。 */
export function uploadMessage(name: string, text: string, words: string): string {
  const ask = words.trim();
  return [
    `这是一份已经讨论过的需求文档（${name}），请把它整理成这份草稿的 intent.md（和 trace.yaml 的成功标准），照模板的小节和标识写。`,
    "原文里没有的内容不要编，缺的必答项写进“待定问题”问我；你对通道的建议直接告诉我。",
    ...(ask ? ["", `我补充一句：${ask}`] : []),
    "",
    "----- 原文开始 -----",
    text.trim(),
    "----- 原文结束 -----",
  ].join("\n");
}

/** 讨论开着吗（能发消息）。 */
export function isLive(s: DiscussionState): boolean {
  return s.status === "open" || s.status === "starting";
}
