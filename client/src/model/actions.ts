// 界面的写操作：每个按钮运行哪条 aipm 命令（参数的写法和命令层的写命令白名单 src-tauri/core/src/engine.rs 的 WRITE 一一对应），
// 确认框里写什么（画布“更多操作和确认框”那一页），做完之后怎么说。能不能做由引擎判断：客户端照样发出命令，引擎拒绝时显示它的原话。
import type { ActOutcome, ChangeStatus, GateResult, InboxItem, OpenQuestion, ReleaseSheet } from "../engine/types";
import { DOC_TITLES, stageName } from "./labels";

export type ActionId =
  | "approve"
  | "reject"
  | "withdraw"
  | "answer"
  | "allow-write"
  | "needs-plan-change"
  | "cr-accept"
  | "cr-reject"
  | "suspend"
  | "resume"
  | "regress"
  | "cancel"
  | "submit-approve"
  | "approve-release"
  | "withdraw-release"
  | "deploy"
  | "rollback"
  | "retry-release"
  | "code-wrong"
  | "test-wrong"
  | "spec-ambiguous"
  | "dismiss";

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
  resolveText: (d: string, question: string, text: string) => ["open-question", "resolve", question, "--draft", d, "--text", text],
  resolveOption: (d: string, question: string, n: number) => ["open-question", "resolve", question, "--draft", d, "--option", String(n)],
  /** 全部按 AI 的建议回答：每个没回答、能回答、有建议的问题一条命令，依次运行 */
  resolveSuggested: (d: string, qs: OpenQuestion[]): string[][] =>
    qs
      .filter((q) => !q.answered && q.resolvable && q.suggestion)
      .map((q) => {
        const n = q.options.findIndex((o) => o.suggested) + 1;
        return n ? draftArgv.resolveOption(d, q.id, n) : draftArgv.resolveText(d, q.id, q.suggestion!);
      }),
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
  /** 允许负责的角色写方案分给它的文件，同时回答；没写回答就用固定的一句 */
  allowWrite: (c: string, question: string, files: string[], text: string) => [
    "answer", question, "--change", c, "--text", text.trim() || ALLOW_TEXT, ...files.flatMap((f) => ["--allow-write", f]),
  ],
  crResolve: (c: string, cr: string, accept: boolean, reason: string) => ["cr", "resolve", cr, "--change", c, accept ? "--accept" : "--reject", "--reason", reason],
  suspend: (c: string, reason: string) => ["suspend", "--change", c, "--reason", reason],
  resume: (c: string, reason: string) => ["resume", "--change", c, "--reason", reason],
  regress: (c: string, to: string, reason: string) => ["regress", "--change", c, "--to", to, "--reason", reason],
  cancel: (c: string, reason: string) => ["cancel", "--change", c, "--reason", reason],
  submit: (c: string) => ["submit", "--change", c],
  deployShow: (c: string) => ["deploy", "show", "--change", c],
  /** 会动线上的两条：只从各自的确认框里发出，客户端从不自动运行、不自动重试 */
  deploy: (c: string) => ["deploy", "run", "--change", c],
  rollback: (c: string, reason: string) => ["rollback", "run", "--change", c, "--reason", reason],
  arbitrate: (c: string, cr: string, verdict: Verdict, retarget: string | null, cites: string[], reasoning: string) => [
    "cr",
    "arbitrate",
    cr,
    "--change",
    c,
    "--verdict",
    verdict,
    ...(retarget ? ["--retarget", retarget] : []),
    ...cites.flatMap((x) => ["--cite", x]),
    "--reasoning",
    reasoning,
  ],
  outcome: (c: string, criterion: string, met: boolean, note: string) => ["outcome", "set", criterion, met ? "met" : "not_met", "--change", c, "--note", note],
  dismiss: (signal: string, reason: string) => ["signal", "dismiss", signal, "--reason", reason],
};

export type Verdict = "code_wrong" | "test_wrong" | "spec_ambiguous";

/** 新需求建议（候选）：评审页和列表上的操作（3.9）。 */
export const candidateArgv = {
  show: (c: string) => ["candidate", "show", c],
  questions: (c: string) => ["open-question", "list", "--candidate", c],
  resolveText: (c: string, question: string, text: string) => ["open-question", "resolve", question, "--candidate", c, "--text", text],
  resolveOption: (c: string, question: string, n: number) => ["open-question", "resolve", question, "--candidate", c, "--option", String(n)],
  approve: (ids: string[]) => ["candidate", "approve", ...ids],
  approveLane: (c: string, lane: DraftLane, reason: string): string[] | null => (reason.trim() ? ["candidate", "approve", c, "--lane", lane, "--reason", reason.trim()] : null),
  reject: (c: string, reason: string): string[] | null => (reason.trim() ? ["candidate", "reject", c, "--reason", reason.trim()] : null),
  /** 留下 keep，把 absorb 并进去 */
  merge: (keep: string, absorb: string) => ["candidate", "merge", keep, absorb],
};

/** 会动线上的命令：发布、回滚。 */
export function isRelease(args: string[]): boolean {
  return (args[0] === "deploy" || args[0] === "rollback") && args[1] === "run";
}

/** 同意修改请求时界面上不强制填理由，带上这句固定的说明（9.13：引擎要求同意也写理由）。 */
export const CR_ACCEPT_REASON = "在工作台上同意，按修改请求里建议的改动修改";
/** 恢复时没写说明就带上这句（引擎要求 --reason）。 */
export const RESUME_REASON = "在工作台上点了恢复";
/** 验收时点“达成”、没写说明就带上这句（引擎要求有依据）。 */
export const MET_NOTE = "人验收通过，没有另写说明";
/** 点“允许改某个文件”时没写回答就带上这句。 */
export const ALLOW_TEXT = "允许，按方案继续";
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
  /** 第二个文字框，可以不写，一行一条（裁决引用的条款） */
  list?: { label: string };
  /** 要照原样看清楚的内容：提交、命令 */
  facts?: { label: string; text: string; code?: boolean }[];
  confirm: string;
  danger: boolean;
}

export interface DialogExtra {
  crTarget?: string | null;
  /** 发布审核单：发布、回滚的确认框要写明提交和命令，没读到就不给确认框 */
  sheet?: ReleaseSheet | null;
  item?: InboxItem | null;
}

const hours = (secs: number) => (secs % 3600 === 0 ? `${secs / 3600} 小时` : `${Math.round(secs / 60)} 分钟`);

/** 发布、回滚运行中关掉应用、断电会怎样：两个确认框都写。 */
function whileRunning(sheet: ReleaseSheet, what: string): string {
  return `${what}由引擎运行，每一步最多 ${hours(sheet.step_timeout_seconds)}。运行中关掉这个应用不会打断它，再打开时看引擎记下的结果；电脑关机、断电会让它停在一半，线上要你自己确认。`;
}

export function dialogFor(action: ActionId, c: ChangeStatus, extra: DialogExtra = {}): DialogSpec | null {
  const doc = DOC_TITLES[c.stage] ?? stageName(c.stage);
  const sheet = extra.sheet ?? null;
  switch (action) {
    case "submit-approve":
      return {
        action,
        title: "提交并批准需求？",
        lines: ["先提交需求阶段（引擎运行自动检查，没通过就停在这里），再用你的密钥签名批准。签名绑定这时的需求文档。", "批准之后 AI 接着往下做。"],
        field: null,
        choices: null,
        confirm: "提交并批准",
        danger: false,
      };
    case "approve-release":
      if (!sheet?.commit || !sheet.plan) return null;
      return {
        action,
        title: "批准发布？",
        facts: [{ label: "提交", text: sheet.commit, code: true }, ...planFacts(sheet)],
        lines: ["引擎先把发布前检查再运行一遍（全部测试、回滚演练），可能要几分钟。通过了就签名，确认只对这个提交有效。", "批准只是确认，不会发布。之后由你点“执行发布”。"],
        field: null,
        choices: null,
        confirm: "批准发布",
        danger: false,
      };
    case "withdraw-release":
      return {
        action,
        title: "撤回发布确认？",
        lines: ["线上没有变化。需求回到准备发布，AI 按你写的理由处理，之后要重新确认发布。"],
        field: { label: "为什么撤回（必填）", required: true },
        choices: null,
        confirm: "撤回确认",
        danger: false,
      };
    case "deploy":
      if (!sheet?.commit || !sheet.plan?.deploy?.command) return null;
      return {
        action,
        title: "执行发布？",
        facts: [{ label: "提交", text: sheet.commit, code: true }, ...planFacts(sheet)],
        lines: [
          "这会改变线上。命令由项目提供，用你电脑上的发布凭据执行。",
          "发布命令或者发布后检查失败时，引擎马上运行上面的回滚命令，再来找你决定。回滚也失败时，引擎记一次事故，发起紧急修复。",
          whileRunning(sheet, "发布"),
        ],
        field: null,
        choices: null,
        confirm: "执行发布",
        danger: true,
      };
    case "rollback": {
      const command = sheet?.plan?.rollback?.command;
      if (!sheet?.live || !command) return null;
      const loss = sheet.plan?.rollback?.data_loss;
      return {
        action,
        title: "手动回滚？",
        facts: [
          { label: "要撤下的提交", text: String(sheet.live.commit ?? sheet.commit ?? ""), code: true },
          { label: "回滚命令", text: command, code: true },
          ...(loss ? [{ label: "会丢的数据", text: String(loss) }] : []),
        ],
        lines: [
          "线上会回到这次发布之前的版本。回滚命令由项目提供，用你电脑上的发布凭据执行。",
          "回滚成功后这个需求回到发布阶段、停住，等你决定再发布一次还是退回重做。回滚失败时线上的状态不确定，引擎记一次事故，发起紧急修复。",
          whileRunning(sheet, "回滚"),
        ],
        field: { label: "为什么回滚（必填）", required: true },
        choices: null,
        confirm: "执行回滚",
        danger: true,
      };
    }
    case "retry-release":
      return {
        action,
        title: "再发布一次？",
        lines: ["这一步不会发布：需求先恢复到等你执行发布，你再点“执行发布”，那时会再确认一次。", "原来的发布确认已经失效的（例如按策略自动确认的），要重新检查、重新批准发布。"],
        field: { label: "查明的原因（必填）", required: true, placeholder: "例如：发布后检查的地址写错了，已经改好" },
        choices: null,
        confirm: "恢复到等待发布",
        danger: false,
      };
    case "code-wrong":
    case "test-wrong":
    case "spec-ambiguous": {
      const test = extra.item?.detail?.disputed_test ?? "这个测试";
      const spec = VERDICTS[action];
      return {
        action,
        title: spec.title,
        lines: [spec.after(test)],
        field: { label: "理由（必填）", required: true },
        list: { label: "依据的条款（可以不写，一行一条），例如：spec.md AC-2" },
        choices: spec.retarget,
        confirm: spec.confirm,
        danger: false,
      };
    }
    case "dismiss": {
      const incident = extra.item?.type === "incident";
      return {
        action,
        title: incident ? "这是误报，忽略这次事故？" : "忽略这条提醒？",
        lines: incident
          ? ["只关掉这条事故，线上不会有任何变化。线上真的有问题时不要忽略：先回滚，或者提一个修复的需求。"]
          : ["这条提醒不再列在等你处理里。只是关掉提醒，不改变需求的状态。"],
        field: { label: incident ? "为什么是误报（必填）" : "怎么处理的（必填）", required: true },
        choices: null,
        confirm: "忽略",
        danger: false,
      };
    }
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

function planFacts(sheet: ReleaseSheet): NonNullable<DialogSpec["facts"]> {
  const p = sheet.plan;
  const rows: [string, string | undefined][] = [
    ["发布命令", p?.deploy?.command],
    ["发布后检查", p?.verify?.command],
    ["失败时的回滚命令", p?.rollback?.command],
  ];
  return rows.flatMap(([label, text]) => (text ? [{ label, text, code: true }] : []));
}

/** 测试争议的三种裁决（引擎的 cr arbitrate）：按钮、之后会怎样。 */
export const VERDICTS: Record<
  "code-wrong" | "test-wrong" | "spec-ambiguous",
  { verdict: Verdict; title: string; confirm: string; after: (test: string) => string; retarget: { value: string; label: string }[] | null }
> = {
  "code-wrong": {
    verdict: "code_wrong",
    title: "代码错了？",
    confirm: "代码错了",
    after: (t) => `测试不动，写代码的 AI 改实现，直到 ${t} 通过。修复次数重置一次。`,
    retarget: null,
  },
  "test-wrong": {
    verdict: "test_wrong",
    title: "测试错了？",
    confirm: "测试错了",
    after: (t) => `写测试的 AI 改 ${t}，写代码的 AI 等它改好再接着做。`,
    retarget: null,
  },
  "spec-ambiguous": {
    verdict: "spec_ambiguous",
    title: "方案没写清楚？",
    confirm: "方案没写清楚",
    after: () => "转成一个修改请求：先把方案写清楚，再改代码和测试。改接口契约、功能方案的，还要你再同意一次。",
    retarget: [
      { value: "tech-plan", label: "技术方案没写清楚" },
      { value: "contract", label: "接口契约没写清楚" },
      { value: "spec", label: "功能方案没写清楚" },
    ],
  },
};

/** 确认框里填的内容 → 命令的参数。必填没填、单选没选时返回 null（确认按钮不可点）。list 是第二个文字框（一行一条）。 */
export function dialogArgs(
  spec: DialogSpec,
  c: { change_id: string },
  text: string,
  choice: string | null,
  extra: { cr?: string | null; signal?: string | null; list?: string } = {},
): string[] | null {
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
    case "submit-approve":
      return argv.submit(id); // 通过之后界面接着发 approve
    case "approve-release":
      return argv.approve(id);
    case "withdraw-release":
      return argv.reject(id, reason);
    case "deploy":
      return argv.deploy(id);
    case "rollback":
      return argv.rollback(id, reason);
    case "retry-release":
      return argv.resume(id, reason);
    case "code-wrong":
    case "test-wrong":
    case "spec-ambiguous": {
      const cites = (extra.list ?? "").split("\n").map((x) => x.trim()).filter(Boolean);
      return extra.cr ? argv.arbitrate(id, extra.cr, VERDICTS[spec.action].verdict, choice, cites, reason) : null;
    }
    case "dismiss":
      return extra.signal ? argv.dismiss(extra.signal, reason) : null;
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
  const setup = setupResult(args, out) ?? releaseResult(args, out, [...notes, ...tail]) ?? candidateResult(args, out, tail);
  if (setup) return setup;
  if (!out.ok) {
    if (cmd === "approve" || cmd === "submit") {
      const failed = failedChecks(o.checks);
      return { tone: "warn", text: `${cmd === "submit" ? "没有提交" : "没有批准"}：自动检查有 ${failed.length} 项没通过`, lines: [...failed, ...tail] };
    }
    return { tone: "warn", text: "引擎没有做这件事", lines: [...notes, ...tail, ...(out.stderr ? [out.stderr] : [])] };
  }
  let text = "做完了";
  let lines = notes;
  if (cmd === "approve" && args.includes("--withdraw")) text = "已撤回签名，回到等你批准";
  else if (cmd === "approve" && o.rereview) {
    text = "已签名。审查者会再看一遍 AI 改过的地方，通过后自动进入下一阶段，不用等在这里";
    lines = [];
  } else if (cmd === "approve") text = o.state === "awaiting_release" ? "已批准发布，等你点“执行发布”" : `已批准，进入${stageName(o.stage)}`;
  else if (cmd === "submit") text = o.state === "awaiting_approval" ? "已提交，等你批准" : "已提交";
  else if (cmd === "reject" && o.withdrawn) text = "已撤回发布确认，线上没有变化";
  else if (cmd === "outcome") text = o.state === "done" ? "全部验收完了，这个需求关闭了" : `${args[2]} 已记为${args[3] === "met" ? "达成" : "没达成"}，请接着验收剩下的`;
  else if (cmd === "signal") text = "已忽略";
  else if (cmd === "reject") {
    const then = o.stage === "plan" ? "" : "，AI 会按你的理由改"; // 由人提的需求停在需求阶段，没有角色在改，等人接着讨论
    text = `${o.withdrew_signature ? "已撤回签名并退回修改" : "已退回修改"}${then}`;
  }
  else if (cmd === "open-question") {
    const left: string[] = Array.isArray(o.left) ? o.left : [];
    text = left.length ? `已回答“${o.answer}”。还有 ${left.length} 个问题没回答` : `已回答“${o.answer}”。问题都答完了`;
  } else if (cmd === "answer" && args.includes("--allow-write")) {
    text = o.state === "blocked" ? "已允许。变更还停着，看还有什么等你处理" : "已允许，AI 接着做";
    lines.push("改的是 aipm.yaml 里的角色权限，还没有提交到主干。");
  } else if (cmd === "answer") text = o.state && o.state !== "blocked" ? "已发送回答，AI 接着做" : "已发送回答";
  else if (cmd === "cr" && args[1] === "arbitrate") text = args.includes("spec_ambiguous") ? "已裁决，改成了一条修改请求，接着等你决定同不同意" : "已裁决，AI 按你的结论接着做";
  else if (cmd === "cr") text = args.includes("--accept") ? "已同意修改请求" : "已回复不同意，AI 按原方案接着做";
  else if (cmd === "suspend") {
    const running = Array.isArray(o.running_sessions) ? o.running_sessions.length : 0;
    text = running ? `已暂缓。还有 ${running} 个会话在跑，跑完这一次就停` : "已暂缓";
  } else if (cmd === "resume" && o.state === "awaiting_release") text = "已恢复，等你点“执行发布”。线上还没有变化";
  else if (cmd === "resume") text = o.suspended === false ? "已恢复，回到暂缓之前的状态" : "已恢复，AI 接着做";
  else if (cmd === "regress") text = `已退回${stageName(o.stage)}阶段`;
  else if (cmd === "cancel") text = "已废弃";
  else if (cmd === "check") text = o.passed ? "自动检查通过" : "自动检查没通过";
  return { tone: out.unpushed ? "warn" : "ok", text, lines: [...lines, ...tail] };
}

/** 发布、回滚做完之后。失败也是“做过了”：说清楚线上是什么状态，引擎的说明照原样列出。 */
function releaseResult(args: string[], out: ActOutcome, lines: string[]): ResultView | null {
  if (!isRelease(args)) return null;
  const o = out.output ?? {};
  const urgent = o.urgent ? [`引擎记了一次事故${o.urgent.signal ? ` ${o.urgent.signal}` : ""}${o.urgent.hotfix ? `，发起了紧急修复 ${o.urgent.hotfix}` : ""}。`] : [];
  const all = [...urgent, ...lines, ...(out.ok || !out.stderr ? [] : [out.stderr])];
  if (args[0] === "deploy") {
    if (out.ok && o.deployed !== false) return { tone: out.unpushed ? "warn" : "ok", text: "发布成功，发布后检查通过。进入上线观察", lines: all };
    return { tone: "danger", text: o.urgent ? "发布失败，回滚也没有成功：线上的状态不确定" : "发布没有成功", lines: all };
  }
  if (out.ok && o.rolled_back !== false) return { tone: out.unpushed ? "warn" : "ok", text: "已回滚，线上回到这次发布之前的版本", lines: all };
  return { tone: "danger", text: "回滚没有成功：线上的状态不确定，先到线上看一眼", lines: all };
}

/** 新需求建议：批准（可能一次几条，部分做成）、否决、合并。 */
function candidateResult(args: string[], out: ActOutcome, tail: string[]): ResultView | null {
  const [cmd, sub] = args;
  if (cmd !== "candidate") return null;
  const o = out.output ?? {};
  if (sub === "reject") return { tone: out.unpushed ? "warn" : "ok", text: `已否决 ${args[2]}`, lines: tail };
  if (sub === "merge") return { tone: out.unpushed ? "warn" : "ok", text: `已把 ${args[3]} 并进 ${args[2]}，AI 会重新起草 ${args[2]} 的需求文档`, lines: tail };
  const rows: Record<string, any>[] = Array.isArray(o.results) ? o.results : [];
  const done = rows.filter((r) => r.ok);
  const lines = rows.map((r) => {
    if (r.ok) return `${r.candidate} → ${r.change_id}，进入${stageName(r.stage)}`;
    const why = r.reason ?? r.error ?? failedChecks(r.check?.gates).join("；");
    const next = Array.isArray(r.next) && r.next.length ? `。接下来：${r.next.join("；")}` : "";
    return r.partial ? `${r.candidate}：变更 ${r.change_id} 建了，但没有做完：${why}${next}` : `${r.candidate} 没有批准：${why}${next}`;
  });
  const text = done.length === rows.length ? `已批准 ${done.length} 条，AI 开始做` : done.length ? `批准了 ${done.length} 条，${rows.length - done.length} 条没有批准` : "没有批准";
  return { tone: done.length === rows.length && out.ok && !out.unpushed ? "ok" : "warn", text, lines: [...lines, ...tail] };
}

/** 接入项目和设置页的命令（第三批）：init、config set、config approver、config env、doctor isolation。别的返回 null。 */
function setupResult(args: string[], out: ActOutcome): ResultView | null {
  const o = out.output ?? {};
  const [cmd, sub, op] = args;
  const next: string[] = typeof o.next === "string" && o.next ? [o.next] : [];
  if (cmd === "onboard" && sub === "start") return { tone: "ok", text: o.started === false ? "已经在做了" : "记下了，一般一分钟之内开始", lines: [] };
  if (cmd === "config" && sub === "set") {
    const value = o.value === "" || o.value == null ? "（空）" : String(o.value);
    return o.changed === false ? { tone: "ok", text: `已经是 ${value}，没有改动`, lines: [] } : { tone: "ok", text: `已改成 ${value}`, lines: next };
  }
  if (cmd === "config" && sub === "approver") {
    const name = String(o.approver?.name ?? "");
    const text = op === "add" ? `已登记审批人 ${name}` : op === "remove" ? `已删掉审批人 ${name}` : op === "rename" ? `已改名为 ${name}` : `已改审批人 ${name}`;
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
