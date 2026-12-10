// 右栏的“信息”：status 和 inbox 里有的字段一行一项，没有的不列，不推算。
import type { ChangeStatus, InboxItem } from "../engine/types";
import { currentNote } from "./stages";
import { stageName } from "./labels";
import { clock, duration } from "./time";

export interface InfoRow {
  label: string;
  text: string;
  lane?: string;
}

export function infoRows(c: ChangeStatus, items: InboxItem[]): InfoRow[] {
  const rows: InfoRow[] = [
    { label: "变更号", text: c.change_id },
    { label: "通道", text: "引擎判定", lane: c.lane },
    { label: "阶段", text: `${stageName(c.stage)} · ${currentNote(c)}` },
  ];
  const waits = items.filter((i) => i.change_id === c.change_id && i.waiting_seconds != null).map((i) => i.waiting_seconds as number);
  if (waits.length) rows.push({ label: "等你多久", text: duration(Math.max(...waits)) });
  const tasks = Object.values(c.tasks ?? {});
  if (tasks.length) rows.push({ label: "任务", text: `完成 ${tasks.filter((t) => t.status === "done").length}/${tasks.length}` });
  if (c.approval_reasons?.length) rows.push({ label: "要你批准", text: c.approval_reasons.join("；") });
  for (const a of c.approvals ?? []) {
    if (a.decision === "approved") rows.push({ label: `${stageName(a.stage)}批准`, text: `${a.by} · ${clock(a.at)}` });
  }
  if (c.running_sessions?.length) rows.push({ label: "在跑的会话", text: c.running_sessions.map((s) => s.role ?? s.key).join("、") });
  if (c.branch) rows.push({ label: "分支", text: c.branch });
  rows.push({ label: "提出", text: clock(c.created_at) }, { label: "最后更新", text: clock(c.updated_at) });
  return rows;
}
