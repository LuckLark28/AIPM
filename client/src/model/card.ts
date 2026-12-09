// 中栏顶上“现在要你做的事”的卡片。要不要人、要人做什么，只看 aipm inbox --json 里属于这个变更的事项（引擎已经判断过）；
// 没有事项时写明“现在不需要你”，再按 status 说一句现在在干什么。
// 审批卡片另外用批准前的自动检查（aipm check --json）：通过了写“可以批准”；只差重新审查（approve_after_review）时写明
// “批准后审查者会再看一遍”；别的没通过时批准不可点。能不能批准仍由引擎在批准时判断。
import type { ChangeStatus, CheckOutput, HistoryEvent, InboxItem } from "../engine/types";
import type { ActionId } from "./actions";
import { DOC_TITLES, itemSubtitle, NEXT_BATCH, stageName, STAGE_DOING } from "./labels";
import { clock } from "./time";

export interface Checks {
  passed: boolean;
  failed: string[];
  at: string | null;
}

export interface CardAction {
  /** null：这一批还没做的按钮（不可点，提示下一批） */
  id: ActionId | null;
  label: string;
  primary: boolean;
  /** 不可点的原因；null 是可以点 */
  disabled: string | null;
}

export type CardKind = "approval" | "question" | "change_request" | "paused" | "rereview" | "suspended" | "other";

export interface CardModel {
  kind: CardKind;
  needsYou: boolean;
  headline: string;
  lines: string[];
  /** 原话：上报的问题、暂停的原因、修改请求的主张。 */
  quote: string | null;
  /** 修改请求的证据、建议的改动这样一项一项的内容 */
  details: { label: string; text: string }[];
  checks: Checks | null;
  /** 自动检查没通过的那几项（编号、名字、原话） */
  checkFailures: string[];
  /** 正在运行批准前的自动检查 */
  checking: boolean;
  actions: CardAction[];
  /** “先和 AI 讨论”入口；null 表示这一步没有讨论。 */
  discuss: { label: string; note: string | null } | null;
  urgent: boolean;
  /** 卡片对应的事项（回答问题、裁决修改请求要用它的编号） */
  item: InboxItem | null;
  /** 有没回答的待定问题：卡片上带一个“去回答”的链接 */
  openQuestions: number;
  /** 上一次签名因为重新审查没通过而作废：可以看审查意见（spec 或 plan） */
  reviewKind: string | null;
}

/** 批准前的自动检查：还在跑、结果、运行不了的原因。 */
export interface CheckState {
  running: boolean;
  result: CheckOutput | null;
  error: string | null;
}

/** 这个阶段最近一次自动检查（流转记录里的 gates 事件）。没有当场运行的检查结果时（浏览器预览、还没跑完）用它。 */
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

export function checksLine(c: Checks): string {
  return c.at ? `${checksText(c)}（${clock(c.at)}）` : checksText(c);
}

function discussEntry(item: InboxItem): CardModel["discuss"] {
  const d = item.discuss;
  if (!d) return null;
  const label = d.read_only ? "先和 AI 讨论（AI 只看不改）" : "先和 AI 讨论";
  return { label, note: d.allowed ? null : d.reason };
}

const act = (id: ActionId, label: string, primary = false, disabled: string | null = null): CardAction => ({ id, label, primary, disabled });
const later = (label: string, primary = false): CardAction => ({ id: null, label, primary, disabled: NEXT_BATCH });

/** 还没做的事项（发布、测试争议、评估、候选……）的按钮，照第一批的样子显示，不可点。 */
function laterActions(type: string): CardAction[] {
  switch (type) {
    case "release_approval":
      return [later("退回修改"), later("批准发布", true)];
    case "awaiting_release":
      return [later("撤回确认"), later("执行发布", true)];
    case "rolled_back":
      return [later("退回开发"), later("再发布一次", true)];
    case "plan_discussion":
      return [later("提交并批准", true)];
    case "test_dispute":
      return [later("给出裁决", true)];
    case "evaluation":
      return [later("记录评估", true)];
    case "candidate":
    case "postmortem_overdue":
      return [later("否决"), later("合并"), later("批准", true)];
    case "reminder":
      return [later("忽略", true)];
    default:
      return [];
  }
}

function fromChecks(check: CheckState | undefined, events: HistoryEvent[] | null | undefined, stage: string): Checks | null {
  const r = check?.result;
  if (r) return { passed: r.passed, failed: r.checks.filter((x) => x.status === "fail").map((x) => x.id), at: null };
  return lastChecks(events, stage);
}

function approvalCard(item: InboxItem, base: CardModel, check: CheckState | undefined, events: HistoryEvent[] | null | undefined): CardModel {
  const detail = item.detail ?? {};
  const stage = item.stage ?? "";
  const lines: string[] = [];
  let headline = itemSubtitle(item.type, item.stage);
  let approveBlocked: string | null = null;
  let reviewKind: string | null = null;

  const open: number = detail.open_questions?.count ?? 0;
  const rr = detail.rereview;
  const r = check?.result ?? null;
  const failures = r ? r.checks.filter((x) => x.status === "fail") : [];
  const afterReview = r && !r.passed ? r.approve_after_review ?? null : null;

  if (open > 0) {
    headline = `批准前还要你回答 ${open} 个问题`;
    approveBlocked = "先回答待定问题";
  } else if (rr?.void_reason) {
    headline = rr.void_reason === "review_failed" ? "重新审查没有通过，这次批准作废" : `上一次批准作废了：${rr.void_reason_text ?? rr.void_reason}`;
    if (rr.void_detail) lines.push(rr.void_detail);
    if (rr.void_reason === "review_failed") {
      lines.push("让 AI 按意见改完，再批准一次。");
      reviewKind = rr.review ?? null;
    }
  }
  if (check?.running) {
    lines.push("正在运行自动检查……");
    approveBlocked ??= "正在运行自动检查";
  } else if (check?.error) {
    lines.push(`自动检查运行不了：${check.error}`);
  } else if (r && r.passed) {
    if (headline === itemSubtitle(item.type, item.stage)) headline = "都准备好了，可以批准";
  } else if (r && afterReview) {
    if (open === 0 && !rr?.void_reason) headline = `AI 改过${DOC_TITLES[stage] ?? "方案"}，批准后审查者会再看一遍`;
    lines.push("批准时签名绑定现在的内容，审查通过后自动进入下一阶段；不通过这次签名作废，带着审查意见回来找你。");
  } else if (r && open === 0) {
    // D3（待定问题）已经在上面说了；别的没通过就批准不了。签名作废的说明留在标题上，没通过的检查列在下面
    if (!rr?.void_reason) headline = `现在批准不了：自动检查有 ${failures.length} 项没通过`;
    approveBlocked = "自动检查没通过";
  }
  for (const reason of detail.approval_reasons ?? []) lines.push(`需要你批准的原因：${reason}`);
  return {
    ...base,
    kind: "approval",
    headline,
    lines: [...lines, ...base.lines],
    checks: fromChecks(check, events, stage),
    checkFailures: failures.map((x) => `${x.id} ${x.title}${x.messages.length ? `：${x.messages.join("；")}` : ""}`),
    checking: !!check?.running,
    actions: [act("reject", "退回修改"), act("approve", "批准", true, approveBlocked)],
    openQuestions: open,
    reviewKind,
  };
}

function forItem(item: InboxItem, events: HistoryEvent[] | null | undefined, more: InboxItem[], check?: CheckState): CardModel {
  const detail = item.detail ?? {};
  const base: CardModel = {
    kind: "other",
    needsYou: true,
    headline: itemSubtitle(item.type, item.stage),
    lines: more.length ? [`这个需求还有 ${more.length} 件事等你：${more.map((m) => itemSubtitle(m.type, m.stage)).join("、")}`] : [],
    quote: item.text,
    details: [],
    checks: null,
    checkFailures: [],
    checking: false,
    actions: laterActions(item.type),
    discuss: discussEntry(item),
    urgent: item.type === "incident" || item.type === "rolled_back",
    item,
    openQuestions: 0,
    reviewKind: null,
  };

  switch (item.type) {
    case "approval":
      return approvalCard(item, base, check, events);
    case "release_approval":
      return { ...base, checks: item.stage ? lastChecks(events, item.stage) : null };
    case "plan_discussion":
      return { ...base, checks: item.stage ? lastChecks(events, item.stage) : null };
    case "question":
      return {
        ...base,
        kind: "question",
        headline: "AI 有问题要你决定",
        lines: [
          detail.stage
            ? `${detail.role ?? "角色"} 在${stageName(detail.stage)}阶段问的。回答不是批准；要改方案的，回答“这需要改方案”，让它改提修改请求。`
            : `${detail.role ?? "角色"} 问的（项目级，不属于哪个需求）。回答不是批准。`,
          ...base.lines,
        ],
        // 项目级的问题（triager）没有方案可改，只有回答
        actions: item.change_id
          ? [act("needs-plan-change", "这需要改方案，让 AI 提修改请求"), act("answer", "发送回答", true)]
          : [act("answer", "发送回答", true)],
      };
    case "change_request": {
      const what = detail.target === "intent" ? "需求" : detail.target === "spec" ? "功能方案" : (detail.target ?? "方案");
      const tasks: string[] = detail.blocking_tasks ?? [];
      const details: CardModel["details"] = [];
      for (const ev of detail.evidence ?? []) details.push({ label: "证据", text: `${ev.ref}：${ev.quote}` });
      if (detail.proposed_change) details.push({ label: "建议的改动", text: String(detail.proposed_change) });
      return {
        ...base,
        kind: "change_request",
        headline: `AI 想改已批准的${what}，等你决定`,
        lines: [
          `修改请求 ${detail.cr_id}（${detail.level}）· 提出的角色：${detail.raised_by ?? "—"}${tasks.length ? ` · 卡住了 ${tasks.length} 个任务：${tasks.join("、")}` : ""}`,
          ...base.lines,
        ],
        details,
        actions: [act("cr-reject", "不同意"), act("cr-accept", "同意修改", true)],
      };
    }
    case "paused":
      return { ...base, kind: "paused", headline: item.title, actions: [act("regress", "退回……"), act("resume", "恢复", true)] };
    case "approved_doc_edited":
      return { ...base, kind: "paused", headline: item.title, actions: [act("regress", "退回……"), act("resume", "恢复文档后继续", true)] };
    case "rolled_back":
    case "incident":
      return { ...base, headline: item.title };
    default:
      return base;
  }
}

function idle(c: ChangeStatus): CardModel {
  const base: CardModel = {
    kind: "other",
    needsYou: false,
    headline: "现在不需要你",
    lines: [],
    quote: null,
    details: [],
    checks: null,
    checkFailures: [],
    checking: false,
    actions: [],
    discuss: null,
    urgent: false,
    item: null,
    openQuestions: 0,
    reviewKind: null,
  };
  if (c.state === "cancelled") return { ...base, lines: [`已废弃。${c.blocked_reason ?? ""}`.trim()] };
  if (c.suspended) {
    const lines = [`已暂缓：${c.paused?.quote ?? c.blocked_reason ?? ""}。恢复之前 AI 不会接着做。`];
    if (c.running_sessions?.length) lines.push(`收尾中：还有 ${c.running_sessions.length} 个会话在跑，跑完当前这一次就停。`);
    return { ...base, kind: "suspended", lines, actions: [act("resume", "恢复", true)] };
  }
  if (c.state === "done") return { ...base, lines: ["已上线，已关闭。"] };
  if (c.stage === "maintain" && c.state === "in_progress") return { ...base, lines: ["已上线，在观察期内。观察期结束时引擎给出结论，有要你评估的会来找你。"] };
  if (c.rereview?.state === "waiting") {
    const rr = c.rereview;
    return {
      ...base,
      kind: "rereview",
      lines: [
        "已批准，审查者正在看 AI 改过的地方。通过后自动进入下一阶段，不用等在这里。",
        `${rr.by ?? "你"} 在 ${rr.signed_at ? clock(rr.signed_at) : "刚才"} 签的名。审查有结论之前文档只读。`,
      ],
      actions: [act("withdraw", "撤回签名"), act("reject", "退回修改")],
    };
  }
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

export function buildCard(c: ChangeStatus, items: InboxItem[], events?: HistoryEvent[] | null, check?: CheckState): CardModel {
  const mine = items.filter((i) => i.change_id === c.change_id);
  if (mine.length) return forItem(mine[0], events, mine.slice(1), check);
  return idle(c);
}

/** 项目级的事项（没有所属的变更，例如项目级的问题、提醒）单独一页时的卡片。 */
export function buildItemCard(item: InboxItem): CardModel {
  return forItem(item, null, []);
}

/** 这张卡片要不要先运行批准前的自动检查：等人批准的需求、功能方案、技术方案（发布确认是后面的批次）。 */
export function needsCheck(items: InboxItem[], c: ChangeStatus): boolean {
  const first = items.find((i) => i.change_id === c.change_id);
  return first?.type === "approval";
}
