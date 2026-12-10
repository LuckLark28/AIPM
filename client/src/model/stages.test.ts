import { describe, expect, it } from "vitest";
import { change } from "./fixtures";
import { doing } from "./labels";
import { clickStage, stageBar } from "./stages";

describe("阶段进度条", () => {
  it("只列通道走的阶段（status --json 的 lane_stages）", () => {
    expect(stageBar(change("CHG-0002")).map((s) => s.stage)).toEqual(["plan", "design", "architect", "develop", "deploy", "maintain"]);
    expect(stageBar({ ...change("CHG-0002"), lane_stages: ["plan", "architect", "develop", "deploy"], stage: "architect" }).map((s) => s.stage)).toEqual([
      "plan",
      "architect",
      "develop",
      "deploy",
    ]);
  });

  it("方案写完、审查者在跑：写审查，不写“在做”；裁决修改请求不算审查", () => {
    const c = { ...change("CHG-0004"), stage: "architect" };
    const run = (key: string) => ({ ...c, running_sessions: [{ key, role: "reviewer" }] });
    const note = (x: typeof c) => stageBar(x).find((s) => s.status === "current")?.note;
    expect(note(run("CHG-0004:reviewer:review"))).toBe("AI 在审查");
    expect(doing(run("CHG-0004:reviewer:review-spec"))).toBe("审查技术方案");
    expect(note(run("CHG-0004:reviewer:resolve-CR-001"))).toBe("AI 在做");
    expect(doing(c)).toBe("写技术方案");
  });

  it("功能方案等批准：需求做完可以点，功能方案是当前，后面的不能点", () => {
    const bar = stageBar(change("CHG-0002"));
    expect(bar.map((s) => [s.label, s.status, s.clickable, s.note])).toEqual([
      ["需求", "done", true, null],
      ["功能方案", "current", true, "等你批准"],
      ["技术方案", "future", false, null],
      ["开发", "future", false, null],
      ["发布", "future", false, null],
      ["上线观察", "future", false, null],
    ]);
  });

  it("做完但没有文档的阶段（开发）不能点", () => {
    const bar = stageBar(change("CHG-0001"));
    expect(bar.find((s) => s.stage === "develop")).toMatchObject({ status: "done", clickable: false });
    expect(bar.find((s) => s.stage === "architect")).toMatchObject({ status: "done", clickable: true });
    expect(bar.find((s) => s.stage === "maintain")).toMatchObject({ status: "current", note: "已完成" });
  });

  it("暂缓的写暂缓，AI 在做的写 AI 在做", () => {
    expect(stageBar(change("CHG-0006")).find((s) => s.status === "current")?.note).toBe("暂缓");
    expect(stageBar(change("CHG-0004")).find((s) => s.status === "current")?.note).toBe("AI 在做");
    expect(stageBar(change("CHG-0007")).find((s) => s.status === "current")?.note).toBe("已废弃");
  });

  it("没有通道的阶段（旧版引擎）时只显示当前阶段", () => {
    expect(stageBar({ ...change("CHG-0002"), lane_stages: null }).map((s) => s.stage)).toEqual(["design"]);
    expect(stageBar({ ...change("CHG-0002"), lane_stages: ["develop", "deploy"] }).map((s) => s.stage)).toEqual(["design"]);
  });

  it("点做完的阶段进回看，点当前阶段回来，点没开始的不变", () => {
    const bar = stageBar(change("CHG-0002"));
    expect(clickStage(bar, "plan", null)).toBe("plan");
    expect(clickStage(bar, "design", "plan")).toBeNull();
    expect(clickStage(bar, "architect", "plan")).toBe("plan");
    expect(clickStage(bar, "architect", null)).toBeNull();
    expect(clickStage(bar, "nonexistent", "plan")).toBe("plan");
  });
});
