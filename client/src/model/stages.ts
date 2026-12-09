// 阶段进度条：只列这个变更的通道实际走的阶段（项目的 lanes.yaml 里 lanes.<通道>.stages，原样读出来）。
// 2026-12-09 定：点做完的阶段切到那一阶段的文档回看（只读），点当前阶段回来，没开始的阶段不能点。
import { parse } from "yaml";
import type { ChangeStatus } from "../engine/types";
import { stageName, stateName, STAGE_DOCS } from "./labels";

export type StageStatus = "done" | "current" | "future";

export interface StageItem {
  stage: string;
  label: string;
  status: StageStatus;
  /** 当前阶段后面的说明（“等你批准”“AI 在做”）。 */
  note: string | null;
  clickable: boolean;
}

/** 从 lanes.yaml 的文本里取出每条通道的阶段列表。读不出来时返回 null（界面上只显示当前阶段）。 */
export function laneStages(lanesYaml: string | null): Record<string, string[]> | null {
  if (!lanesYaml) return null;
  try {
    const doc = parse(lanesYaml) as { lanes?: Record<string, { stages?: unknown }> } | null;
    const out: Record<string, string[]> = {};
    for (const [lane, def] of Object.entries(doc?.lanes ?? {})) {
      if (Array.isArray(def?.stages) && def.stages.every((s) => typeof s === "string")) out[lane] = def.stages as string[];
    }
    return Object.keys(out).length ? out : null;
  } catch {
    return null;
  }
}

export function currentNote(c: ChangeStatus): string {
  if (c.suspended) return "暂缓";
  if (c.rereview?.state === "waiting") return "审查中";
  return stateName(c.state);
}

export function hasDoc(stage: string): boolean {
  return stage in STAGE_DOCS;
}

export function stageBar(stages: string[] | null | undefined, c: ChangeStatus, docExists: (stage: string) => boolean = hasDoc): StageItem[] {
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
      clickable: status === "current" || (status === "done" && docExists(stage)),
    };
  });
}

/** 点进度条上的一个阶段之后，回看的是哪个阶段（null 是回到当前阶段）。点了不能点的阶段时不变。 */
export function clickStage(items: StageItem[], stage: string, reviewing: string | null): string | null {
  const item = items.find((x) => x.stage === stage);
  if (!item || !item.clickable) return reviewing;
  return item.status === "current" ? null : stage;
}
