// 左栏的分组。对应关系是 docs/design/03-workbench.md 第 2 节的表；每一组的判断只用引擎给出的字段：
// 等你处理 = aipm inbox 的 items（顺序照引擎排好的），暂缓 = status 的 suspended，其余按 stage/state。
import type { ChangeStatus, Draft, Inbox, InboxItem } from "../engine/types";
import { itemShort, itemSubtitle, stageName, stateName, doing } from "./labels";
import { duration, shortDuration } from "./time";
import type { TabRef } from "./tabs";

export type EntryTone = "need" | "bad" | "ai" | "none";

export interface ListEntry {
  /** 列表里唯一（同一个需求可能有两件事等你，各列一条）。 */
  id: string;
  /** 点它打开哪个标签页。 */
  ref: TabRef;
  title: string;
  /** 一句话的全文：左栏的鼠标提示、总览的“现在” */
  subtitle: string;
  /** 左栏一行里右边的几个字：“功能方案 2时”“开发 4/7” */
  short: string;
  /** 状态点：等你处理、事故和回滚、AI 在做；草稿没有颜色 */
  tone: EntryTone;
  /** 等你处理的哪一件事（inbox 的 key）：打开需求之后滚到它的卡片 */
  item?: string;
}

export interface Groups {
  waiting: ListEntry[];
  waitingCount: number;
  working: ListEntry[];
  drafts: ListEntry[];
  live: ChangeStatus[];
  suspended: ChangeStatus[];
  cancelled: ChangeStatus[];
}

const URGENT = new Set(["incident", "rolled_back"]);

function waitingEntry(item: InboxItem, byId: Map<string, ChangeStatus>): ListEntry {
  const change = item.change_id ? byId.get(item.change_id) : undefined;
  const wait = duration(item.waiting_seconds);
  const sub = itemSubtitle(item.type, item.stage);
  const brief = [itemShort(item.type, item.stage), shortDuration(item.waiting_seconds)].filter(Boolean).join(" ");
  return {
    id: item.key,
    item: item.key,
    ref: item.change_id
      ? { kind: "change", id: item.change_id }
      : item.type === "postmortem_overdue"
        ? { kind: "candidate", id: String(item.detail?.candidate_id) } // 逾期的复盘也是一条新需求建议，开它的评审页
        : { kind: "item", key: item.key },
    title: change?.title ?? item.title,
    subtitle: wait ? `${sub} · ${wait}` : sub,
    short: brief,
    tone: URGENT.has(item.type) ? "bad" : "need",
  };
}

function workingSubtitle(c: ChangeStatus): string {
  if (c.rereview?.state === "waiting") return "已签名，审查者在看";
  if (c.stage === "develop") {
    const tasks = Object.values(c.tasks ?? {});
    const done = tasks.filter((t) => t.status === "done").length;
    return tasks.length ? `开发中 · 任务完成 ${done}/${tasks.length}` : "开发中";
  }
  if (c.state === "in_progress") return `正在${doing(c)}`;
  return `${stageName(c.stage)} · ${stateName(c.state)}`;
}

function workingShort(c: ChangeStatus): string {
  if (c.rereview?.state === "waiting") return "重新审查";
  if (c.stage === "develop") {
    const tasks = Object.values(c.tasks ?? {});
    return tasks.length ? `开发 ${tasks.filter((t) => t.status === "done").length}/${tasks.length}` : "开发";
  }
  return c.state === "in_progress" ? doing(c) : stateName(c.state);
}

/** 已上线：stage 是 maintain 而且在观察期内（in_progress），或者已经结束（done）。 */
export function isLive(c: ChangeStatus): boolean {
  return c.state === "done" || (c.stage === "maintain" && c.state === "in_progress");
}

export function buildGroups(inbox: Inbox | null, changes: ChangeStatus[], drafts: Draft[]): Groups {
  const byId = new Map(changes.map((c) => [c.change_id, c]));
  const items = inbox?.items ?? [];

  // 等你处理：引擎排好的顺序。新需求建议在列表里合成一条（画布的写法），放在第一条建议的位置
  const waiting: ListEntry[] = [];
  let candidates = 0;
  for (const item of items) {
    if (item.type === "candidate") {
      if (candidates++ === 0) waiting.push({ id: "candidates", ref: { kind: "candidates" }, title: "新需求建议", subtitle: "来自线上数据和用户反馈", short: "", tone: "need" });
      continue;
    }
    waiting.push(waitingEntry(item, byId));
  }
  const cand = waiting.find((e) => e.ref.kind === "candidates");
  if (cand) cand.short = `${candidates} 条`;

  // 等你处理里出现过的变更不再列进 AI 在做
  const waitingIds = new Set(items.map((i) => i.change_id).filter((x): x is string => !!x));
  const working: ListEntry[] = [];
  const live: ChangeStatus[] = [];
  const suspended: ChangeStatus[] = [];
  const cancelled: ChangeStatus[] = [];
  for (const c of changes) {
    if (c.state === "cancelled") cancelled.push(c);
    else if (c.suspended) suspended.push(c);
    else if (isLive(c)) live.push(c);
    else if (!waitingIds.has(c.change_id)) working.push({ id: c.change_id, ref: { kind: "change", id: c.change_id }, title: c.title, subtitle: workingSubtitle(c), short: workingShort(c), tone: "ai" });
  }

  const draftEntries: ListEntry[] = drafts.map((d) => ({
    id: d.id,
    ref: { kind: "draft", id: d.id },
    title: d.title,
    subtitle: d.discussion ? "正在和 AI 聊" : "可以接着聊",
    short: d.discussion ? "在聊" : "",
    tone: "none",
  }));

  return { waiting, waitingCount: items.length, working, drafts: draftEntries, live, suspended, cancelled };
}
