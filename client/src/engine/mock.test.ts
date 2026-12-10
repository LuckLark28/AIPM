import { describe, expect, it } from "vitest";
import type { DiscussMessage } from "./types";
import { mockAct, mockRun, MOCK_WRITE } from "./mock";

// mock 模式在 vitest 里也能用 import.meta.glob（vite 处理）
describe("mock 引擎", () => {
  it("只有白名单里的只读命令有数据", () => {
    expect(mockRun(["inbox"])).toHaveProperty("items");
    expect(mockRun(["status", "--change", "CHG-0002"])).toMatchObject({ changes: [{ change_id: "CHG-0002" }] });
    expect(() => mockRun(["approve", "--change", "CHG-0002"])).toThrow();
    expect(() => mockRun(["history", "--change", "CHG-9999"])).toThrow();
    expect(mockRun(["open-question", "list", "--change", "CHG-0002"])).toHaveProperty("questions");
  });

  it("新需求建议和发布审核单有存下的结果；批准、发布、准备签名都不执行", async () => {
    expect(mockRun(["candidate", "show", "CAND-0001"])).toMatchObject({ id: "CAND-0001", doc: { ready: true } });
    expect(mockRun(["open-question", "list", "--candidate", "CAND-0001"])).toHaveProperty("questions");
    expect(mockRun(["deploy", "show", "--change", "CHG-0001"])).toMatchObject({ change_id: "CHG-0001", live: { ok: true } });
    for (const args of [["deploy", "run", "--change", "CHG-0001"], ["rollback", "run", "--change", "CHG-0001", "--reason", "x"], ["candidate", "approve", "CAND-0001"], ["signal", "dismiss", "SIG-0001", "--reason", "x"]])
      expect(() => mockAct(args)).toThrow(MOCK_WRITE);
    const { mockEngine, MOCK_PROJECT } = await import("./mock");
    await expect(mockEngine.prepareSigning(MOCK_PROJECT, true)).rejects.toThrow(MOCK_WRITE);
  });

  it("写命令不执行、不假装成功；自动检查返回存下的结果", () => {
    expect(() => mockAct(["approve", "--change", "CHG-0002"])).toThrow(MOCK_WRITE);
    expect(() => mockAct(["cancel", "--change", "CHG-0002", "--reason", "x"])).toThrow(MOCK_WRITE);
    expect(mockAct(["check", "--change", "CHG-0002"])).toMatchObject({ ok: true, output: { passed: true } });
    expect(() => mockAct(["check", "--change", "CHG-0004"])).toThrow(MOCK_WRITE);
  });
});

describe("mock 引擎：接入项目和设置", () => {
  it("接入的示例目录和示例项目都有设置页的数据", async () => {
    const { MOCK_CONNECT, MOCK_PROJECT, mockEngine } = await import("./mock");
    expect(mockRun(["init", "--check"], MOCK_CONNECT)).toMatchObject({ ok: true, initialized: false });
    expect(mockRun(["config", "get"], MOCK_CONNECT)).toHaveProperty("items");
    expect(mockRun(["doctor", "signing"], MOCK_CONNECT)).toMatchObject({ ok: true });
    expect(() => mockRun(["history", "--change", "CHG-0001"], MOCK_CONNECT)).toThrow();
    expect(mockRun(["init", "--check"], MOCK_PROJECT)).toMatchObject({ initialized: true, root: MOCK_PROJECT });
    expect(mockRun(["config", "get"])).toHaveProperty("items");
    // 改配置、初始化、定时任务、签名密钥都不执行，也不假装成功
    expect(() => mockAct(["onboard", "start"])).toThrow(MOCK_WRITE);
    expect(() => mockAct(["config", "set", "commands.test", "pytest -q"])).toThrow(MOCK_WRITE);
    expect(mockAct(["doctor", "isolation"])).toMatchObject({ ok: false });
    await expect(mockEngine.scheduleInstall(MOCK_CONNECT)).rejects.toThrow(MOCK_WRITE);
    await expect(mockEngine.setSigningKey("/k")).rejects.toThrow(MOCK_WRITE);
    await expect(mockEngine.claudeTokenDelete()).rejects.toThrow(MOCK_WRITE);
    expect(() => mockAct(["config", "env", "add", "CLAUDE_CODE_OAUTH_TOKEN"])).toThrow(MOCK_WRITE);
    expect((await mockEngine.scheduleStatus(MOCK_CONNECT)).text).toContain("模拟");
  });

  it("打开项目：先要令牌（内容不留），再进主窗口、正在初始化；示例项目照旧", async () => {
    const { MOCK_CONNECT, MOCK_PROJECT, mockEngine, setMockOnboard } = await import("./mock");
    setMockOnboard(null);
    expect(await mockEngine.connect(MOCK_PROJECT, false)).toEqual({ ready: true, stop: null });
    expect(mockRun(["onboard", "show"])).toMatchObject({ state: "none", needed: false });
    expect(await mockEngine.pickFolder()).toBe(MOCK_CONNECT);
    expect(await mockEngine.connect(MOCK_CONNECT, false)).toMatchObject({ ready: false, stop: { at: "token" } });
    await mockEngine.claudeTokenSave("sk-ant-oat01-example-value");
    const status = await mockEngine.claudeTokenStatus();
    expect(status).toMatchObject({ stored: true, problem: expect.stringContaining("模拟") });
    expect(JSON.stringify(status)).not.toContain("sk-ant");
    expect(await mockEngine.connect(MOCK_CONNECT, false)).toEqual({ ready: true, stop: null });
    expect(mockRun(["onboard", "show"], MOCK_CONNECT)).toMatchObject({ state: "running", step: "survey" });
    for (const args of [["inbox"], ["status", "--all"], ["draft", "list"]]) expect(mockRun(args, await mockEngine.openProject(MOCK_CONNECT))).toBeTruthy();
  });

  it("网址参数切换的每种状态都有数据", async () => {
    const { MOCK_CONNECT, MOCK_PROJECT, mockEngine, setMockOnboard } = await import("./mock");
    const seen = async (m: Parameters<typeof setMockOnboard>[0], skip = false) => {
      setMockOnboard(m);
      const o = await mockEngine.connect(MOCK_CONNECT, skip);
      return [o.ready, o.stop?.at ?? null, (mockRun(["onboard", "show"], MOCK_CONNECT) as { state: string }).state];
    };
    for (const m of ["queued", "running", "done", "blocked"] as const) expect(await seen(m)).toEqual([true, null, m]);
    expect(await seen("schedule")).toEqual([true, "schedule", "queued"]);
    expect(await seen("claude")).toEqual([false, "claude", "none"]);
    expect(await seen("claude", true)).toEqual([true, "claude", "none"]);
    expect(await seen("token")).toEqual([false, "token", "none"]);
    expect(await seen("folder")).toEqual([false, "folder", "none"]);
    expect((await mockEngine.connect(MOCK_PROJECT, false)).ready).toBe(true);
    setMockOnboard(null);
  });
});

describe("mock 引擎：讨论和草稿（第四批）", () => {
  it("草稿的内容和核对有存下的结果；新建、丢弃、交给引擎、改隔离都不执行", () => {
    expect(mockRun(["draft", "show", "D-0001"])).toMatchObject({ check: { ready: true } });
    expect(mockRun(["draft", "check", "D-0001", "--lane", "feature"])).toHaveProperty("gates");
    expect(() => mockRun(["draft", "show", "D-0009"])).toThrow();
    for (const args of [
      ["draft", "new", "--title", "x", "--lane", "feature"],
      ["draft", "discard", "D-0001"],
      ["new", "--draft", "D-0001"],
      ["config", "set", "isolation.mode", "required"],
      ["config", "set", "isolation.session.replace_claude_sandbox", "true"],
    ]) {
      expect(() => mockAct(args)).toThrow(MOCK_WRITE);
    }
  });

  it("讨论回放存下的一轮，开头写明是模拟的；结束后进程退出", async () => {
    const { mockEngine, MOCK_PROJECT, MOCK_DISCUSS_NOTE, setMockDiscussPace } = await import("./mock");
    setMockDiscussPace(1);
    const got: DiscussMessage[] = [];
    const stop = await mockEngine.onDiscussEvent((m) => got.push(m));
    expect(await mockEngine.discussStart(MOCK_PROJECT, "D-0001", false, "t1")).toEqual({ token: "t1", reused: false });
    expect(await mockEngine.discussStart(MOCK_PROJECT, "D-0001", false, "t2")).toEqual({ token: "t1", reused: true });
    await mockEngine.discussSend("t1", "想导出 CSV", "c1");
    await new Promise((r) => setTimeout(r, 50));
    expect(got[0]).toMatchObject({ kind: "line", line: { type: "opened" } });
    expect(got[1]).toMatchObject({ kind: "raw", text: MOCK_DISCUSS_NOTE });
    const types = got.filter((m) => m.kind === "line").map((m) => (m.kind === "line" ? m.line.type : ""));
    expect(types[0]).toBe("opened");
    expect(types.at(-1)).toBe("turn_done");
    expect(got.some((m) => m.kind === "line" && m.line.type === "output" && m.line.kind === "text" && m.line.message_id === "c1")).toBe(true);
    await mockEngine.discussEnd("t1");
    expect(got.at(-1)).toMatchObject({ kind: "exit", reason: "stopped" });
    expect(await mockEngine.discussList()).toEqual([]);
    // 没有存下样例的对象：拒绝
    await mockEngine.discussStart(MOCK_PROJECT, "CHG-0005", false, "t3");
    await new Promise((r) => setTimeout(r, 20));
    expect(got.some((m) => m.kind === "line" && m.line.type === "refused" && m.target === "CHG-0005")).toBe(true);
    stop();
    await expect(mockEngine.claudePrepare()).rejects.toThrow(MOCK_WRITE);
    expect((await mockEngine.claudeInfo()).note).toContain("模拟");
  });
});
