import { describe, expect, it } from "vitest";
import { mockRun } from "./mock";

// mock 模式在 vitest 里也能用 import.meta.glob（vite 处理）
describe("mock 引擎", () => {
  it("只有白名单里的只读命令有数据", () => {
    expect(mockRun(["inbox"])).toHaveProperty("items");
    expect(mockRun(["status", "--change", "CHG-0002"])).toMatchObject({ changes: [{ change_id: "CHG-0002" }] });
    expect(() => mockRun(["approve", "--change", "CHG-0002"])).toThrow();
    expect(() => mockRun(["history", "--change", "CHG-9999"])).toThrow();
  });
});
