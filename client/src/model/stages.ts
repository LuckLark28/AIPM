// 阶段进度条：只列这个变更的通道实际走的阶段（aipm status --json 的 lane_stages，引擎读 lanes.yaml 给出）。
// 2026-12-09 定：点做完的阶段切到那一阶段的文档回看（只读），点当前阶段回来，没开始的阶段不能点。
import type { ChangeStatus } from "../engine/types";
import { hasDoc } from "./docs";
import { inReview, stageName, stateName } from "./labels";

export type StageStatus = "done" | "current" | "future";

export interface StageItem {
  stage: string;
  label: string;
  status: StageStatus;
  /** 当前阶段后面的说明（“等你批准”“AI 在做”）。 */
  note: string | null;
  clickable: boolean;
}

export function currentNote(c: ChangeStatus): string {
  if (c.suspended) return "暂缓";
  if (c.rereview?.state === "waiting") return "审查中";
  if (c.stage !== "develop" && inReview(c)) return "AI 在审查";
  return stateName(c.state);
}

/** 通道的阶段读不到（旧版引擎、lanes.yaml 里没有这条通道）时只显示当前阶段。 */
export function stageBar(c: ChangeStatus): StageItem[] {
  const stages = c.lane_stages;
  const list = stages && stages.includes(c.stage) ? stages : [c.stage];
  const at = list.indexOf(c.stage);
  return list.map((stage, i) => {
    const status: StageStatus = i < at ? "done" : i === at ? "current" : "future";
    return {
      stage,
      label: stageName(stage),
      status,
      note: status === "current" ? currentNote(c) : null,
      // 当前阶段可以点（回看时点它回来）；做完的阶段有文档才能点；没开始的不能点
      clickable: status === "current" || (status === "done" && hasDoc(c, stage)),
    };
  });
}

/** 点进度条上的一个阶段之后，回看的是哪个阶段（null 是回到当前阶段）。点了不能点的阶段时不变。 */
export function clickStage(items: StageItem[], stage: string, reviewing: string | null): string | null {
  const item = items.find((x) => x.stage === stage);
  if (!item || !item.clickable) return reviewing;
  return item.status === "current" ? null : stage;
}
