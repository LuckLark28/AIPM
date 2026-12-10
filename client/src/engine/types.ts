// 引擎 --json 输出里客户端用到的字段。字段的含义见 docs/design/02-engine.md 第 27、28、30 节；
// 这里只声明用到的部分，别的字段原样留在对象里。

export interface DiscussOffer {
  allowed: boolean;
  role: string | null;
  stage: string | null;
  read_only: boolean;
  reason: string | null;
}

export interface InboxItem {
  type: string;
  key: string;
  change_id: string | null;
  title: string;
  text: string | null;
  lane: string | null;
  stage: string | null;
  state: string | null;
  since: string | null;
  waiting_seconds: number | null;
  commands: string[];
  incident_fix: boolean;
  rank: number;
  detail: Record<string, any> | null;
  discussion: unknown;
  discuss: DiscussOffer | null;
}

export interface DispatcherLast {
  pid?: number;
  started_at: string | null;
  ended_at: string | null;
  exit_code?: number | null;
  ok: boolean | null;
  error: string | null;
  consecutive_failures: number | null;
}

export interface Dispatcher {
  running: boolean;
  current: { pid?: number; started_at?: string | null } | null;
  last: DispatcherLast | null;
}

export interface Inbox {
  at: string;
  items: InboxItem[];
  counts: Record<string, number>;
  dispatcher: Dispatcher;
  discussions: unknown[];
}

export interface Paused {
  gate?: string;
  key?: string;
  quote?: string;
  commands?: string[];
  at?: string;
  from?: string;
  by?: string;
}

export interface Approval {
  stage: string;
  artifact: string;
  decision: string;
  by: string;
  at: string;
}

/** status --json 里每个变更的文档：每个阶段的文件名（这条通道走的、有文档的阶段），文档目录（相对项目根目录；只在变更分支上时 null）。 */
export interface ChangeDocs {
  dir: string | null;
  files: Record<string, string[]>;
}

/** 已签名、等重新审查的批准，或作废了的那一次（9.4，引擎的 rereview.public）。 */
export interface Rereview {
  state?: string;
  stage?: string;
  review?: string;
  by?: string;
  signed_at?: string;
  void_reason?: string;
  void_reason_text?: string;
  void_detail?: string;
  [k: string]: unknown;
}

export interface ChangeStatus {
  change_id: string;
  title: string;
  lane: string;
  stage: string;
  state: string;
  blocked_reason: string | null;
  /** 变更分支 */
  branch?: string;
  approvals: Approval[];
  tasks: Record<string, { status: string; [k: string]: unknown }>;
  /** 测试的状态、修过几次（旧版引擎没有） */
  tests?: Record<string, { status: string; fix_attempts: number; disputes: number; [k: string]: unknown }>;
  /** 引擎执行过的发布、发布后检查和回滚 */
  releases?: { action: string; ok: boolean; at: string; by: string; commit: string; reason: string; detail: string }[];
  /** 成功标准的结论；观察期没结束、还没评估时 null */
  outcome?: { evaluated_at: string; criteria: Record<string, string>; evaluations?: Record<string, { by: string; at: string; note: string }> } | null;
  approval_reasons?: string[];
  paused?: Paused | null;
  rereview?: Rereview | null;
  created_at: string;
  updated_at: string;
  suspended: boolean;
  /** 这台电脑上正在跑的会话；key 是 变更:角色:哪件事 */
  running_sessions: { key: string; role: string | null; started_at?: string | null; [k: string]: unknown }[];
  discussion: unknown;
  discuss: DiscussOffer | null;
  /** 通道走哪些阶段（lanes.yaml）；读不到通道定义时 null。旧版引擎没有这一项。 */
  lane_stages?: string[] | null;
  docs?: ChangeDocs;
  /** 正在执行（或没做完就中断了）的发布、回滚；没有时 null。旧版引擎没有这一项 */
  release_run?: ReleaseRun | null;
}

/** 引擎的 release.progress：running 为 true 正在执行；false 没有进程在跑、也没有记下结果（中断了）；null 在另一台机器上，这里判断不了。 */
export interface ReleaseRun {
  action: "deploy" | "rollback";
  running: boolean | null;
  at: string | null;
  by: string | null;
  commit: string | null;
  host: string | null;
  pid: number | null;
}

/** aipm deploy show --change --json：发布审核单（只读，不运行检查）。 */
export interface ReleaseSheet {
  change_id: string;
  stage: string;
  state: string;
  commit: string | null;
  confirmation: { by: string | null; at: string | null; via: string | null; commit: string | null } | null;
  plan: {
    summary?: string;
    deploy?: { command?: string; steps?: string[] };
    verify?: { command?: string };
    rollback?: { command?: string; steps?: string[]; data_loss?: string | boolean | null; rehearsal_command?: string | null };
    [k: string]: unknown;
  } | null;
  problem: string | null;
  size: { files: number; insertions: number; deletions: number } | null;
  /** 在线上的这一次发布（成功、没被回滚） */
  live: { commit?: string | null; at?: string | null; by?: string | null; [k: string]: unknown } | null;
  step_timeout_seconds: number;
  release_run: ReleaseRun | null;
}

/** 新需求建议的需求文档（aipm candidate show 的 doc）。 */
export interface CandidateDoc {
  state: string;
  lane: string | null;
  lane_reason?: string | null;
  ready: boolean;
  why_not: string | null;
  intent?: string | null;
  check?: DraftCheck | null;
  success_criteria?: unknown[];
}

export interface CandidateShow {
  id: string;
  title: string;
  created_at: string;
  status: string;
  problem: string | null;
  proposal: string | null;
  suggested_lane: string | null;
  sources: { signal: string; type: string; summary: string }[];
  related?: { changes?: unknown[]; candidates?: unknown[]; previously_rejected?: unknown[] };
  decision: { by?: string; at?: string; reason?: string; [k: string]: unknown } | null;
  doc: CandidateDoc | null;
}

/** 准备签名身份的结果（src-tauri/core/src/identity.rs 的 Identity）。 */
export interface SigningIdentity {
  registration: "added" | "already" | "needs_you" | "off";
  name: string | null;
  key_path: string | null;
  /** 这次新生成的密钥 */
  generated: boolean;
}

export interface StatusAll {
  changes: ChangeStatus[];
}

export interface Draft {
  id: string;
  title: string;
  lane: string | null;
  lane_reason?: string | null;
  created_at: string;
  updated_at: string;
  dir: string;
  problems: string[];
  discussion: unknown;
  cost_usd: number | null;
}

export interface DraftList {
  drafts: Draft[];
}

export interface HistoryEvent {
  at: string;
  type: string;
  change?: string;
  actor?: { kind: string; name?: string };
  [k: string]: any;
}

export interface History {
  change: string | null;
  changes: string[];
  events: HistoryEvent[];
}

/** aipm metrics：流程类指标。算不出来的给 null，原因在 missing（02-engine.md 27.3） */
export interface Span {
  count: number;
  median: number | null;
  max: number | null;
}

export interface Metrics {
  cr_bounce: { changes: number; by_stage: Record<string, { changes: number; bounced: number; rate: number | null; why_null: string | null }> } | null;
  test_disputes: { disputes: number; verdicts: Record<string, number>; escalated_to_human: number } | null;
  flow_times: { lane: string; stage: string; visits: number; total_seconds: Span; human_wait_seconds: Span }[] | null;
  lane_changes: { changes_seen: number; upgrades: number; downgrades: number } | null;
  outcomes: { changes: number; criteria: { met: number; not_met: number; not_evaluated: number }; rate: number | null; observing: number } | null;
  ai_config_evals: { at: string; smoke: boolean; pass_rate: number | null; passed: boolean | null; regressions: number }[] | null;
  missing: Record<string, string>;
}

/** aipm stats：会话和费用 */
export interface Stats {
  by_change: { change: string; sessions: number; failed: number; cost_usd: number; usage_unreadable: number; cost_assumed_usd: number }[];
  discussions: { target: string; change: string | null; turns: number; cost_usd: number; usage_unreadable: number; cost_assumed_usd: number }[];
  interventions: { escalations: number; answers: number; handoffs: number };
  attention: string[];
}

/** aipm health report：可用率和事故 */
export interface HealthReport {
  probes: number;
  failed_probes: number;
  availability_percent: number | null;
  incidents: { signal: string; detected_at: string; kind: string; recovered_at: string | null; seconds_to_recover: number | null }[];
  targets: { availability_percent: number; recover_minutes: number };
  met: { availability: boolean | null; recovery: boolean | null };
}

/** 引擎调用失败时 Rust 命令层返回的结构（src-tauri/src/engine.rs 的 EngineError）。 */
export interface EngineError {
  kind: string;
  message: string;
  exit_code: number | null;
  stderr: string;
}

/** 写命令的结果（src-tauri/core/src/engine.rs 的 ActOutcome）。 */
export interface ActOutcome {
  exit_code: number;
  /** 做完了（退出码 0、4）。false 是结果否定（1、5），output 里有原因（例如批准时自动检查不通过） */
  ok: boolean;
  /** 在本地提交了、没推到远端 */
  unpushed: boolean;
  output: Record<string, any>;
  stderr: string;
}

export interface GateResult {
  id: string;
  title: string;
  status: string;
  messages: string[];
}

/** aipm check --json */
export interface CheckOutput {
  change_id: string;
  stage: string;
  passed: boolean;
  checks: GateResult[];
  /** 现在批准会先签名、等重新审查（spec 或 plan）；null 是直接批准或批准不了。旧版引擎没有这一项 */
  approve_after_review?: string | null;
}

export interface OpenQuestion {
  id: string;
  doc: string;
  text: string;
  answered: boolean;
  answer: string | null;
  options: { text: string; suggested: boolean }[];
  suggestion: string | null;
  in_section: boolean;
  resolvable: boolean;
  why_not: string | null;
}

/** aipm open-question list --change|--candidate --json */
export interface OpenQuestionList {
  change_id?: string;
  stage?: string;
  state?: string;
  can_resolve: boolean;
  why_not: string | null;
  questions: OpenQuestion[];
}

export interface ReviewComment {
  id: string;
  level: string;
  text: string;
  status: string;
  by?: string;
  at?: string;
}

/** aipm review show --json（只用到逐条结论和意见） */
export interface ReviewShow {
  change_id: string;
  kind: string;
  status: string;
  rounds: { round: number; at?: string; verdicts?: Record<string, { verdict: string; note?: string; evidence?: string }> }[];
  comments: ReviewComment[];
  items: { id: string; text: string }[];
}

// ---------- 接入项目和设置（第三批；03-workbench.md 第 2 节、9.12） ----------

/** aipm init --check --json：这个目录能不能接入（引擎的 init_check） */
export interface InitCheck {
  root: string;
  initialized: boolean;
  inside_project: string | null;
  git: { available: boolean; version: string | null; repo: boolean; toplevel: string | null; branch: string | null; commits: boolean; dirty: number };
  base_branch: string | null;
  ok: boolean;
  problems: string[];
  notes: string[];
  creates: string[];
}

export interface Approver {
  name: string;
  key: string;
  can?: string[];
  forge?: string | null;
}

export interface ConfigItem<T = unknown> {
  what: string;
  /** 文件里的值：本机的引擎现在就按它运行 */
  value: T;
  /** 主干上提交了的值：CI、发布作业和别的机器按它运行 */
  trunk: T | null;
  /** 两边一样；读不到主干时 null */
  same: boolean | null;
}

/** aipm config get --json（02-engine.md 27.4） */
export interface ConfigGet {
  file: string;
  base_branch: string;
  trunk_problem: string | null;
  items: {
    base_branch: ConfigItem<string>;
    "approvals.approvers": ConfigItem<Approver[]>;
    "agents.command": ConfigItem<string>;
    "commands.test": ConfigItem<string>;
    /** 逐个用例的测试命令、变异检查；旧版引擎没有。off 在 YAML 里会读成 false */
    "commands.test_report"?: ConfigItem<string | null>;
    "commands.mutation"?: ConfigItem<string | null>;
    "test_evidence.mutation"?: ConfigItem<string | boolean | null>;
    /** 第四批加的两个开关；旧版引擎没有 */
    "isolation.mode"?: ConfigItem<string | null>;
    "isolation.session.replace_claude_sandbox"?: ConfigItem<boolean | null>;
    /** 会话还能拿到的环境变量的名字（或以 * 结尾的前缀）；旧版引擎没有 */
    "agents.env"?: ConfigItem<string[] | null>;
  };
  pending: string[];
  approver_problems: string[];
}

/** aipm doctor signing --json */
export interface DoctorSigning {
  enabled: boolean;
  approvers: string[];
  key: string | null;
  ok: boolean;
  name: string | null;
  can: string[];
  problem: string | null;
}

export interface IsolationItem {
  title: string;
  expect: string;
  result: string;
  ok: boolean;
  detail?: string;
}

/** aipm doctor isolation --json */
export interface DoctorIsolation {
  configured: boolean;
  mode: string | null;
  ok: boolean;
  results: { purpose: string; at: string; ok: boolean; items: IsolationItem[]; mechanism: string | null; why: string }[];
  claude_sandbox: string[];
}

/** 客户端的命令层：要装的定时任务（client/src-tauri/core/src/schedule.rs 的 Plan） */
export interface SchedulePlan {
  label: string;
  project: string;
  plist_path: string;
  log_path: string;
  program_arguments: string[];
  env: [string, string][];
  interval_secs: number;
  command_text: string;
  note: string | null;
  plist: string;
  /** 放在定时任务 PATH 最前面的启动脚本 aipm：AI 会话和 hook 靠它找到引擎 */
  shim_path: string;
  shim: string;
}

/** 定时任务装没装、启用没有（schedule.rs 的 Status） */
export interface ScheduleStatus {
  state: "unsupported" | "not_installed" | "installed" | "outdated" | "not_loaded" | "disabled";
  active: boolean;
  text: string;
  label: string;
  plist_path: string;
  log_path: string;
  interval_secs: number;
  job_state: string | null;
  last_exit: string | null;
  /** 定时任务可能读不到项目目录的原因（项目在“文稿”“桌面”里） */
  note: string | null;
}

/** 选中的签名密钥旁边的公钥（keys.rs 的 KeyInfo；不读私钥） */
export interface KeyInfo {
  key_path: string;
  public_key_path: string;
  public_key: string;
  short: string;
  comment: string;
}

/** 写命令现在用哪把签名密钥（只是路径）：env、engine（AIPM_WORKBENCH_ENGINE 里写的）、settings（设置里选的）、none */
export interface SigningKeyInfo {
  path: string | null;
  source: "env" | "engine" | "settings" | "none";
  stored: string | null;
}

/** 自动接入停在哪里（src-tauri/core/src/connect.rs 的 Outcome） */
export interface ConnectStop {
  at: "folder" | "claude" | "token" | "config" | "schedule";
  problem: string;
  /** 选的目录不对时，该选的那个 */
  use_instead: string | null;
}

export interface ConnectOutcome {
  /** 可以进主窗口了 */
  ready: boolean;
  /** null：没有要自动做的，或者都做好了 */
  stop: ConnectStop | null;
}

export interface OnboardCommand {
  value: string;
  by: "ai" | "human";
  verified: boolean;
  detail: string;
}

/** aipm onboard show --json（03-workbench.md 9.15） */
export interface OnboardShow {
  state: "none" | "queued" | "running" | "done" | "blocked";
  needed: boolean;
  step: "isolation" | "survey" | "verify" | null;
  attempt: number;
  max_attempts: number;
  started_at: string | null;
  updated_at: string | null;
  finished_at: string | null;
  summary: string;
  /** 要人处理的事 */
  todo: string[];
  /** 别的值得知道的事，不用处理 */
  notes: string[];
  /** 源码和测试目录。default：模板原样的，已经对得上 */
  paths: Partial<Record<"paths.src" | "paths.unit_tests" | "paths.e2e_tests", { value: string[]; by: "ai" | "human" | "default" }>>;
  commands: Partial<Record<"commands.test" | "commands.test_report", OnboardCommand>>;
  isolation: { ok: boolean | null; lines: string[] };
  problem: string | null;
  log: string | null;
  cost_usd: number;
}

// ---------- 第四批：讨论、草稿、Claude Code 的启动命令 ----------

/** aipm draft check / draft show 的 check（02-engine.md 第 28 节）。 */
export interface DraftCheck {
  draft?: string;
  ready: boolean;
  gates: GateResult[];
  structure: string[];
  lane: { lane: string | null; holds: boolean; would_become: string | null; unconfirmed: string[]; why: string | null } | null;
  open_questions: { count: number; items: OpenQuestion[] };
  problems: string[];
}

export interface DraftShow {
  draft: { id: string; title: string; lane: string | null; lane_reason?: string | null; created_at: string; updated_at: string; handed_in: unknown };
  dir: string;
  intent: string | null;
  success_criteria: unknown[];
  check: DraftCheck;
  discussion: unknown;
  cost_usd: number | null;
}

/** aipm discuss 输出的一行（02-engine.md 30.3）。只声明用到的字段。 */
export interface DiscussLine {
  type: string;
  at?: string;
  discussion?: string;
  [k: string]: any;
}

/** 命令层转来的讨论事件（src-tauri/core/src/discuss.rs 的 DiscussEvent，加上是哪次讨论）。 */
export type DiscussEvent =
  | { kind: "line"; line: DiscussLine }
  | { kind: "raw"; text: string }
  | { kind: "exit"; exit_code: number | null; stderr: string; reason: "exited" | "stopped" | "timeout" | "killed" };

export type DiscussMessage = DiscussEvent & { token: string; project: string; target: string };

export interface DiscussStarted {
  token: string;
  reused: boolean;
}

export interface LiveDiscussion {
  token: string;
  project: string;
  target: string;
}

/** Claude 登录令牌存了没有（src-tauri/core/src/keychain.rs 的 TokenStatus；不含令牌）。 */
export interface ClaudeTokenStatus {
  /** 这个系统上能不能存进钥匙串（只有 macOS） */
  supported: boolean;
  stored: boolean;
  /** 启动工作台的环境里已经有 CLAUDE_CODE_OAUTH_TOKEN：讨论用它，不读钥匙串 */
  in_env: boolean;
  problem: string | null;
}

/** 找 claude、推荐的 agents.command（src-tauri/core/src/claude.rs 的 ClaudeInfo）。 */
export interface ClaudeInfo {
  found: "path" | "bundled" | "none";
  executable: string | null;
  version: string | null;
  program: string | null;
  launcher_path: string;
  launcher: string;
  launcher_ready: boolean;
  command: string | null;
  /** 得到登录令牌的命令，粘贴到终端里就能运行 */
  setup_token: string;
  note: string;
}

export interface RequirementFile {
  name: string;
  text: string;
}
