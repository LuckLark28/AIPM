import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { EngineFailure, type EngineApi, type RecentProject } from "./api";
import type { ActOutcome, EngineError } from "./types";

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
  engineCommand: () => call<string>("engine_command_text"),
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
