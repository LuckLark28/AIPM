// 中栏顶上“现在要你做的事”的卡片。要不要人、要人做什么，只看 aipm inbox --json 里属于这个变更的事项（引擎已经判断过）；
// 没有事项时写明“现在不需要你”，再按 status 说一句现在在干什么。
import type { ChangeStatus, HistoryEvent, InboxItem } from "../engine/types";
import { itemActions, itemSubtitle, stageName, STAGE_DOING } from "./labels";
import { clock } from "./time";

export interface Checks {
  passed: boolean;
  failed: string[];
  at: string;
}

export interface CardModel {
  needsYou: boolean;
  headline: string;
  lines: string[];
  /** 原话：上报的问题、暂停的原因。 */
  quote: string | null;
  checks: Checks | null;
  actions: string[];
  /** “先和 AI 讨论”入口；null 表示这一步没有讨论。 */
  discuss: { label: string; note: string | null } | null;
  urgent: boolean;
}

/** 这个阶段最近一次自动检查（流转记录里的 gates 事件）。 */
export function lastChecks(events: HistoryEvent[] | null | undefined, stage: string): Checks | null {
  const gates = (events ?? []).filter((e) => e.type === "gates" && e.stage === stage);
  const e = gates[gates.length - 1];
  if (!e) return null;
  const results: { id: string; status: string }[] = Array.isArray(e.results) ? e.results : [];
  return { passed: !!e.passed, failed: results.filter((r) => r.status === "fail").map((r) => r.id), at: e.at };
}

export function checksText(c: Checks): string {
  if (c.passed) return "自动检查通过";
  return c.failed.length ? `${c.failed.length} 项自动检查没通过：${c.failed.join("、")}` : "自动检查没通过";
}

function discussEntry(item: InboxItem): CardModel["discuss"] {
  const d = item.discuss;
  if (!d) return null;
  const label = d.read_only ? "先和 AI 讨论（AI 只看不改）" : "先和 AI 讨论";
  return { label, note: d.allowed ? null : d.reason };
}

const CHECKED_TYPES = new Set(["approval", "release_approval", "plan_discussion"]);

function forItem(item: InboxItem, events: HistoryEvent[] | null | undefined, more: InboxItem[]): CardModel {
  const detail = item.detail ?? {};
  const lines: string[] = [];
  let headline = itemSubtitle(item.type, item.stage);
  let quote: string | null = item.text;

  if (item.type === "approval") {
    const open = detail.open_questions?.count ?? 0;
    if (open > 0) headline = `批准前还要你回答 ${open} 个问题`;
    for (const r of detail.approval_reasons ?? []) lines.push(`需要你批准的原因：${r}`);
    const rr = detail.rereview;
    if (rr && rr.void_reason) lines.push(`上一次签名作废了（${rr.void_reason}），审查意见在流转记录里`);
  } else if (item.type === "question") {
    headline = "AI 有问题要你决定";
    lines.push(`${detail.role ?? "角色"} 在${stageName(detail.stage ?? item.stage)}阶段问的。回答不是批准；要改方案的，回答“这需要改方案”，让它改提修改请求。`);
  } else if (item.type === "paused" || item.type === "rolled_back" || item.type === "incident") {
    headline = item.title;
  }
  if (more.length) lines.push(`这个需求还有 ${more.length} 件事等你：${more.map((m) => itemSubtitle(m.type, m.stage)).join("、")}`);

  return {
    needsYou: true,
    headline,
    lines,
    quote,
    checks: CHECKED_TYPES.has(item.type) && item.stage ? lastChecks(events, item.stage) : null,
    actions: itemActions(item.type),
    discuss: discussEntry(item),
    urgent: item.type === "incident" || item.type === "rolled_back",
  };
}

function idle(c: ChangeStatus): CardModel {
  const base = { needsYou: false, headline: "现在不需要你", quote: null, checks: null, actions: [] as string[], discuss: null, urgent: false };
  if (c.state === "cancelled") return { ...base, lines: [`已废弃。${c.blocked_reason ?? ""}`.trim()] };
  if (c.suspended) {
    const lines = [`已暂缓：${c.paused?.quote ?? c.blocked_reason ?? ""}。恢复之前 AI 不会接着做。`];
    if (c.running_sessions?.length) lines.push(`收尾中：还有 ${c.running_sessions.length} 个会话在跑，跑完当前这一次就停。`);
    return { ...base, lines, actions: ["恢复"] };
  }
  if (c.state === "done") return { ...base, lines: ["已上线，已关闭。"] };
  if (c.stage === "maintain" && c.state === "in_progress") return { ...base, lines: ["已上线，在观察期内。观察期结束时引擎给出结论，有要你评估的会来找你。"] };
  if (c.rereview?.state === "waiting")
    return { ...base, lines: ["已签名。审查者正在看 AI 改过的地方，通过后自动进入下一阶段，不用等在这里。"], actions: ["撤回签名"] };
  if (c.state === "in_progress") {
    if (c.stage === "develop") {
      const tasks = Object.values(c.tasks ?? {});
      const done = tasks.filter((t) => t.status === "done").length;
      return { ...base, lines: [tasks.length ? `AI 正在开发，任务完成 ${done}/${tasks.length}。` : "AI 正在开发。"] };
    }
    return { ...base, lines: [`AI 正在${STAGE_DOING[c.stage] ?? stageName(c.stage)}。`] };
  }
  return { ...base, lines: [c.blocked_reason ?? `${stageName(c.stage)}：${c.state}`] };
}

export function buildCard(c: ChangeStatus, items: InboxItem[], events?: HistoryEvent[] | null): CardModel {
  const mine = items.filter((i) => i.change_id === c.change_id);
  if (mine.length) return forItem(mine[0], events, mine.slice(1));
  return idle(c);
}

/** 项目级的事项（没有所属的变更，例如项目级的问题、提醒）单独一页时的卡片。 */
export function buildItemCard(item: InboxItem): CardModel {
  return forItem(item, null, []);
}

export function checksLine(c: Checks): string {
  return `${checksText(c)}（${clock(c.at)}）`;
}
