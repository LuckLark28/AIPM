// 项目初始化（model/onboard.ts）：自动接入停在哪里、引擎做到哪一步。打开项目时已经接入过一次（App.tsx），结果从那里来；
// 停着的时候，设置改了或者人点了重试就接着做。做到哪一步随项目数据刷新（文件监听），进行中再每 5 秒看一次兜底。
import { useCallback, useEffect, useRef, useState } from "react";
import { engineSays, type EngineApi } from "../engine/api";
import type { ConnectOutcome, ConnectStop, OnboardShow } from "../engine/types";
import { onboardArgv } from "../model/onboard";
import { useAsync } from "./useAsync";

export const ONBOARD_POLL_MS = 5_000;

export interface Onboard {
  show: OnboardShow | null;
  stop: ConnectStop | null;
  busy: boolean;
  /** 读不了做到哪一步 */
  error: unknown;
  /** 接着自动准备 */
  resume: () => Promise<void>;
}

/** version：数据刷新的次数。settings：设置改了就加一。 */
export function useOnboard(engine: EngineApi, project: string, opened: ConnectOutcome, version: number, settings: number, onChanged: () => void): Onboard {
  const [stop, setStop] = useState(opened.stop);
  const [busy, setBusy] = useState(false);
  const [tick, setTick] = useState(0);
  const running = useRef(false);
  const again = useRef(false);
  const changed = useRef(onChanged);
  changed.current = onChanged;

  const resume = useCallback(async () => {
    again.current = true;
    if (running.current) return; // 正在做：做完再来一次
    running.current = true;
    setBusy(true);
    while (again.current) {
      again.current = false;
      try {
        setStop((await engine.connect(project, true)).stop);
      } catch (e) {
        setStop({ at: "config", problem: engineSays(e), use_instead: null });
      }
    }
    running.current = false;
    setBusy(false);
    changed.current();
  }, [engine, project]);

  const stopped = useRef(stop);
  stopped.current = stop;
  useEffect(() => {
    if (settings > 0 && stopped.current) void resume();
  }, [settings, resume]);

  const show = useAsync(() => engine.run<OnboardShow>(project, onboardArgv.show()), [engine, project, version, tick]);
  const live = show.value?.state === "queued" || show.value?.state === "running";
  useEffect(() => {
    if (!live) return;
    const timer = setInterval(() => setTick((n) => n + 1), ONBOARD_POLL_MS);
    return () => clearInterval(timer);
  }, [live]);

  return { show: show.value, stop, busy, error: show.error, resume };
}

/** 记在本地的一个值（窗口状态那一类）。 */
export function useRemembered(key: string): [string | null, (v: string) => void] {
  const [value, setValue] = useState(() => localStorage.getItem(key));
  const set = (v: string) => {
    localStorage.setItem(key, v);
    setValue(v);
  };
  return [value, set];
}
