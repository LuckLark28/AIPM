// 中栏顶上“现在要你做的事”的卡片。要不要人、要人做什么，只看 aipm inbox --json 里属于这个变更的事项（引擎已经判断过）；
// 没有事项时写明“现在不需要你”，再按 status 说一句现在在干什么。
// 审批卡片另外用批准前的自动检查（aipm check --json）：通过了写“可以批准”；只差重新审查（approve_after_review）时写明
// “批准后审查者会再看一遍”；别的没通过时批准不可点。能不能批准仍由引擎在批准时判断。
import type { ChangeStatus, CheckOutput, HistoryEvent, InboxItem, ReleaseRun, ReleaseSheet } from "../engine/types";
import type { ActionId } from "./actions";
import { doing, DOC_TITLES, inReview, itemSubtitle, stageName } from "./labels";
import { clock } from "./time";

export interface Checks {
  passed: boolean;
  failed: string[];
  at: string | null;
}

export interface CardAction {
  id: ActionId;
  label: string;
  primary: boolean;
  /** 不可点的原因；null 是可以点 */
  disabled: string | null;
}

export type CardKind =
  | "approval"
  | "release_approval"
  | "awaiting_release"
  | "rolled_back"
  | "release_run"
  | "plan_discussion"
  | "test_dispute"
  | "evaluation"
  | "signal"
  | "question"
  | "change_request"
  | "paused"
  | "rereview"
  | "suspended"
  | "other";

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
  /** 停下的原因是 aipm.yaml 里的配置：带一个“去设置”的链接 */
  settings: boolean;
}

/** 问题问的是方案分给了角色、项目权限却没放开的文件（引擎给出的 detail.allow_write；旧版引擎没有）。 */
export function filesToAllow(item: InboxItem | null): string[] {
  const list: { path: string }[] = item?.detail?.allow_write ?? [];
  return [...new Set(list.map((x) => x.path))];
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

/** 发布前检查的名字（引擎 gates.py 里 R1–R5 的标题；流转记录里只有编号） */
const RELEASE_GATES: Record<string, string> = {
  R1: "回归测试",
  R2: "实现和契约一致",
  R3: "AI 配置的回归",
  R4: "高风险改动的回滚和灰度方案",
  R5: "发布方案和回滚命令",
};

export interface GateRow {
  id: string;
  name: string;
  ok: boolean;
  note: string | null;
}

/** 最近一次发布前检查里的 R1–R5，按编号排。回滚演练是 R5 的一部分：方案里写了演练命令才运行。 */
export function releaseGates(events: HistoryEvent[] | null | undefined, rehearsal: string | null | undefined): GateRow[] {
  const gates = (events ?? []).filter((e) => e.type === "gates" && e.stage === "deploy");
  const results: { id: string; status: string; note?: string }[] = gates[gates.length - 1]?.results ?? [];
  return results
    .filter((r) => r.id in RELEASE_GATES)
    .sort((x, y) => x.id.localeCompare(y.id))
    .map((r) => {
      const drill = rehearsal ? (r.status === "fail" ? `含回滚演练：${rehearsal}` : `回滚演练通过：${rehearsal}`) : "方案里没有写回滚演练命令，没有演练过";
      return { id: r.id, name: RELEASE_GATES[r.id], ok: r.status !== "fail", note: [r.note, r.id === "R5" ? drill : null].filter(Boolean).join("；") || null };
    });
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

/** 卡片要用的、不在 inbox 和 status 里的东西。 */
export interface CardContext {
  events?: HistoryEvent[] | null;
  check?: CheckState;
  /** 发布审核单（aipm deploy show）；还没读到时 undefined，读不了时 null */
  sheet?: ReleaseSheet | null;
}

/** 发布、回滚的按钮为什么不可点：正在运行；确认框要写明的提交和命令还没读到。 */
function releaseBlocked(c: ChangeStatus | null, sheet: ReleaseSheet | null | undefined, what: "deploy" | "rollback" | "approve"): string | null {
  const run = c?.release_run;
  if (run && run.running !== false) return run.action === "deploy" ? "正在发布" : "正在回滚";
  if (sheet === undefined) return "正在读取发布方案";
  if (!sheet) return "读不了发布方案";
  if (what === "rollback") {
    if (!sheet.live) return "没有在线上的发布可以回滚";
    return sheet.plan?.rollback?.command ? null : sheet.problem ?? "发布方案里没有回滚命令";
  }
  return sheet.commit && sheet.plan?.deploy?.command ? null : sheet.problem ?? "还没有发布方案";
}

/** “更多操作”里的手动回滚能不能点；null 可以点。 */
export function rollbackBlocked(c: ChangeStatus, sheet: ReleaseSheet | null | undefined): string | null {
  return releaseBlocked(c, sheet, "rollback");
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

function forItem(item: InboxItem, c: ChangeStatus | null, ctx: CardContext): CardModel {
  const { events, check, sheet } = ctx;
  const detail = item.detail ?? {};
  const base: CardModel = {
    ...EMPTY_CARD,
    needsYou: true,
    headline: itemSubtitle(item.type, item.stage),
    quote: item.text,
    discuss: discussEntry(item),
    urgent: item.type === "incident" || item.type === "rolled_back",
    item,
  };

  switch (item.type) {
    case "approval":
      return approvalCard(item, base, check, events);
    case "release_approval": {
      const r = check?.result ?? null;
      const failures = r ? r.checks.filter((x) => x.status === "fail") : [];
      const lines = ["批准之前引擎会把发布前检查再运行一遍。批准只是确认，发布由你在下一步执行。"];
      if (check?.error) lines.push(`发布前检查运行不了：${check.error}`);
      return {
        ...base,
        kind: "release_approval",
        headline: failures.length ? `现在批准不了：发布前检查有 ${failures.length} 项没通过` : "AI 做完了，看完发布审核单，决定能不能发布",
        lines,
        checks: item.stage ? fromChecks(check, events, item.stage) : null,
        checkFailures: failures.map((x) => `${x.id} ${x.title}${x.messages.length ? `：${x.messages.join("；")}` : ""}`),
        checking: !!check?.running,
        actions: [
          act("reject", "退回修改"),
          act("approve-release", "批准发布", true, check?.running ? "正在运行发布前检查" : failures.length ? "发布前检查没通过" : releaseBlocked(c, sheet, "approve")),
        ],
      };
    }
    case "awaiting_release": {
      const interrupted = c?.release_run?.running === false;
      const running = c?.release_run && c.release_run.running !== false ? "正在发布" : null;
      return {
        ...base,
        kind: "awaiting_release",
        headline: "发布已经确认，等你点“执行发布”",
        lines: [`${detail.confirmed_by ?? "你"} 在 ${detail.confirmed_at ? clock(detail.confirmed_at) : "之前"} 确认的，只对提交 ${String(detail.commit ?? "").slice(0, 8)} 有效。`],
        actions: [act("withdraw-release", "撤回确认", false, running), act("deploy", interrupted ? "重新执行发布" : "执行发布", true, releaseBlocked(c, sheet, "deploy"))],
      };
    }
    case "rolled_back":
      return {
        ...base,
        kind: "rolled_back",
        headline: "已经回滚，等你决定",
        lines: ["线上是这次发布之前的版本。查明原因之后再发布一次，或者退回更早的阶段重做。"],
        actions: [act("regress", "退回……"), act("retry-release", "再发布一次", true)],
      };
    case "plan_discussion": {
      const r = check?.result ?? null;
      const failures = r ? r.checks.filter((x) => x.status === "fail") : [];
      const back = detail.returned;
      return {
        ...base,
        kind: "plan_discussion",
        headline: back ? "需求退回来了，和 AI 聊清楚再交一次" : "先和 AI 把需求聊清楚，再提交",
        lines: [
          ...(back ? [`${back.by ?? "引擎"} 在 ${back.at ? clock(back.at) : "之前"} ${back.decision === "superseded" ? "作废了之前的批准" : "退回的"}。`] : []),
          "在右栏和 AI 讨论，它把结论写进需求文档。聊好了先结束讨论，再提交并批准。",
          ...(check?.error ? [`自动检查运行不了：${check.error}`] : []),
        ],
        checks: item.stage ? fromChecks(check, events, item.stage) : null,
        checkFailures: failures.map((x) => `${x.id} ${x.title}${x.messages.length ? `：${x.messages.join("；")}` : ""}`),
        checking: !!check?.running,
        actions: [act("submit-approve", "提交并批准", true, check?.running ? "正在运行自动检查" : failures.length ? "自动检查没通过" : null)],
      };
    }
    case "test_dispute": {
      const arb = detail.arbitration;
      const details: CardModel["details"] = [{ label: "争议的测试", text: String(detail.disputed_test ?? "—") }];
      for (const ev of detail.evidence ?? []) details.push({ label: "证据", text: `${ev.ref}：${ev.quote}` });
      if (arb) {
        details.push({ label: "仲裁的 AI", text: `${VERDICT_TEXT[arb.verdict] ?? arb.verdict ?? "没有结论"}${arb.reasoning ? `。${arb.reasoning}` : ""}` });
        if (arb.cited_clauses?.length) details.push({ label: "它引用的条款", text: arb.cited_clauses.join("；") });
      }
      const tasks: string[] = detail.blocking_tasks ?? [];
      return {
        ...base,
        kind: "test_dispute",
        headline: "测试和代码对不上，等你裁决",
        lines: [`争议 ${detail.cr_id} · 提出的角色：${detail.raised_by ?? "—"}${tasks.length ? ` · 卡住了 ${tasks.length} 个任务：${tasks.join("、")}` : ""}`],
        details,
        actions: [act("spec-ambiguous", "方案没写清楚"), act("test-wrong", "测试错了"), act("code-wrong", "代码错了")],
      };
    }
    case "evaluation": {
      const n = (detail.criteria ?? []).length;
      const judged = (detail.all ?? []).length - n; // 旧版引擎没有 all
      return {
        ...base,
        kind: "evaluation",
        headline: judged > 0 ? `已验收 ${judged} 条，还有 ${n} 条等你验收` : `已上线，有 ${n} 条成功标准等你验收`,
        lines: [`这几条没有线上指标，要你亲自试。每条选达成或没达成，全部选完这个需求就关闭。${detail.evaluate_by ? `请在 ${clock(detail.evaluate_by)} 之前验收${detail.overdue ? "，已经过了" : ""}。` : ""}`],
      };
    }
    case "reminder":
      return { ...base, kind: "signal", headline: "引擎的提醒", lines: [`${detail.signal}${detail.severity ? ` · ${SEVERITY[detail.severity] ?? detail.severity}` : ""}`], actions: [act("dismiss", "处理好了，忽略", true)] };
    case "question": {
      const files = filesToAllow(item);
      const roles = [...new Set(((detail.allow_write ?? []) as { role: string }[]).map((x) => x.role))].join("、");
      return {
        ...base,
        kind: "question",
        headline: "AI 有问题要你决定",
        lines: [
          detail.stage
            ? `${detail.role ?? "角色"} 在${stageName(detail.stage)}阶段问的。回答不是批准；要改方案的，回答“这需要改方案”，让它改提修改请求。`
            : `${detail.role ?? "角色"} 问的（项目级，不属于哪个需求）。回答不是批准。`,
          ...(files.length ? [`方案要 ${roles} 改 ${files.join("、")}，但项目权限没有放开。点“允许”会改好权限并让它继续；以后的需求里，方案列了这个文件它也能改。`] : []),
          ...base.lines,
        ],
        // 项目级的问题（triager）没有方案可改，只有回答
        actions: item.change_id
          ? [
              act("needs-plan-change", "这需要改方案，让 AI 提修改请求"),
              act("answer", "发送回答", !files.length),
              ...(files.length ? [act("allow-write", files.length === 1 ? `允许改 ${files[0]}` : `允许改这 ${files.length} 个文件`, true)] : []),
            ]
          : [act("answer", "发送回答", true)],
      };
    }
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
      return { ...base, kind: "paused", headline: item.title, settings: (item.text ?? "").includes("aipm.yaml"), actions: [act("regress", "退回……"), act("resume", "恢复", true)] };
    case "approved_doc_edited":
      return { ...base, kind: "paused", headline: item.title, actions: [act("regress", "退回……"), act("resume", "恢复文档后继续", true)] };
    case "incident":
      return {
        ...base,
        kind: "signal",
        headline: "线上出了事故，引擎没有自动处理好",
        lines: [
          `${detail.signal}${detail.severity ? ` · ${SEVERITY[detail.severity] ?? detail.severity}` : ""}${detail.monitor ? ` · 监控 ${detail.monitor}` : ""}`,
          c ? "和这个需求的发布有关。确认是它引起的就回滚；是误报就忽略。" : "没有对应到哪个需求的发布。确认是真的问题就提一个修复的需求；是误报就忽略。",
        ],
        actions: [act("dismiss", "这是误报，忽略"), ...(c ? [act("rollback", "手动回滚", true, releaseBlocked(c, sheet, "rollback"))] : [])],
      };
    default:
      return base;
  }
}

const VERDICT_TEXT: Record<string, string> = { code_wrong: "代码错了", test_wrong: "测试错了", spec_ambiguous: "方案没写清楚", undecided: "判断不了" };
const SEVERITY: Record<string, string> = { low: "轻微", medium: "一般", high: "严重", critical: "紧急" };

const EMPTY_CARD: CardModel = {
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
  settings: false,
};

function idle(c: ChangeStatus): CardModel {
  const base = EMPTY_CARD;
  if (c.state === "cancelled") return { ...base, lines: [`已废弃。${c.blocked_reason ?? ""}`.trim()] };
  if (c.suspended) {
    const lines = [`已暂缓：${c.paused?.quote ?? c.blocked_reason ?? ""}。恢复之前 AI 不会接着做。`];
    if (c.running_sessions?.length) lines.push(`收尾中：还有 ${c.running_sessions.length} 个会话在跑，跑完当前这一次就停。`);
    return { ...base, kind: "suspended", lines, actions: [act("resume", "恢复", true)] };
  }
  if (c.state === "done") return { ...base, lines: ["已上线，已关闭。"] };
  if (c.stage === "maintain" && c.state === "in_progress") return { ...base, lines: ["已上线，在观察期内。观察期结束时引擎给出结论，有要你验收的会来找你。没有线上指标的不用等，几分钟内就会请你验收。"] };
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
    return { ...base, lines: [inReview(c) ? `${stageName(c.stage)}写好了，另一个 AI 正在独立审查。通过了自动往下走，有问题会退回去改。` : `AI 正在${doing(c)}。`] };
  }
  return { ...base, lines: [c.blocked_reason ?? `${stageName(c.stage)}：${c.state}`] };
}

/** 正在执行、或者没做完就中断了的发布和回滚。状态是引擎记的，重新打开应用也看得到。 */
function releaseRunCard(run: ReleaseRun): CardModel {
  const what = run.action === "deploy" ? "发布" : "回滚";
  const facts = [`${run.by ?? "—"} 在 ${run.at ? clock(run.at) : "之前"} 开始的${run.commit ? `，提交 ${run.commit.slice(0, 8)}` : ""}${run.host ? `，在 ${run.host} 上` : ""}。`];
  const base: CardModel = { ...EMPTY_CARD, kind: "release_run" };
  if (run.running === true)
    return { ...base, needsYou: false, headline: `正在${what}`, lines: [`正在${what}。${facts[0]}`, "关掉这个应用不会打断它，做完之后这里显示结果。不要同时在别处对同一个环境发布。"] };
  if (run.running === null)
    return { ...base, needsYou: false, headline: `另一台电脑在${what}`, lines: [`另一台电脑在${what}，这里看不到它做到哪一步。${facts[0]}`, "以那台电脑上的结果为准。"] };
  return {
    ...base,
    needsYou: true,
    urgent: true,
    headline: `上一次${what}没有做完就停了，线上可能停在一半`,
    lines: [
      facts[0],
      run.action === "deploy"
        ? "引擎不知道它做到了哪一步（电脑关机、进程被结束都会这样）。先到线上确认现在是哪个版本，再决定重新执行发布，或者撤回确认。工作台不会自己重来。"
        : "引擎不知道它做到了哪一步（电脑关机、进程被结束都会这样）。先到线上确认现在是哪个版本，要再回滚一次的，在“更多操作”里点“手动回滚”。工作台不会自己重来。",
    ],
  };
}

/** 一个变更的全部卡片：引擎列出的每一件事各一张，顺序照引擎的；没有事要你做时一张“现在不需要你”。正在跑的发布放在最前面。 */
export function buildCards(c: ChangeStatus, items: InboxItem[], ctx: CardContext = {}): CardModel[] {
  const mine = items.filter((i) => i.change_id === c.change_id).map((i) => forItem(i, c, ctx));
  if (c.release_run) return [releaseRunCard(c.release_run), ...mine];
  return mine.length ? mine : [idle(c)];
}

/** 最前面的那一张。 */
export function buildCard(c: ChangeStatus, items: InboxItem[], events?: HistoryEvent[] | null, check?: CheckState): CardModel {
  return buildCards(c, items, { events, check })[0];
}

/** 项目级的事项（没有所属的变更，例如项目级的问题、提醒）单独一页时的卡片。 */
export function buildItemCard(item: InboxItem): CardModel {
  return forItem(item, null, {});
}

/** 要不要自动运行批准前的检查：等人批准的需求、功能方案、技术方案，和等人聊的需求。发布前检查会跑全部测试和回滚演练，由人点了才运行。 */
export function needsCheck(items: InboxItem[], c: ChangeStatus): boolean {
  return items.some((i) => i.change_id === c.change_id && (i.type === "approval" || i.type === "plan_discussion"));
}

/** 要不要读发布审核单：在发布阶段，或者已经上线（手动回滚要用）。 */
export function needsSheet(items: InboxItem[], c: ChangeStatus): boolean {
  return c.state !== "cancelled" && (c.stage === "deploy" || c.stage === "maintain" || c.state === "done" || items.some((i) => i.change_id === c.change_id && i.type === "incident"));
}
