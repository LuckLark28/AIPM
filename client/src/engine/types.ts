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

export interface ChangeStatus {
  change_id: string;
  title: string;
  lane: string;
  stage: string;
  state: string;
  blocked_reason: string | null;
  approvals: Approval[];
  tasks: Record<string, { status: string; [k: string]: unknown }>;
  approval_reasons?: string[];
  paused?: Paused | null;
  rereview?: { state?: string; [k: string]: unknown } | null;
  created_at: string;
  updated_at: string;
  suspended: boolean;
  running_sessions: unknown[];
  discussion: unknown;
  discuss: DiscussOffer | null;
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
