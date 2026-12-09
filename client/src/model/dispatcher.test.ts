import { describe, expect, it } from "vitest";
import type { Dispatcher } from "../engine/types";
import { dispatcherView } from "./dispatcher";
import { inbox } from "./fixtures";

const now = "2026-12-09T12:00:00Z";
const last = (ended: string, over: object = {}) => ({ started_at: ended, ended_at: ended, ok: true, error: null, consecutive_failures: 0, ...over });

describe("调度器是否在运行（第 7 节）", () => {
  it("示例项目：最近一次调度正常结束，一分钟后看是在运行", () => {
    const ended = Date.parse(inbox.dispatcher.last!.ended_at!);
    expect(dispatcherView(inbox.dispatcher, new Date(ended + 60_000).toISOString())).toMatchObject({ tone: "ok", text: "调度器在运行" });
  });

  it("有一次调度正在跑：在运行，哪怕它开始了很久（会话最长 30 分钟）", () => {
    const d: Dispatcher = { running: true, current: { pid: 1, started_at: "2026-12-09T11:35:00Z" }, last: last("2026-12-09T10:00:00Z") };
    expect(dispatcherView(d, now)).toMatchObject({ tone: "ok", text: "AI 正在工作" });
  });

  it("跑了超过 60 分钟：可能卡住了", () => {
    const d: Dispatcher = { running: true, current: { pid: 42, started_at: "2026-12-09T10:30:00Z" }, last: null };
    const v = dispatcherView(d, now);
    expect(v.tone).toBe("warn");
    expect(v.detail).toContain("进程 42");
  });

  it("没在跑：最近一次结束不超过 3 分钟算在运行，超过算没有", () => {
    expect(dispatcherView({ running: false, current: null, last: last("2026-12-09T11:57:30Z") }, now).tone).toBe("ok");
    expect(dispatcherView({ running: false, current: null, last: last("2026-12-09T11:56:00Z") }, now)).toMatchObject({ tone: "off", text: "调度器没有在运行" });
    expect(dispatcherView({ running: false, current: null, last: null }, now).tone).toBe("off");
  });

  it("最近几次都出错：在跑，但单独提示", () => {
    const v = dispatcherView({ running: false, current: null, last: last("2026-12-09T11:59:00Z", { ok: false, error: "claude 没登录", consecutive_failures: 3 }) }, now);
    expect(v).toMatchObject({ tone: "warn", text: "调度器在跑，但最近 3 次都出错", detail: "claude 没登录" });
  });

  it("没有数据", () => {
    expect(dispatcherView(null, now).tone).toBe("off");
  });
});

describe("定时任务装没装（第 7 节的第一个条件）", () => {
  const task = (state: string, active: boolean) =>
    ({ state, active, text: "", label: "x", plist_path: "", log_path: "", interval_secs: 60, job_state: null, last_exit: null }) as never;
  const d: Dispatcher = { running: true, current: { pid: 1, started_at: "2026-12-09T11:59:00Z" }, last: null };

  it("没装、没加载、被停用：没有在运行，哪怕现在有一次调度在跑", () => {
    for (const s of ["not_installed", "not_loaded", "disabled"]) {
      const v = dispatcherView(d, now, task(s, false));
      expect(v.tone).toBe("off");
      expect(v.text).toBe("调度器没有在运行");
      expect(v.detail).toContain("在设置里安装");
    }
  });

  it("装着启用着，或者查不了（不是 macOS）：只看调度记录", () => {
    expect(dispatcherView(d, now, task("installed", true)).text).toBe("AI 正在工作");
    expect(dispatcherView(d, now, task("outdated", true)).text).toBe("AI 正在工作");
    expect(dispatcherView(d, now, task("unsupported", false)).text).toBe("AI 正在工作");
    expect(dispatcherView(d, now, null).text).toBe("AI 正在工作");
  });
});
