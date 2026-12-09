// 接入项目（docs/design/03-workbench.md 第 2 节）和设置页（9.12、画布 Onboard / Settings）：每一步运行哪条 aipm 命令，
// 引擎的输出在界面上怎么说。参数的写法和命令层的白名单（src-tauri/core/src/engine.rs）一一对应；能不能改由引擎判断
// （分支存不存在、公钥对不对、是不是最后一个能批准的人），客户端照样发出命令，引擎拒绝时显示它的原话。
import type { Approver, ClaudeTokenStatus, ConfigGet, ConfigItem, DoctorIsolation, DoctorSigning, InitCheck, ScheduleStatus, SigningKeyInfo } from "../engine/types";

export type Tone = "ok" | "warn" | "danger" | "muted";

// ---------- 参数 ----------

export type ScalarKey = "base_branch" | "agents.command" | "commands.test" | "commands.test_report";

export const setupArgv = {
  initCheck: () => ["init", "--check"],
  init: () => ["init"],
  configGet: () => ["config", "get"],
  doctorSigning: () => ["doctor", "signing"],
  doctorIsolation: () => ["doctor", "isolation"],
  /** 空的不发（要清空直接改 aipm.yaml，引擎也这么要求） */
  configSet: (key: ScalarKey, value: string): string[] | null => {
    const v = value.trim();
    return v ? ["config", "set", key, v] : null;
  },
  /** 没有变异检查命令时，新增函数的测试算不算数（test_evidence.mutation） */
  mutation: (v: "required" | "off") => ["config", "set", "test_evidence.mutation", v],
  approverAdd: (name: string, publicKey: string, can: string[]) => [
    "config",
    "approver",
    "add",
    "--name",
    name.trim(),
    "--public-key",
    publicKey.trim(),
    "--can",
    can.join(","),
  ],
  /** 换公钥、改权限，或两样一起；都没有时 null */
  approverUpdate: (name: string, change: { publicKey?: string | null; can?: string[] | null }): string[] | null => {
    const args = ["config", "approver", "update", "--name", name.trim()];
    if (change.publicKey) args.push("--public-key", change.publicKey.trim());
    if (change.can?.length) args.push("--can", change.can.join(","));
    return args.length > 5 ? args : null;
  },
  approverRename: (name: string, to: string) => ["config", "approver", "rename", "--name", name.trim(), "--to", to.trim()],
  approverRemove: (name: string) => ["config", "approver", "remove", "--name", name.trim()],
};

// ---------- 名字和权限 ----------

/** 审批人的名字：字母、数字和 . _ @ -，字母或数字开头（引擎的 signing.NAME）。界面上先提示，最终由引擎判断。 */
export function isApproverName(s: string): boolean {
  return /^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$/.test(s.trim());
}

/** 审批人能做的事，界面上的叫法（引擎的 signing.ACTIONS；02-engine.md 第 15 节） */
export const CAN_NAMES: Record<string, string> = {
  all: "全部",
  approve: "批准",
  reject: "退回",
  deploy: "发布",
  rollback: "回滚",
  resume: "恢复",
  regress: "退回阶段",
  cancel: "废弃",
  lane: "改通道",
  outcome: "评估成功标准",
  candidate: "新需求建议",
  signal: "忽略信号",
  cr: "裁决修改请求",
  task: "改任务状态",
  hotfix: "紧急修复",
  review: "裁决审查意见",
  answer: "回答问题",
  "open-question": "回答待定问题",
  suspend: "暂缓",
};

const STAGE_NAMES: Record<string, string> = { plan: "需求", design: "功能方案", architect: "技术方案", develop: "开发", deploy: "发布", maintain: "上线观察" };

export function canText(can: string[] | undefined): string {
  const list = can?.length ? can : ["all"];
  return list
    .map((c) => {
      const [action, stage] = c.split(":");
      const name = CAN_NAMES[action] ?? action;
      return stage ? `${name}${STAGE_NAMES[stage] ?? stage}` : name;
    })
    .join("、");
}

/** 输入框里的权限：逗号、顿号、空白隔开都行，去掉重复。 */
export function parseCan(text: string): string[] {
  const out: string[] = [];
  for (const t of text.split(/[\s,，、]+/)) if (t && !out.includes(t)) out.push(t);
  return out;
}

/** 公钥的简写：类型和最后几位（ssh-ed25519 …k3Qa）。 */
export function shortKey(key: string): string {
  const [kind = "", body = ""] = key.trim().split(/\s+/);
  const tail = body.replace(/=+$/, "").slice(-4);
  return `${kind} …${tail}`;
}

/** 名单里哪一项是这把公钥（比类型和 base64，不比注释）。 */
export function approverWithKey(approvers: Approver[], publicKey: string | null | undefined): Approver | undefined {
  if (!publicKey) return undefined;
  const core = (k: string) => k.trim().split(/\s+/).slice(0, 2).join(" ");
  return approvers.find((a) => core(a.key) === core(publicKey));
}

// ---------- 第 1 步：项目目录 ----------

export interface FolderView {
  tone: Tone;
  status: string;
  repo: string | null;
  problems: string[];
  notes: string[];
}

export function folderView(c: InitCheck): FolderView {
  const repo = c.git.repo && c.git.commits ? `Git 仓库，主干是 ${c.base_branch ?? "（没有检出分支）"}` : null;
  if (!c.ok) return { tone: "danger", status: "还不能接入", repo, problems: c.problems, notes: c.notes };
  return { tone: "ok", status: c.initialized ? "已接入" : "已识别", repo, problems: [], notes: c.notes };
}

// ---------- 第 2 步、设置页：项目配置 ----------

export interface PendingView {
  title: string;
  text: string;
}

/** “还没提交到主干”（9.12）：文件里改了、主干上还不是这样的，CI 和别的机器按主干上的运行。 */
export function pendingView(cfg: ConfigGet): PendingView | null {
  if (cfg.trunk_problem)
    return {
      title: "项目配置还没提交到主干",
      text: `${cfg.trunk_problem}。现在只在这台电脑上生效：把 aipm.yaml（接入时还有 lanes.yaml、prompts/、.gitignore）提交到主干，CI 和别的机器才按它运行；审批人名单照样要经过主干的评审。`,
    };
  const n = cfg.pending.length;
  if (!n) return null;
  return {
    title: `有 ${n} 项改动还没提交到主干`,
    text: "只在这台电脑上生效。要在 CI 和别的机器上生效，把 aipm.yaml 的改动提交到主干；审批人名单的改动照样要经过主干的评审。",
  };
}

function valueText(v: unknown): string {
  if (Array.isArray(v)) return v.map((a: Approver | string) => (typeof a === "string" ? a : a?.name)).join("、") || "（空）";
  return v === "" || v == null ? "（空）" : String(v);
}

/** 一项的值和主干上不一样时的说明。 */
export function trunkNote(item: ConfigItem): string | null {
  if (item.same !== false) return null;
  return `主干上还是“${valueText(item.trunk)}”：CI 和别的机器仍按旧值运行`;
}

export const CONFIG_HINTS: Record<ScalarKey, string> = {
  base_branch: "每个需求的分支都从它切出，发布也合到它上面",
  "agents.command": "启动 AI 会话用的命令，要一行；claude 不在 PATH 上时写完整路径",
  "commands.test": "开发和发布前的检查都用它，退出码 0 算通过",
  "commands.test_report": "只跑指定的测试文件，把每个用例的结果写成 JUnit XML：引擎把 {tests} 换成测试文件、{report} 换成结果文件。不填的话，每个需求都会停在开发的检查（V7）",
};

/** 按测试命令猜逐个用例的命令。只认 pytest（保留前面的环境变量和解释器）；别的框架写法不一，由人填。 */
export function suggestTestReport(test: string | null | undefined): string | null {
  const m = /^(.*?\bpytest)(?=\s|$)/.exec((test ?? "").trim());
  return m && !/[;&|]/.test(m[1]) ? `${m[1]} -q --junitxml={report} {tests}` : null;
}

export interface MutationView {
  /** 新增函数的测试会不会被 V7 挡住 */
  blocks: boolean;
  text: string;
  detail: string;
  value: "required" | "off";
}

/** 变异检查：项目有命令就用它；没有时要人决定放弃还是去配。引擎没有这一项（旧版）时 null。 */
export function mutationView(cfg: ConfigGet): MutationView | null {
  const item = cfg.items["test_evidence.mutation"];
  if (!item) return null;
  const off = item.value === false || item.value === "off";
  const command = cfg.items["commands.mutation"]?.value;
  const value = off ? "off" : "required";
  if (command) return { blocks: false, value, text: "配了变异检查命令", detail: command };
  if (off)
    return { blocks: false, value, text: "没有变异检查，已经放弃这一项核对", detail: "新增函数的测试只看改动之后通不通过。断言写得太松（什么都能通过）的，引擎查不出来，靠审查的 AI 和你看。" };
  return {
    blocks: true,
    value,
    text: "没有变异检查命令：新增函数的需求会停在开发的检查（V7）",
    detail: "引擎要确认测试真的检验了新代码，需要项目提供一条变异检查命令（aipm.yaml 的 commands.mutation）。没有的话，可以在这里放弃这一项核对，代价是查不出断言太松的测试。",
  };
}

/** 接入的第 2 步还差什么（审批人、Agent 启动命令、测试命令；主干分支 init 已经填了）。 */
export function configMissing(cfg: ConfigGet): string[] {
  const missing: string[] = [];
  if (!cfg.items["approvals.approvers"].value?.length) missing.push("审批人");
  if (!cfg.items["agents.command"].value) missing.push("启动 AI 的命令");
  if (!cfg.items["commands.test"].value) missing.push("测试命令");
  if (cfg.items["commands.test_report"] && !cfg.items["commands.test_report"].value) missing.push("逐个用例的测试命令");
  if (mutationView(cfg)?.blocks) missing.push("变异检查的决定");
  return missing;
}

// ---------- 第 3 步、设置页：环境检查 ----------

export interface CheckLine {
  tone: Tone;
  text: string;
  detail: string | null;
}

export function gitLine(c: InitCheck | null): CheckLine {
  if (!c) return { tone: "muted", text: "Git：还没检查", detail: null };
  if (!c.git.available) return { tone: "danger", text: "没有找到 git 命令", detail: c.problems[0] ?? null };
  return { tone: "ok", text: `Git 可以用（${c.git.version ?? "git"}）`, detail: null };
}

const SOURCE_TEXT: Record<SigningKeyInfo["source"], string> = {
  env: "启动工作台时的环境变量 AIPM_SIGNING_KEY（优先于设置里选的）",
  engine: "AIPM_WORKBENCH_ENGINE 里写的 AIPM_SIGNING_KEY（优先于设置里选的）",
  settings: "设置里选的",
  none: "还没选",
};

export function keySourceText(k: SigningKeyInfo | null): string {
  return k ? SOURCE_TEXT[k.source] : "";
}

export function signingLine(d: DoctorSigning | null, key: SigningKeyInfo | null): CheckLine {
  if (key && key.source === "none" && (!d || !d.key))
    return { tone: "warn", text: "还没选签名用的密钥", detail: "人的动作（批准、退回、回答……）都要用登记过的 SSH 密钥签名：选你的 SSH 私钥文件" };
  if (!d) return { tone: "muted", text: "签名：还没检查", detail: null };
  if (!d.enabled) return { tone: "warn", text: "没有启用签名（approvals.signing: off）", detail: "人的操作不签名，只用于试用" };
  if (d.ok) return { tone: "ok", text: `签名可以用：登记的是 ${d.name}（${canText(d.can)}）`, detail: d.key };
  return { tone: "danger", text: "签名用不了", detail: d.problem };
}

const PURPOSE: Record<string, string> = { check: "检查命令", session: "AI 会话" };

export function isolationLine(d: DoctorIsolation | null): CheckLine & { lines: string[] } {
  if (!d) return { tone: "muted", text: "AI 会话的隔离：还没检查", detail: null, lines: [] };
  const lines: string[] = [];
  for (const r of d.results) {
    if (r.ok) {
      lines.push(`${PURPOSE[r.purpose] ?? r.purpose}：通过（${r.mechanism ?? "无"}）`);
      continue;
    }
    const failed = r.items.filter((x) => !x.ok && x.expect !== "info").map((x) => x.title + (x.detail ? `：${x.detail}` : ""));
    lines.push(`${PURPOSE[r.purpose] ?? r.purpose}：没通过。${failed.length ? failed.join("；") : r.why}`);
  }
  const head = d.configured ? null : "aipm.yaml 没有 isolation 这一节，现在不在隔离里运行；上面是按开启之后的默认规则试的";
  return {
    tone: d.ok ? "ok" : "warn",
    text: d.ok ? "AI 会话的隔离自检通过" : "AI 会话的隔离自检没通过",
    detail: head ?? (d.ok ? null : d.mode === "required" ? "isolation.mode 是 required：没通过时检查命令不运行、会话不启动" : null),
    lines,
  };
}

/** 发布凭据：引擎现在没有登记“发布要哪些凭据”的地方，查不了（README“引擎输出的缺口”）。 */
export const RELEASE_LINE: CheckLine = {
  tone: "muted",
  text: "发布凭据：这里查不了",
  detail:
    "引擎不登记发布要用哪些凭据（发布命令写在每个需求的发布方案里，凭据由运行发布的环境提供）。不影响开发；发布前在运行发布的地方配好。定时任务里不带凭据，按策略的自动发布要另外配",
};

// ---------- 第 4 步、设置页：定时任务 ----------

export function scheduleTone(s: ScheduleStatus | null): Tone {
  if (!s) return "muted";
  if (s.state === "installed") return "ok";
  if (s.state === "not_installed" || s.state === "unsupported") return "muted";
  return "warn";
}

export function scheduleDetail(s: ScheduleStatus): string | null {
  if (s.state === "unsupported" || s.state === "not_installed") return null;
  const parts = [s.job_state ? `launchd：${s.job_state}` : null, s.last_exit ? `上次退出码 ${s.last_exit}` : null].filter(Boolean);
  return parts.length ? parts.join("，") : null;
}

// ---------- 接入的四步，每一步的状态 ----------

export interface StepState {
  tone: Tone;
  text: string;
}

export function configStep(cfg: ConfigGet | null): StepState {
  if (!cfg) return { tone: "muted", text: "接入之后填" };
  const missing = configMissing(cfg);
  return missing.length ? { tone: "warn", text: `还差${missing.join("、")}` } : { tone: "ok", text: "填好了" };
}

/** 发布凭据那一行查不了，不算在里面。 */
export function envStep(lines: CheckLine[]): StepState {
  const checks = lines.filter((l) => l !== RELEASE_LINE);
  if (checks.every((l) => l.tone === "muted")) return { tone: "muted", text: "还没检查" };
  const bad = checks.filter((l) => l.tone === "danger" || l.tone === "warn").length;
  if (bad) return { tone: "warn", text: `有 ${bad} 项要注意` };
  const unchecked = checks.filter((l) => l.tone === "muted").length;
  return unchecked ? { tone: "muted", text: `有 ${unchecked} 项还没检查` } : { tone: "ok", text: "都通过了" };
}

// ---------- 第四批：隔离的两个开关 ----------

/** 真实运行的推荐（生产）配置：隔离用不上就不运行，会话里由引擎的隔离代替 Claude Code 自己的沙箱。 */
export const ISOLATION_RECOMMENDED = "隔离用不上就不运行；由引擎的隔离代替 Claude Code 自己的沙箱";

export const isolationArgv = {
  mode: (m: "required" | "warn") => ["config", "set", "isolation.mode", m],
  replace: (on: boolean) => ["config", "set", "isolation.session.replace_claude_sandbox", on ? "true" : "false"],
};

export interface IsolationView {
  supported: boolean;
  configured: boolean;
  mode: { value: string | null; tone: Tone; text: string; detail: string | null };
  replace: { value: boolean | null; tone: Tone; text: string; detail: string | null };
  recommended: boolean;
  /** 改成推荐配置要运行的命令 */
  toRecommended: string[][];
}

export function isolationView(cfg: ConfigGet): IsolationView {
  const m = cfg.items["isolation.mode"];
  const r = cfg.items["isolation.session.replace_claude_sandbox"];
  const supported = m !== undefined && r !== undefined;
  const mode = m?.value ?? null;
  const replace = r?.value ?? null;
  // 写了 isolation 这一节却没写 mode 时引擎按 required；两项都没有多半是没有这一节（旧项目：不隔离）
  const configured = mode != null || replace != null;
  const effective = mode ?? (configured ? "required" : null);
  const toRecommended: string[][] = [];
  if (effective !== "required" || mode == null) toRecommended.push(isolationArgv.mode("required"));
  if (replace !== true) toRecommended.push(isolationArgv.replace(true));
  const trunk = (item: ConfigItem<unknown> | undefined) => (item && item.same === false ? `主干上是 ${String(item.trunk ?? "没写")}，改动还没提交到主干` : null);
  return {
    supported,
    configured,
    mode: {
      value: effective,
      tone: effective === "required" ? "ok" : "warn",
      text:
        effective === "required"
          ? "隔离开着：隔离用不上时检查命令不运行、会话不启动"
          : effective === "warn"
            ? "隔离开着，但用不上时照常运行（写明没有隔离）"
            : "没有隔离：aipm.yaml 没有 isolation 这一节，AI 写的代码以你的身份运行",
      detail: trunk(m) ?? "isolation.mode",
    },
    replace: {
      value: replace,
      tone: replace === true ? "ok" : "warn",
      text:
        replace === true
          ? "会话里由引擎的隔离代替 Claude Code 自己的命令沙箱"
          : `${replace == null ? "没写，按不代替：" : ""}会话里保留 Claude Code 自己的命令沙箱。它开着时和引擎的隔离套不上，会话起不来`,
      detail: trunk(r) ?? "isolation.session.replace_claude_sandbox",
    },
    recommended: toRecommended.length === 0,
    toRecommended,
  };
}

// ---------- Claude 登录令牌 ----------

/** 引擎的会话从这个环境变量拿令牌；aipm.yaml 的 agents.env 里只列这个名字。 */
export const CLAUDE_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN";

export const claudeTokenArgv = {
  add: () => ["config", "env", "add", CLAUDE_TOKEN_ENV],
  remove: () => ["config", "env", "remove", CLAUDE_TOKEN_ENV],
};

/** 粘贴的像不像令牌（和命令层的 keychain::check_token 一样）：先提示，最终由命令层判断。 */
export function looksLikeToken(text: string): boolean {
  return /^[A-Za-z0-9._][A-Za-z0-9._-]{19,399}$/.test(text.trim());
}

export interface ClaudeTokenView {
  stored: CheckLine;
  env: CheckLine;
  canAdd: boolean;
  canRemove: boolean;
  /** 定时任务要重新安装才带得上令牌；不用时 null */
  schedule: string | null;
}

export function claudeTokenView(status: ClaudeTokenStatus | null, cfg: ConfigGet, schedule: ScheduleStatus | null): ClaudeTokenView {
  const notes = [status?.in_env ? `启动工作台的环境里有 ${CLAUDE_TOKEN_ENV}：讨论用它，不读钥匙串` : null, status?.problem].filter(Boolean);
  const stored: CheckLine = {
    tone: !status || !status.supported ? "muted" : status.stored ? "ok" : "warn",
    text: !status ? "令牌：还没检查" : !status.supported ? "这个系统上不能存进钥匙串" : status.stored ? "已存在钥匙串" : "没有",
    detail: notes.length ? notes.join("。") : null,
  };

  const item = cfg.items["agents.env"];
  const names = Array.isArray(item?.value) ? item.value.map(String) : [];
  const exact = names.includes(CLAUDE_TOKEN_ENV);
  const prefix = names.find((n) => n.endsWith("*") && CLAUDE_TOKEN_ENV.startsWith(n.slice(0, -1)));
  const listed = exact || prefix !== undefined;
  const env: CheckLine = !item
    ? { tone: "warn", text: "引擎版本太旧，读不到 agents.env", detail: null }
    : listed
      ? { tone: "ok", text: exact ? `agents.env 里列了 ${CLAUDE_TOKEN_ENV}` : `agents.env 里的 ${prefix} 包括 ${CLAUDE_TOKEN_ENV}`, detail: trunkNote(item) }
      : { tone: "warn", text: `agents.env 里没有 ${CLAUDE_TOKEN_ENV}`, detail: "没列的话引擎不把令牌交给会话。只列名字，令牌不写进 aipm.yaml" };
  return {
    stored,
    env,
    canAdd: !!item && !listed,
    canRemove: exact,
    schedule: schedule?.state === "outdated" ? "定时任务要重新安装一次，才会从钥匙串读令牌：在“定时任务”那里点“重新安装”。" : null,
  };
}
