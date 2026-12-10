// 讨论的状态放在模块里（不放在标签页里）：切走再切回来、收起右栏，对话都还在；同一个对象只开一个讨论。
// 键是 项目 + 对象（CHG-、D-）。第一次用到一个对象时读引擎的讨论记录补上之前说过的话，再看客户端是不是已经开着它的讨论
// （界面重新加载过）。事件从命令层来（discuss-event），按 token 认是哪一次讨论。
import { useCallback, useEffect, useSyncExternalStore } from "react";
import { engineSays, type EngineApi } from "../engine/api";
import type { DiscussMessage } from "../engine/types";
import { addOwn, EMPTY, fromHistory, isLive, reduceEvent, type DiscussionState } from "../model/discussion";

interface Entry {
  state: DiscussionState;
  loaded: boolean;
  /** 讨论开始时文档的样子（相对路径 → 内容），用来标出 AI 改过的地方 */
  baselines: Record<string, string | null>;
}

const store = new Map<string, Entry>();
const subs = new Set<() => void>();
let version = 0;
let listening: EngineApi | null = null;
let counter = 0;

const keyOf = (project: string, target: string) => `${project}\n${target}`;

function entry(key: string): Entry {
  let e = store.get(key);
  if (!e) {
    e = { state: EMPTY, loaded: false, baselines: {} };
    store.set(key, e);
  }
  return e;
}

function update(key: string, f: (s: DiscussionState) => DiscussionState) {
  const e = entry(key);
  e.state = f(e.state);
  version += 1;
  subs.forEach((fn) => fn());
}

function onEvent(m: DiscussMessage) {
  const key = keyOf(m.project, m.target);
  const e = store.get(key);
  if (!e || e.state.token !== m.token) return; // 不是现在这一次的（早先结束了的、别的窗口的）
  update(key, (s) => reduceEvent(s, m));
}

function listen(engine: EngineApi) {
  if (listening === engine) return;
  listening = engine;
  void engine.onDiscussEvent(onEvent);
}

const newId = (prefix: string) => `${prefix}${Date.now().toString(36)}${(++counter).toString(36)}`;

async function load(engine: EngineApi, project: string, target: string) {
  const key = keyOf(project, target);
  const e = entry(key);
  if (e.loaded) return;
  e.loaded = true;
  try {
    const records = await engine.discussHistory(project, target);
    if (records.length) {
      const past = fromHistory(records);
      update(key, (s) => (s.entries.length ? s : { ...s, entries: past.entries }));
    }
  } catch {
    // 读不到记录不影响讨论
  }
  try {
    const open = (await engine.discussList()).find((l) => l.project === project && l.target === target);
    if (open) update(key, (s) => (s.token ? s : { ...s, token: open.token, status: "open" }));
  } catch {
    // 同上
  }
}

/** 开讨论（不用 hook 也能调：新建草稿之后马上把第一条消息发出去）。fresh：不接着上次的会话。 */
export async function startDiscussion(engine: EngineApi, project: string, target: string, fresh = false): Promise<boolean> {
  const key = keyOf(project, target);
  listen(engine);
  const token = newId("t");
  update(key, (s) => ({ ...s, status: "starting", token, endedText: null }));
  try {
    const r = await engine.discussStart(project, target, fresh, token);
    if (r.token !== token) update(key, (s) => ({ ...s, token: r.token, status: "open" }));
    return true;
  } catch (e) {
    update(key, (s) => ({
      ...s,
      status: "none",
      token: null,
      endedText: engineSays(e),
      entries: [...s.entries, { key: newId("x"), who: "error", text: `讨论开不了：${engineSays(e)}` }],
    }));
    return false;
  }
}

/** 说一句话；讨论没开着就先开（接着上次的会话）。 */
export async function say(engine: EngineApi, project: string, target: string, text: string): Promise<void> {
  const key = keyOf(project, target);
  const t = text.trim();
  if (!t) return;
  if (!isLive(entry(key).state) && !(await startDiscussion(engine, project, target, false))) return;
  const id = newId("c");
  update(key, (s) => addOwn(s, id, t));
  const token = entry(key).state.token;
  try {
    if (!token) throw new Error("讨论已经结束了");
    await engine.discussSend(token, t, id);
  } catch (e) {
    update(key, (s) => {
      const entries = s.entries.map((x) => (x.messageId === id ? { ...x, pending: false } : x));
      // 讨论已经被拒绝、结束了的，原因已经显示过
      if (s.status === "refused" || s.status === "closed") return { ...s, entries };
      return { ...s, entries: [...entries, { key: newId("x"), who: "error", text: `没发出去：${engineSays(e)}` }] };
    });
  }
}

function touch() {
  version += 1;
  subs.forEach((fn) => fn());
}

export interface DiscussionHandle {
  state: DiscussionState;
  start: (fresh?: boolean) => Promise<boolean>;
  send: (text: string) => Promise<void>;
  interrupt: () => Promise<void>;
  end: () => Promise<void>;
  /** 讨论开始时文档的样子（相对路径 → 内容）；没记过是 undefined */
  baseline: (path: string) => string | null | undefined;
  /** 记下讨论开始时文档的样子（只记第一次） */
  remember: (path: string, text: string | null) => void;
  /** 不再标出改动 */
  forget: (path: string) => void;
}

export function useDiscussion(engine: EngineApi, project: string, target: string | null): DiscussionHandle {
  const key = target ? keyOf(project, target) : "";
  useSyncExternalStore(
    (fn) => {
      subs.add(fn);
      return () => subs.delete(fn);
    },
    () => version,
  );
  useEffect(() => {
    if (!target) return;
    listen(engine);
    void load(engine, project, target);
  }, [engine, project, target]);

  const state = target ? entry(key).state : EMPTY;
  const start = useCallback((fresh = false) => (target ? startDiscussion(engine, project, target, fresh) : Promise.resolve(false)), [engine, project, target]);
  const send = useCallback((text: string) => (target ? say(engine, project, target, text) : Promise.resolve()), [engine, project, target]);

  const interrupt = useCallback(async () => {
    const token = entry(key).state.token;
    if (!token) return;
    try {
      await engine.discussInterrupt(token);
    } catch (e) {
      update(key, (s) => ({ ...s, entries: [...s.entries, { key: newId("x"), who: "error", text: engineSays(e) }] }));
    }
  }, [engine, key]);

  const end = useCallback(async () => {
    const token = entry(key).state.token;
    if (!token) return;
    update(key, (s) => ({ ...s, status: "closing" }));
    await engine.discussEnd(token).catch(() => undefined);
  }, [engine, key]);

  const baseline = useCallback((path: string) => (key ? entry(key).baselines[path] : undefined), [key]);
  const remember = useCallback(
    (path: string, text: string | null) => {
      if (!key) return;
      const e = entry(key);
      if (path in e.baselines) return;
      e.baselines = { ...e.baselines, [path]: text };
      touch();
    },
    [key],
  );
  const forget = useCallback(
    (path: string) => {
      if (!key) return;
      const e = entry(key);
      const rest = { ...e.baselines };
      delete rest[path];
      e.baselines = rest;
      touch();
    },
    [key],
  );

  return { state, start, send, interrupt, end, baseline, remember, forget };
}

/** 测试用：清空。 */
export function resetDiscussions() {
  store.clear();
  listening = null;
  version += 1;
}
