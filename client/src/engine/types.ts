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
  approval_reasons?: string[];
  paused?: Paused | null;
  rereview?: Rereview | null;
  created_at: string;
  updated_at: string;
  suspended: boolean;
  running_sessions: unknown[];
  discussion: unknown;
  discuss: DiscussOffer | null;
  /** 通道走哪些阶段（lanes.yaml）；读不到通道定义时 null。旧版引擎没有这一项。 */
  lane_stages?: string[] | null;
  docs?: ChangeDocs;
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

/** aipm open-question list --change --json */
export interface OpenQuestionList {
  change_id: string;
  stage: string;
  state: string;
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
