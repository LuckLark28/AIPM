import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { EngineFailure, type EngineApi, type RecentProject } from "./api";
import type {
  ActOutcome,
  ClaudeInfo,
  ClaudeTokenStatus,
  ConnectOutcome,
  DiscussMessage,
  DiscussStarted,
  EngineError,
  KeyInfo,
  LiveDiscussion,
  RequirementFile,
  SchedulePlan,
  ScheduleStatus,
  SigningIdentity,
  SigningKeyInfo,
} from "./types";

function isEngineError(x: unknown): x is EngineError {
  return typeof x === "object" && x !== null && "kind" in x && "message" in x;
}

async function call<T>(cmd: string, args?: Record<string, unknown>): Promise<T> {
  try {
    return await invoke<T>(cmd, args);
  } catch (e) {
    if (isEngineError(e)) throw new EngineFailure(e);
    throw new EngineFailure({ kind: "ipc", message: String(e), exit_code: null, stderr: "" });
  }
}

export const tauriEngine: EngineApi = {
  mode: "tauri",
  run: (project, args) => call("engine_run", { project, args }),
  act: (project, args) => call<ActOutcome>("engine_act", { project, args }),
  readFile: (project, rel) => call("read_project_file", { project, rel }),
  openProject: (path) => call("open_project", { path }),
  recentProjects: () => call<RecentProject[]>("recent_projects"),
  forgetProject: (path) => call<RecentProject[]>("forget_project", { path }),
  pickFolder: () => call<string | null>("pick_project_folder"),
  canonicalPath: (path) => call<string>("canonical_path", { path }),
  connect: (project, skipToken) => call<ConnectOutcome>("connect_project", { project, skipToken }),
  signingKey: () => call<SigningKeyInfo>("signing_key_info"),
  inspectKey: (path) => call<KeyInfo>("inspect_signing_key", { path }),
  setSigningKey: (path) => call<SigningKeyInfo>("set_signing_key", { path }),
  pickKeyFile: () => call<string | null>("pick_key_file"),
  prepareSigning: (project, join) => call<SigningIdentity>("prepare_signing", { project, join }),
  schedulePlan: (project) => call<SchedulePlan>("schedule_plan", { project }),
  scheduleStatus: (project) => call<ScheduleStatus>("schedule_status", { project }),
  scheduleInstall: (project) => call<ScheduleStatus>("schedule_install", { project }),
  scheduleRemove: (project) => call<ScheduleStatus>("schedule_remove", { project }),
  engineCommand: () => call<string>("engine_command_text"),
  async onDiscussEvent(cb) {
    return listen<DiscussMessage>("discuss-event", (e) => cb(e.payload));
  },
  discussStart: (project, target, fresh, token) => call<DiscussStarted>("discuss_start", { project, target, fresh, token }),
  discussSend: (token, text, id) => call<void>("discuss_send", { token, text, id }),
  discussInterrupt: (token) => call<void>("discuss_interrupt", { token }),
  discussEnd: (token) => call<void>("discuss_end", { token }),
  discussList: () => call<LiveDiscussion[]>("discuss_list"),
  discussHistory: (project, target) => call("discuss_history", { project, target }),
  claudeInfo: () => call<ClaudeInfo>("claude_info"),
  claudePrepare: () => call<ClaudeInfo>("claude_prepare"),
  claudeSetupInTerminal: () => call<void>("claude_setup_in_terminal"),
  claudeTokenStatus: () => call<ClaudeTokenStatus>("claude_token_status"),
  claudeTokenSave: (token) => call<ClaudeTokenStatus>("claude_token_save", { token }),
  claudeTokenDelete: () => call<ClaudeTokenStatus>("claude_token_delete"),
  pickRequirementFile: () => call<RequirementFile | null>("pick_requirement_file"),
  async watch(project, onChange) {
    const unlisten = await listen<{ project: string }>("project-changed", (e) => {
      if (e.payload.project === project) onChange();
    });
    const id = await call<number>("watch_project", { project });
    return () => {
      unlisten();
      void call("unwatch_project", { id }).catch(() => undefined);
    };
  },
};
