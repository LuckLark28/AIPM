// 一个项目的列表数据：待人处理、全部变更的状态、草稿、通道定义。
// 引擎状态变了（Rust 端监听文件变化发事件）就重新取；另外每 30 秒取一次兜底（调度器是否在运行和时间有关，没有文件变化也会变）。
import { useCallback, useEffect, useRef, useState } from "react";
import type { EngineApi } from "../engine/api";
import type { ChangeStatus, Draft, DraftList, Inbox, StatusAll } from "../engine/types";
import { laneStages } from "../model/stages";

export const POLL_MS = 30_000;

export interface ProjectData {
  inbox: Inbox | null;
  changes: ChangeStatus[];
  drafts: Draft[];
  lanes: Record<string, string[]> | null;
  /** 每次取完加一：标签页里的流转记录、文档跟着重新读。 */
  version: number;
  errors: unknown[];
  loaded: boolean;
}

export function useProjectData(engine: EngineApi, project: string): ProjectData {
  const [data, setData] = useState<ProjectData>({ inbox: null, changes: [], drafts: [], lanes: null, version: 0, errors: [], loaded: false });
  const busy = useRef(false);
  const again = useRef(false);

  const refresh = useCallback(async () => {
    if (busy.current) {
      again.current = true; // 正在取：取完再来一次，不并发
      return;
    }
    busy.current = true;
    try {
      do {
        again.current = false;
        const [inbox, status, drafts, lanes] = await Promise.allSettled([
          engine.run<Inbox>(project, ["inbox"]),
          engine.run<StatusAll>(project, ["status", "--all"]),
          engine.run<DraftList>(project, ["draft", "list"]),
          engine.readFile(project, "lanes.yaml"),
        ]);
        setData((old) => ({
          inbox: inbox.status === "fulfilled" ? inbox.value : old.inbox,
          changes: status.status === "fulfilled" ? status.value.changes : old.changes,
          drafts: drafts.status === "fulfilled" ? drafts.value.drafts : old.drafts,
          lanes: lanes.status === "fulfilled" ? laneStages(lanes.value) : old.lanes,
          version: old.version + 1,
          errors: [inbox, status, drafts, lanes].filter((r) => r.status === "rejected").map((r) => (r as PromiseRejectedResult).reason),
          loaded: true,
        }));
      } while (again.current);
    } finally {
      busy.current = false;
    }
  }, [engine, project]);

  useEffect(() => {
    void refresh();
    let stop: (() => void) | null = null;
    let cancelled = false;
    engine.watch(project, () => void refresh()).then(
      (s) => (cancelled ? s() : (stop = s)),
      () => undefined, // 监听不了时还有轮询
    );
    const timer = setInterval(() => void refresh(), POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
      stop?.();
    };
  }, [engine, project, refresh]);

  return data;
}
