// 运行写命令：每个需求（或项目级的事项）同一时间只运行一条，运行中的按钮显示“正在……”，别的按钮不可点。
// 状态放在主窗口里（不放在标签页里）：切走再切回来，还看得到正在运行和上一次的结果。
// 命令做完（不论成败）都马上刷新一次数据，界面跟上引擎的状态。
import { useCallback, useRef, useState } from "react";
import { engineSays, EngineFailure, type EngineApi } from "../engine/api";
import type { ActOutcome } from "../engine/types";
import { resultView, type ResultView } from "../model/actions";

export interface ScopeState {
  /** 正在运行的那个按钮的名字 */
  running: string | null;
  /** 上一次的结果；关掉或下一次运行时清掉 */
  result: ResultView | null;
}

export interface Actions {
  state(scope: string): ScopeState;
  /** 运行一条写命令。返回引擎的结果；被拒绝、出错时返回 null（原话已经放进 result） */
  run(scope: string, label: string, args: string[]): Promise<ActOutcome | null>;
  dismiss(scope: string): void;
}

const IDLE: ScopeState = { running: null, result: null };

export function useActions(engine: EngineApi, project: string, refresh: () => Promise<void>): Actions {
  const [states, setStates] = useState<Record<string, ScopeState>>({});
  const busy = useRef(new Set<string>());

  const set = useCallback((scope: string, s: ScopeState) => setStates((all) => ({ ...all, [scope]: s })), []);

  const run = useCallback(
    async (scope: string, label: string, args: string[]) => {
      if (busy.current.has(scope)) return null; // 连点两次只运行一次
      busy.current.add(scope);
      set(scope, { running: label, result: null });
      let out: ActOutcome | null = null;
      let result: ResultView;
      try {
        out = await engine.act(project, args);
        result = resultView(args, out);
      } catch (e) {
        const mock = e instanceof EngineFailure && e.error.kind === "mock";
        result = { tone: mock ? "warn" : "danger", text: mock ? e.message : `${label}没有做成`, lines: mock ? [] : [engineSays(e)] };
      } finally {
        busy.current.delete(scope);
      }
      set(scope, { running: null, result });
      void refresh();
      return out;
    },
    [engine, project, refresh, set],
  );

  return {
    state: (scope) => states[scope] ?? IDLE,
    run,
    dismiss: (scope) => set(scope, IDLE),
  };
}
