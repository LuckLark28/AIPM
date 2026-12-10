// 总览的表（画布 Overview）：等你处理、AI 在做、草稿的每一条一行，顺序和左栏一样。字段都来自 inbox、status、drafts，没有的写“—”。
import type { ChangeStatus, Draft, InboxItem } from "../engine/types";
import type { EntryTone, Groups, ListEntry } from "./groups";
import { stageName } from "./labels";
import { stageBar, type StageStatus } from "./stages";
import type { TabRef } from "./tabs";

export type OverviewFilter = "all" | "waiting" | "working" | "draft";

export interface OverviewRow {
  id: string;
  group: Exclude<OverviewFilter, "all">;
  ref: TabRef;
  item?: string;
  tone: EntryTone;
  title: string;
  /** 变更号、草稿号；项目级的事项没有 */
  code: string | null;
  lane: string | null;
  stage: string | null;
  /** 这条通道走的阶段，画成小格 */
  bars: StageStatus[];
  now: string;
  /** 等了多久（秒）；只有等你处理的有 */
  waiting: number | null;
  updated: string | null;
}

export function overviewRows(groups: Groups, changes: ChangeStatus[], drafts: Draft[], items: InboxItem[]): OverviewRow[] {
  const byId = new Map(changes.map((c) => [c.change_id, c]));
  const row = (group: OverviewRow["group"], e: ListEntry): OverviewRow => {
    const ref = e.ref;
    const c = ref.kind === "change" ? byId.get(ref.id) : undefined;
    const d = ref.kind === "draft" ? drafts.find((x) => x.id === ref.id) : undefined;
    const item = items.find((i) => i.key === e.item);
    return {
      id: e.id,
      group,
      ref,
      item: e.item,
      tone: e.tone,
      title: e.title,
      code: c?.change_id ?? d?.id ?? (ref.kind === "candidate" ? ref.id : null),
      lane: c?.lane ?? d?.lane ?? null,
      stage: c ? stageName(c.stage) : null,
      bars: c ? stageBar(c).map((s) => s.status) : [],
      now: ref.kind === "candidates" ? `${e.short}，等你评审` : e.subtitle.split(" · ").slice(0, item?.waiting_seconds != null ? -1 : undefined).join(" · "),
      waiting: item?.waiting_seconds ?? null,
      updated: c?.updated_at ?? d?.updated_at ?? null,
    };
  };
  return [...groups.waiting.map((e) => row("waiting", e)), ...groups.working.map((e) => row("working", e)), ...groups.drafts.map((e) => row("draft", e))];
}

export function filterRows(rows: OverviewRow[], filter: OverviewFilter, query: string): OverviewRow[] {
  const q = query.trim().toLowerCase();
  return rows.filter((r) => (filter === "all" || r.group === filter) && (!q || `${r.title} ${r.code ?? ""}`.toLowerCase().includes(q)));
}
