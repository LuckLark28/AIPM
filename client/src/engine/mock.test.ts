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
