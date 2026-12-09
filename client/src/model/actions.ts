// 界面的写操作：每个按钮运行哪条 aipm 命令（参数的写法和命令层的写命令白名单 src-tauri/core/src/engine.rs 的 WRITE 一一对应），
// 确认框里写什么（画布“更多操作和确认框”那一页），做完之后怎么说。能不能做由引擎判断：客户端照样发出命令，引擎拒绝时显示它的原话。
import type { ActOutcome, ChangeStatus, GateResult } from "../engine/types";
import { DOC_TITLES, stageName } from "./labels";

export type ActionId =
  | "approve"
  | "reject"
  | "withdraw"
  | "answer"
  | "needs-plan-change"
  | "cr-accept"
  | "cr-reject"
  | "suspend"
  | "resume"
  | "regress"
  | "cancel";

// ---------- 参数 ----------

/** 草稿能选的通道（hotfix 不从新建需求来，3.4）。 */
export const DRAFT_LANES = ["minor", "feature", "critical"] as const;
export type DraftLane = (typeof DRAFT_LANES)[number];

export const LANE_NOTES: Record<DraftLane, string> = {
  minor: "minor：小改动，简版需求文档，不新增验收标准、不碰契约",
  feature: "feature：一般的新功能（拿不准就选它）",
  critical: "critical：涉及认证、支付、数据迁移、合规，每个方案都要你批准",
};

/** 新建需求、草稿、交给引擎（第四批，9.6）。参数写法和命令层的白名单（core/src/engine.rs 的 WRITE、READ_ONLY）一致。 */
export const draftArgv = {
  create: (title: string, lane: DraftLane): string[] | null => {
    const t = title.trim();
    return t && !/[\r\n]/.test(t) && t.length <= 200 ? ["draft", "new", "--title", t, "--lane", lane] : null;
  },
  show: (d: string) => ["draft", "show", d],
  check: (d: string, lane: DraftLane) => ["draft", "check", d, "--lane", lane],
  discard: (d: string) => ["draft", "discard", d],
  /** 交给引擎：一次签名建变更、提交、批准。改了通道要写理由 */
  handIn: (d: string, lane?: { lane: DraftLane; reason: string }): string[] | null => {
    if (!lane) return ["new", "--draft", d];
    const r = lane.reason.trim();
    return r ? ["new", "--draft", d, "--lane", lane.lane, "--reason", r] : null;
  },
};

export const argv = {
  check: (c: string) => ["check", "--change", c],
  approve: (c: string) => ["approve", "--change", c],
  withdraw: (c: string, reason: string) => ["approve", "--withdraw", "--change", c, "--reason", reason],
  reject: (c: string, reason: string) => ["reject", "--change", c, "--reason", reason],
  resolveText: (c: string, question: string, text: string) => ["open-question", "resolve", question, "--change", c, "--text", text],
  /** n 从 1 数（引擎的 --option） */
  resolveOption: (c: string, question: string, n: number) => ["open-question", "resolve", question, "--change", c, "--option", String(n)],
  /** 变更里的问题（Q-n）带 --change；项目级的问题（SIG-n）不带 */
  answer: (change: string | null, question: string, text: string) =>
    change ? ["answer", question, "--change", change, "--text", text] : ["answer", question, "--text", text],
  crResolve: (c: string, cr: string, accept: boolean, reason: string) => ["cr", "resolve", cr, "--change", c, accept ? "--accept" : "--reject", "--reason", reason],
  suspend: (c: string, reason: string) => ["suspend", "--change", c, "--reason", reason],
  resume: (c: string, reason: string) => ["resume", "--change", c, "--reason", reason],
  regress: (c: string, to: string, reason: string) => ["regress", "--change", c, "--to", to, "--reason", reason],
  cancel: (c: string, reason: string) => ["cancel", "--change", c, "--reason", reason],
};

/** 同意修改请求时界面上不强制填理由，带上这句固定的说明（9.13：引擎要求同意也写理由）。 */
export const CR_ACCEPT_REASON = "在工作台上同意，按修改请求里建议的改动修改";
/** 恢复时没写说明就带上这句（引擎要求 --reason）。 */
export const RESUME_REASON = "在工作台上点了恢复";
/** “这需要改方案”：作为回答发回去，让角色改提修改请求（第 4 节，引擎不需要新命令）。 */
export const NEEDS_PLAN_CHANGE = "这需要改方案";

/** 退回只能回到这几个阶段（aipm regress --to 的取值）。 */
export const REGRESS_STAGES = ["plan", "design", "architect"];

/** 退回到哪个阶段的选项：这条通道走的、在现在的阶段之前的。通道的阶段读不到时给出全部三个，由引擎判断。 */
export function regressTargets(c: ChangeStatus): string[] {
  const stages = c.lane_stages;
  if (!stages || !stages.includes(c.stage)) return REGRESS_STAGES.filter((s) => s !== c.stage);
  return stages.slice(0, stages.indexOf(c.stage)).filter((s) => REGRESS_STAGES.includes(s));
}

// ---------- 确认框 ----------

export interface DialogSpec {
  action: ActionId;
  title: string;
  lines: string[];
  /** 文字框：label、必填与否。不填时用 fallback（引擎要理由，界面上可以不写的那几个） */
  field: { label: string; required: boolean; placeholder?: string; fallback?: string } | null;
  /** 单选（退回到哪个阶段） */
  choices: { value: string; label: string }[] | null;
  confirm: string;
  danger: boolean;
}

export function dialogFor(action: ActionId, c: ChangeStatus, extra: { crTarget?: string | null } = {}): DialogSpec | null {
  const doc = DOC_TITLES[c.stage] ?? stageName(c.stage);
  switch (action) {
    case "reject": {
      const lines = ["AI 按你写的理由改这份方案，改好后再等你批准。"];
      if (c.stage !== "plan") lines.push("只退回这一份方案，之前已批准的需求不受影响。");
      if (c.rereview?.state === "waiting") lines.push("你已经签过名、在等重新审查：退回会撤回那次签名。");
      return { action, title: `退回修改${doc}？`, lines, field: { label: "要 AI 改什么（必填）", required: true }, choices: null, confirm: "退回修改", danger: false };
    }
    case "withdraw":
      return {
        action,
        title: "撤回签名？",
        lines: ["审查者不再看这一版，回到等你批准。之后可以接着改，再批准一次。"],
        field: { label: "为什么撤回（必填）", required: true },
        choices: null,
        confirm: "撤回签名",
        danger: false,
      };
    case "suspend":
      return {
        action,
        title: "暂缓这个需求？",
        lines: ["正在运行的会话跑完这一次再停，AI 不再启动新的。", "进度都留着，之后可以恢复。恢复后各项次数和花费接着算。"],
        field: { label: "为什么先停下（必填）", required: true, placeholder: "例如：先把命令行改名做完再做这个" },
        choices: null,
        confirm: "暂缓",
        danger: false,
      };
    case "resume":
      return {
        action,
        title: c.suspended ? "恢复这个需求？" : "让 AI 接着做？",
        lines: c.suspended
          ? ["回到暂缓之前的状态，AI 接着做。各项次数和花费接着算。"]
          : ["从停下的地方接着做，各角色新开会话。暂停的原因没处理好的话，AI 可能还会停下来。"],
        field: { label: "说明（可以不写）", required: false, fallback: RESUME_REASON },
        choices: null,
        confirm: "恢复",
        danger: false,
      };
    case "regress": {
      const targets = regressTargets(c);
      return {
        action,
        title: "退回到哪个阶段？",
        lines: ["退回之后，这个阶段后面的批准都作废，要重新走一遍。"],
        field: { label: "理由（必填）", required: true },
        choices: targets.map((s) => ({ value: s, label: stageName(s) })),
        confirm: "退回",
        danger: false,
      };
    }
    case "cancel":
      return {
        action,
        title: "废弃这个需求？",
        lines: ["工作区会清理，分支留着当记录。废弃后不能恢复。"],
        field: { label: "理由（必填）", required: true },
        choices: null,
        confirm: "废弃",
        danger: true,
      };
    case "cr-accept": {
      const back = extra.crTarget === "intent" ? "需求" : "功能方案";
      return {
        action,
        title: "同意这个修改请求？",
        lines: [
          `这个需求退回${back}阶段。AI 按建议把方案改好，再等你批准一次；批准后技术方案跟着调整。`,
          "受影响的任务和测试由引擎按追溯链算出来重做，做完会列出作废了哪些。",
        ],
        field: { label: "说明（可以不写）", required: false, fallback: CR_ACCEPT_REASON },
        choices: null,
        confirm: "同意修改",
        danger: false,
      };
    }
    case "cr-reject":
      return {
        action,
        title: "不同意这个修改请求？",
        lines: ["AI 按原方案另想办法，想不出会再来找你。"],
        field: { label: "理由（必填）", required: true },
        choices: null,
        confirm: "不同意",
        danger: false,
      };
    default:
      return null;
  }
}

/** 确认框里填的内容 → 命令的参数。必填没填、单选没选时返回 null（确认按钮不可点）。 */
export function dialogArgs(spec: DialogSpec, c: ChangeStatus, text: string, choice: string | null, extra: { cr?: string | null } = {}): string[] | null {
  const t = text.trim();
  const reason = t || spec.field?.fallback || "";
  if (spec.field?.required && !t) return null;
  if (spec.choices && !choice) return null;
  const id = c.change_id;
  switch (spec.action) {
    case "reject":
      return argv.reject(id, reason);
    case "withdraw":
      return argv.withdraw(id, reason);
    case "suspend":
      return argv.suspend(id, reason);
    case "resume":
      return argv.resume(id, reason);
    case "regress":
      return argv.regress(id, choice!, reason);
    case "cancel":
      return argv.cancel(id, reason);
    case "cr-accept":
    case "cr-reject":
      return extra.cr ? argv.crResolve(id, extra.cr, spec.action === "cr-accept", reason) : null;
    default:
      return null;
  }
}

// ---------- 做完之后 ----------

export interface ResultView {
  tone: "ok" | "warn" | "danger";
  text: string;
  lines: string[];
}

function failedChecks(checks: GateResult[] | undefined): string[] {
  return (checks ?? []).filter((r) => r.status === "fail").map((r) => `${r.id} ${r.title}${r.messages.length ? `：${r.messages.join("；")}` : ""}`);
}

/** 命令做完了（引擎返回了结果）之后，卡片下面说什么。args 是发出去的参数。 */
export function resultView(args: string[], out: ActOutcome): ResultView {
  const o = out.output ?? {};
  const notes: string[] = Array.isArray(o.notes) ? o.notes.map(String) : [];
  const tail: string[] = out.unpushed ? [`状态已经在本机提交，还没推到远端，之后的命令会补推。${out.stderr ? `（${out.stderr}）` : ""}`] : [];
  const [cmd] = args;
  const setup = setupResult(args, out);
  if (setup) return setup;
  if (!out.ok) {
    if (cmd === "approve") {
      const failed = failedChecks(o.checks);
      return { tone: "warn", text: `没有批准：自动检查有 ${failed.length} 项没通过`, lines: [...failed, ...tail] };
    }
    return { tone: "warn", text: "引擎没有做这件事", lines: [...notes, ...tail, ...(out.stderr ? [out.stderr] : [])] };
  }
  let text = "做完了";
  let lines = notes;
  if (cmd === "approve" && args.includes("--withdraw")) text = "已撤回签名，回到等你批准";
  else if (cmd === "approve" && o.rereview) {
    text = "已签名。审查者会再看一遍 AI 改过的地方，通过后自动进入下一阶段，不用等在这里";
    lines = [];
  } else if (cmd === "approve") text = `已批准，进入${stageName(o.stage)}`;
  else if (cmd === "reject") text = o.withdrew_signature ? "已撤回签名并退回修改，AI 会按你的理由改" : "已退回修改，AI 会按你的理由改";
  else if (cmd === "open-question") {
    const left: string[] = Array.isArray(o.left) ? o.left : [];
    text = left.length ? `已回答“${o.answer}”。还有 ${left.length} 个问题没回答` : `已回答“${o.answer}”。问题都答完了`;
  } else if (cmd === "answer") text = o.state && o.state !== "blocked" ? "已发送回答，AI 接着做" : "已发送回答";
  else if (cmd === "cr") text = args.includes("--accept") ? "已同意修改请求" : "已回复不同意，AI 按原方案接着做";
  else if (cmd === "suspend") {
    const running = Array.isArray(o.running_sessions) ? o.running_sessions.length : 0;
    text = running ? `已暂缓。还有 ${running} 个会话在跑，跑完这一次就停` : "已暂缓";
  } else if (cmd === "resume") text = o.suspended === false ? "已恢复，回到暂缓之前的状态" : "已恢复，AI 接着做";
  else if (cmd === "regress") text = `已退回${stageName(o.stage)}阶段`;
  else if (cmd === "cancel") text = "已废弃";
  else if (cmd === "check") text = o.passed ? "自动检查通过" : "自动检查没通过";
  return { tone: out.unpushed ? "warn" : "ok", text, lines: [...lines, ...tail] };
}

/** 接入项目和设置页的命令（第三批）：init、config set、config approver、config env、doctor isolation。别的返回 null。 */
function setupResult(args: string[], out: ActOutcome): ResultView | null {
  const o = out.output ?? {};
  const [cmd, sub, op] = args;
  const next: string[] = typeof o.next === "string" && o.next ? [o.next] : [];
  if (cmd === "init" && args.length === 1) {
    const created: string[] = Array.isArray(o.created) ? o.created.map(String) : [];
    const notes: string[] = Array.isArray(o.notes) ? o.notes.map(String) : [];
    return { tone: "ok", text: created.length ? "已接入" : "这个目录已经接入过，没有改动", lines: [...created.map((c) => `建了 ${c}`), ...notes] };
  }
  if (cmd === "config" && sub === "set") {
    const value = o.value === "" || o.value == null ? "（空）" : String(o.value);
    return o.changed === false ? { tone: "ok", text: `已经是 ${value}，没有改动`, lines: [] } : { tone: "ok", text: `已改成 ${value}`, lines: next };
  }
  if (cmd === "config" && sub === "approver") {
    const name = String(o.approver?.name ?? "");
    const text = op === "add" ? `已登记审批人 ${name}` : op === "remove" ? `已删掉审批人 ${name}` : `已改审批人 ${name}`;
    return { tone: "ok", text, lines: next };
  }
  if (cmd === "config" && sub === "env") {
    if (o.changed === false) {
      const text = o.covered_by ? `agents.env 里的 ${o.covered_by} 已经包括它，没有改动` : op === "add" ? "agents.env 里已经有它，没有改动" : "agents.env 里没有它，没有改动";
      return { tone: "ok", text, lines: [] };
    }
    return { tone: "ok", text: op === "add" ? `已加进 agents.env：${o.name ?? ""}` : `已从 agents.env 去掉 ${o.name ?? ""}`, lines: next };
  }
  if (cmd === "draft" && sub === "new") return { tone: "ok", text: `已新建草稿 ${o.draft?.id ?? ""}`.trim(), lines: [] };
  if (cmd === "draft" && sub === "discard") return { tone: "ok", text: `已丢弃草稿 ${o.draft ?? ""}`.trim(), lines: [] };
  if (cmd === "new" && sub === "--draft") {
    if (o.partial) {
      return {
        tone: "danger",
        text: `变更 ${o.change_id} 建了，但“${o.failed_step}”这一步没做完`,
        lines: [String(o.reason ?? ""), ...(o.next ? [`接下来：${o.next}`] : []), "草稿记下了它成了哪个变更，不能再交一次。"].filter(Boolean),
      };
    }
    if (!out.ok) return { tone: "warn", text: "没有交给引擎", lines: [...(Array.isArray(o.problems) ? o.problems.map(String) : []), ...(out.stderr ? [out.stderr] : [])] };
    return {
      tone: out.unpushed ? "warn" : "ok",
      text: `已创建并批准 ${o.change_id}，进入${stageName(o.stage)}`,
      lines: [...(Array.isArray(o.notes) ? o.notes.map(String) : []), ...(out.unpushed ? ["状态已经在本机提交，还没推到远端，之后的命令会补推。"] : [])],
    };
  }
  if (cmd === "doctor" && sub === "isolation") return { tone: out.ok ? "ok" : "warn", text: out.ok ? "隔离自检通过" : "隔离自检没通过", lines: [] };
  return null;
}
