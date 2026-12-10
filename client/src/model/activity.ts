// 右栏的“最近动态”：aipm history --change <变更> --json 的流转记录，原样按时间倒序列出，每条翻成一句话。
// 只做翻译，不汇总、不推断。
import type { HistoryEvent } from "../engine/types";
import { stageName, stateName } from "./labels";

export interface ActivityLine {
  at: string;
  who: string;
  text: string;
  tone: "normal" | "good" | "bad";
}

const HUMAN_ACTIONS: Record<string, string> = {
  approve: "批准",
  reject: "退回修改",
  suspend: "暂缓",
  resume: "恢复",
  cancel: "废弃",
  regress: "退回到更早的阶段",
  deploy: "执行发布",
  rollback: "回滚",
  answer: "回答了问题",
  outcome: "记录了评估",
};

function who(e: HistoryEvent): string {
  const a = e.actor;
  if (!a) return "";
  if (a.kind === "human") return a.name ?? "人";
  if (a.kind === "engine") return "引擎";
  if (a.kind === "role" || a.kind === "agent") return a.name ?? "AI";
  return "";
}

const CR_STATUS: Record<string, string> = { open: "等处理", under_review: "正在评估", accepted: "同意了", rejected: "没有同意", applied: "改好了" };

/** 修改请求、测试争议的变化（history.object_events）：新建时 fields 是内容，之后是 {键: {from, to}}。 */
function crText(e: HistoryEvent): string | null {
  const id = String(e.subject ?? "").split("/").pop();
  const f = e.fields ?? {};
  const name = `修改请求 ${id}`;
  if (e.created) return `提出${f.disputed_test ? `测试争议 ${id}（${f.disputed_test}）` : name}${f.claim ? `：${f.claim}` : ""}`;
  const to = f.status?.to;
  if (to) return `${name}：${CR_STATUS[to] ?? to}${e.why ? `，${e.why}` : ""}`;
  return f.arbitration ? `${name}：有了仲裁结论` : null;
}

const REREVIEW: Record<string, string> = { signed: "已签名，等重新审查", voided: "签名作废", effective: "重新审查通过，签名生效" };

function where(x: { stage?: string; state?: string } | undefined): string {
  if (!x) return "";
  return `${stageName(x.stage)}·${stateName(x.state)}`;
}

/** 一条流转记录翻成一句话；不值得单独列的（字段更新）返回 null。 */
export function activityLine(e: HistoryEvent): ActivityLine | null {
  const base = { at: e.at, who: who(e), tone: "normal" as ActivityLine["tone"] };
  switch (e.type) {
    case "created":
      return { ...base, text: `建了这个需求（通道 ${e.to?.lane ?? "?"}）` };
    case "transition":
      return { ...base, text: `${where(e.from)} → ${where(e.to)}${e.why ? `：${e.why}` : ""}` };
    case "gates": {
      const failed = (Array.isArray(e.results) ? e.results : []).filter((r: { status: string }) => r.status === "fail").map((r: { id: string }) => r.id);
      return {
        ...base,
        text: `${stageName(e.stage)}的自动检查${e.passed ? "通过" : `没通过${failed.length ? `：${failed.join("、")}` : ""}`}`,
        tone: e.passed ? "good" : "bad",
      };
    }
    case "human":
      return { ...base, text: `${HUMAN_ACTIONS[e.action] ?? e.action}${e.stage ? `（${stageName(e.stage)}）` : ""}${e.why ? `：${e.why}` : ""}` };
    case "approval":
      return { ...base, text: `${e.decision === "approved" ? "批准了" : "没有批准"} ${(e.artifacts ?? []).join("、")}`, tone: e.decision === "approved" ? "good" : "bad" };
    case "session":
      return { ...base, who: e.role ?? "AI", text: `${e.reason ?? "会话"}（${e.ok ? "结束" : "失败"}${e.seconds != null ? `，${e.seconds} 秒` : ""}）`, tone: e.ok ? "normal" : "bad" };
    case "engine":
      return { ...base, text: e.reason ?? "引擎动作", tone: e.ok === false ? "bad" : "normal" };
    case "review":
      return e.why ? { ...base, text: String(e.why).replace(/^调度器：/, "") } : null;
    case "pause":
      return { ...base, text: `暂停：${e.why ?? e.gate ?? ""}`, tone: "bad" };
    case "question":
      return { ...base, text: e.why ?? "上报了问题" };
    case "release":
      return { ...base, text: e.ok ? "发布成功" : "发布失败", tone: e.ok ? "good" : "bad" };
    case "rollback":
      return { ...base, text: `回滚${e.ok ? "完成" : "失败"}${e.why ? `：${e.why}` : ""}`, tone: e.ok ? "normal" : "bad" };
    case "signal":
      return e.fields?.summary ? { ...base, text: `信号：${e.fields.summary}` } : null;
    case "suspend":
      return { ...base, text: "暂缓" };
    case "discussion": {
      // 和 AI 的讨论（第四批）：开始、每一轮、结束；花费照引擎记的账
      const role = e.role ? `和 ${e.role} ` : "和 AI ";
      if (e.event === "opened") return { ...base, who: "", text: `开始${role}讨论${e.resumed ? "（接着上次的会话）" : ""}` };
      if (e.event === "turn")
        return { ...base, who: "", text: `讨论一轮${e.ok ? "" : e.timed_out ? "超时" : e.interrupted ? "停下" : "出错"}${e.cost_usd != null ? `，${Number(e.cost_usd).toFixed(2)} 美元` : ""}`, tone: e.ok ? "normal" : "bad" };
      if (e.event === "closed") return { ...base, who: "", text: `讨论结束${e.cost_usd != null ? `，共 ${Number(e.cost_usd).toFixed(2)} 美元` : ""}` };
      return null;
    }
    case "cr": {
      const text = crText(e);
      return text ? { ...base, text } : null;
    }
    case "rereview":
      return { ...base, text: `${stageName(e.stage)}：${REREVIEW[e.event] ?? e.event}${e.reason ? `（${e.reason}）` : ""}`, tone: e.event === "voided" ? "bad" : "normal" };
    case "unsuspend":
      return { ...base, text: "从暂缓恢复" };
    case "answer":
    case "open_question":
      return { ...base, text: `回答 ${e.question}：${e.answer ?? e.text ?? ""}` };
    case "candidate":
    case "followup":
    case "update":
      return null;
    default:
      return { ...base, text: e.why ?? e.type };
  }
}

export function activity(events: HistoryEvent[] | null | undefined, limit = 50): ActivityLine[] {
  const out: ActivityLine[] = [];
  for (let i = (events ?? []).length - 1; i >= 0 && out.length < limit; i--) {
    const line = activityLine(events![i]);
    if (line) out.push(line);
  }
  return out;
}

// ---------- 流转历史页的筛选 ----------

export type HistoryFilter = "all" | "human" | "cr" | "lane" | "ai";

export const HISTORY_FILTERS: [HistoryFilter, string][] = [
  ["all", "全部"],
  ["human", "人的操作"],
  ["cr", "修改请求"],
  ["lane", "通道变更"],
  ["ai", "AI 会话和花费"],
];

function inFilter(e: HistoryEvent, f: HistoryFilter): boolean {
  switch (f) {
    case "all":
      return true;
    case "human":
      return e.type === "human" || e.type === "approval";
    case "cr":
      return e.type === "cr" || /(^|\/)CR-/.test(String(e.subject ?? ""));
    case "lane":
      return e.from?.lane != null && e.to?.lane != null && e.from.lane !== e.to.lane;
    case "ai":
      return e.type === "session" || e.type === "discussion";
  }
}

export interface HistoryRow extends ActivityLine {
  /** 记录里能核对的东西：审计号、花费、提交 */
  record: string;
}

/** 全部流转记录，新的在上面。和动态用同一套翻译；字段更新这种不单独列的照样不列。 */
export function historyRows(events: HistoryEvent[] | null | undefined, f: HistoryFilter): HistoryRow[] {
  const out: HistoryRow[] = [];
  for (const e of events ?? []) {
    const line = inFilter(e, f) ? activityLine(e) : null;
    if (!line) continue;
    const record = [
      e.audit ? `审计 ${String(e.audit).slice(0, 8)}` : "",
      e.type === "session" && e.cost_usd != null ? `$${Number(e.cost_usd).toFixed(2)}` : "",
      e.commit ? String(e.commit).slice(0, 8) : "",
    ];
    out.push({ ...line, record: record.filter(Boolean).join(" · ") });
  }
  return out.reverse();
}
