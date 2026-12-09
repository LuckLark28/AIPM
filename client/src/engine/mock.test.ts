import { describe, expect, it } from "vitest";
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

  it("写命令不执行、不假装成功；自动检查返回存下的结果", () => {
    expect(() => mockAct(["approve", "--change", "CHG-0002"])).toThrow(MOCK_WRITE);
    expect(() => mockAct(["cancel", "--change", "CHG-0002", "--reason", "x"])).toThrow(MOCK_WRITE);
    expect(mockAct(["check", "--change", "CHG-0002"])).toMatchObject({ ok: true, output: { passed: true } });
    expect(() => mockAct(["check", "--change", "CHG-0004"])).toThrow(MOCK_WRITE);
  });
});

describe("mock 引擎：接入项目和设置", () => {
  it("接入的示例目录只有接入用到的只读命令；示例项目有设置页的数据", async () => {
    const { MOCK_CONNECT, MOCK_PROJECT, mockEngine } = await import("./mock");
    expect(mockRun(["init", "--check"], MOCK_CONNECT)).toMatchObject({ ok: true, initialized: false });
    expect(mockRun(["config", "get"], MOCK_CONNECT)).toHaveProperty("items");
    expect(mockRun(["doctor", "signing"], MOCK_CONNECT)).toMatchObject({ ok: true });
    expect(() => mockRun(["inbox"], MOCK_CONNECT)).toThrow();
    expect(mockRun(["init", "--check"], MOCK_PROJECT)).toMatchObject({ initialized: true, root: MOCK_PROJECT });
    expect(mockRun(["config", "get"])).toHaveProperty("items");
    // 接入、改配置、定时任务、签名密钥都不执行，也不假装成功
    expect(() => mockAct(["init"])).toThrow(MOCK_WRITE);
    expect(() => mockAct(["config", "set", "commands.test", "pytest -q"])).toThrow(MOCK_WRITE);
    expect(mockAct(["doctor", "isolation"])).toMatchObject({ ok: false });
    await expect(mockEngine.scheduleInstall(MOCK_CONNECT)).rejects.toThrow(MOCK_WRITE);
    await expect(mockEngine.setSigningKey("/k")).rejects.toThrow(MOCK_WRITE);
    expect((await mockEngine.scheduleStatus(MOCK_CONNECT)).text).toContain("模拟");
  });
});
