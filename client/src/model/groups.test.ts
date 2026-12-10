import { describe, expect, it } from "vitest";
import type { ChangeStatus, Inbox, InboxItem } from "../engine/types";
import { changes, drafts, inbox } from "./fixtures";
import { buildGroups, isLive } from "./groups";

const ids = (list: { ref: { kind: string; id?: string } }[]) => list.map((e) => (e.ref.kind === "change" ? e.ref.id : e.ref.kind));

describe("左栏分组（真实引擎输出）", () => {
  const g = buildGroups(inbox, changes, drafts);

  it("等你处理照引擎给的顺序，新需求建议合成一条", () => {
    expect(inbox.items.map((i) => i.change_id ?? i.type)).toEqual(["CHG-0002", "CHG-0005", "CHG-0003", "candidate"]);
    expect(ids(g.waiting)).toEqual(["CHG-0002", "CHG-0005", "CHG-0003", "candidates"]);
    expect(g.waitingCount).toBe(4);
    expect(g.waiting[0]).toMatchObject({ title: "slugify 支持长度上限" });
    expect(g.waiting[0].subtitle).toMatch(/^功能方案等你批准 · \d+ (秒|分钟)$/);
    expect(g.waiting[1].subtitle).toMatch(/^需求等你批准/);
    expect(g.waiting[2].subtitle).toMatch(/^AI 有问题问你/);
    expect(g.waiting[3]).toMatchObject({ title: "新需求建议", short: "1 条" });
    expect(g.waiting[0].short).toMatch(/^功能方案 \d+(秒|分)$/);
    expect(g.waiting[2].short).toMatch(/^有提问 /);
  });

  it("AI 在做：进行中、不在等你处理里", () => {
    expect(ids(g.working)).toEqual(["CHG-0004"]);
    expect(g.working[0]).toMatchObject({ subtitle: "正在写功能方案", short: "写功能方案", tone: "ai" });
  });

  it("草稿、已上线、暂缓、废弃", () => {
    expect(g.drafts.map((d) => d.title)).toEqual(["导出词频统计为 CSV"]);
    expect(g.live.map((c) => c.change_id)).toEqual(["CHG-0001"]);
    expect(g.suspended.map((c) => c.change_id)).toEqual(["CHG-0006"]);
    expect(g.cancelled.map((c) => c.change_id)).toEqual(["CHG-0007"]);
  });

  it("每个变更只在一组里", () => {
    const all = [...ids(g.waiting), ...ids(g.working), ...[...g.live, ...g.suspended, ...g.cancelled].map((c) => c.change_id)].filter((x) => x?.startsWith("CHG"));
    expect(new Set(all).size).toBe(changes.length);
  });
});

describe("左栏分组（边界）", () => {
  const base = changes[0];
  const mk = (over: Partial<ChangeStatus>): ChangeStatus => ({ ...base, ...over });

  it("没有 inbox 时都不算等你处理", () => {
    const g = buildGroups(null, [mk({ change_id: "CHG-1", stage: "design", state: "in_progress" })], []);
    expect(g.waiting).toEqual([]);
    expect(ids(g.working)).toEqual(["CHG-1"]);
  });

  it("已上线：maintain 观察期内或 done；等评估的在等你处理里", () => {
    expect(isLive(mk({ stage: "maintain", state: "in_progress" }))).toBe(true);
    expect(isLive(mk({ stage: "deploy", state: "done" }))).toBe(true); // hotfix 没有 maintain
    expect(isLive(mk({ stage: "maintain", state: "awaiting_evaluation" }))).toBe(false);
    expect(isLive(mk({ stage: "deploy", state: "awaiting_release" }))).toBe(false);
  });

  it("项目级的事项（没有所属的变更）打开成单独的一页，事故标成警示色", () => {
    const item = (over: Partial<InboxItem>): InboxItem => ({ ...inbox.items[0], ...over });
    const box: Inbox = {
      ...inbox,
      items: [item({ type: "incident", key: "incident:SIG-9", change_id: null, title: "事故：首页打不开", waiting_seconds: 120 }), item({ type: "candidate", key: "c1" }), item({ type: "candidate", key: "c2" })],
    };
    const g = buildGroups(box, [], []);
    expect(g.waiting.map((e) => e.ref)).toEqual([{ kind: "item", key: "incident:SIG-9" }, { kind: "candidates" }]);
    expect(g.waiting[0]).toMatchObject({ title: "事故：首页打不开", subtitle: "事故 · 2 分钟", short: "事故 2分", tone: "bad" });
    expect(g.waiting[1].short).toBe("2 条");
  });

  it("同一个需求有两件事等你：各列一条，列表里的 id 不重复", () => {
    const box: Inbox = { ...inbox, items: [inbox.items[0], { ...inbox.items[0], type: "change_request", key: "cr:CHG-0002:CR-001" }] };
    const g = buildGroups(box, changes, []);
    expect(g.waiting.map((e) => e.subtitle.split(" · ")[0])).toEqual(["功能方案等你批准", "修改请求等你裁决"]);
    expect(new Set(g.waiting.map((e) => e.id)).size).toBe(2);
  });

  it("从左栏点哪一件事就带上哪一件；逾期的复盘开评审页", () => {
    const box: Inbox = { ...inbox, items: [inbox.items[0], { ...inbox.items[0], type: "postmortem_overdue", key: "postmortem_overdue:CAND-0003", change_id: null, detail: { candidate_id: "CAND-0003" } }] };
    const g = buildGroups(box, changes, []);
    expect(g.waiting[0].item).toBe(inbox.items[0].key);
    expect(g.waiting[1].ref).toEqual({ kind: "candidate", id: "CAND-0003" });
  });

  it("开发中显示任务进度，等重新审查的写明", () => {
    const g = buildGroups(null, [
      mk({ change_id: "CHG-1", stage: "develop", state: "in_progress", tasks: { "T-01": { status: "done" }, "T-02": { status: "in_progress" } } }),
      mk({ change_id: "CHG-2", stage: "design", state: "awaiting_approval", rereview: { state: "waiting" } }),
    ], []);
    expect(g.working.map((e) => e.subtitle)).toEqual(["开发中 · 任务完成 1/2", "已签名，审查者在看"]);
    expect(g.working.map((e) => e.short)).toEqual(["开发 1/2", "重新审查"]);
  });
});
