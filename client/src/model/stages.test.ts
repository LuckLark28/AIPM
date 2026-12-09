import { describe, expect, it } from "vitest";
import { change, files } from "./fixtures";
import { clickStage, laneStages, stageBar } from "./stages";

const lanes = laneStages(files["lanes.yaml"])!;

describe("通道的阶段（项目的 lanes.yaml）", () => {
  it("每条通道只列它走的阶段", () => {
    expect(lanes.feature).toEqual(["plan", "design", "architect", "develop", "deploy", "maintain"]);
    expect(lanes.minor).toEqual(["plan", "architect", "develop", "deploy"]);
    expect(lanes.hotfix).toEqual(["develop", "deploy"]);
  });

  it("读不出来时返回 null", () => {
    expect(laneStages(null)).toBeNull();
    expect(laneStages("lanes: [")).toBeNull();
    expect(laneStages("version: 1")).toBeNull();
  });
});

describe("阶段进度条", () => {
  it("功能方案等批准：需求做完可以点，功能方案是当前，后面的不能点", () => {
    const bar = stageBar(lanes.feature, change("CHG-0002"));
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
    const bar = stageBar(lanes.feature, change("CHG-0001"));
    expect(bar.find((s) => s.stage === "develop")).toMatchObject({ status: "done", clickable: false });
    expect(bar.find((s) => s.stage === "architect")).toMatchObject({ status: "done", clickable: true });
    expect(bar.find((s) => s.stage === "maintain")).toMatchObject({ status: "current", note: "已完成" });
  });

  it("暂缓的写暂缓，AI 在做的写 AI 在做", () => {
    expect(stageBar(lanes.feature, change("CHG-0006")).find((s) => s.status === "current")?.note).toBe("暂缓");
    expect(stageBar(lanes.feature, change("CHG-0004")).find((s) => s.status === "current")?.note).toBe("AI 在做");
    expect(stageBar(lanes.feature, change("CHG-0007")).find((s) => s.status === "current")?.note).toBe("已废弃");
  });

  it("没有通道定义时只显示当前阶段", () => {
    expect(stageBar(null, change("CHG-0002")).map((s) => s.stage)).toEqual(["design"]);
    expect(stageBar(["develop", "deploy"], change("CHG-0002")).map((s) => s.stage)).toEqual(["design"]);
  });

  it("点做完的阶段进回看，点当前阶段回来，点没开始的不变", () => {
    const bar = stageBar(lanes.feature, change("CHG-0002"));
    expect(clickStage(bar, "plan", null)).toBe("plan");
    expect(clickStage(bar, "design", "plan")).toBeNull();
    expect(clickStage(bar, "architect", "plan")).toBe("plan");
    expect(clickStage(bar, "architect", null)).toBeNull();
    expect(clickStage(bar, "nonexistent", "plan")).toBe("plan");
  });
});
