import { describe, expect, it } from "vitest";
import type { CheckOutput, InboxItem } from "../engine/types";
import { buildCard, buildItemCard, lastChecks, needsCheck, type CheckState } from "./card";
import { change, checkOf, historyOf, inbox } from "./fixtures";

const approval = inbox.items.find((i) => i.change_id === "CHG-0002")!;
const done = (result: CheckOutput): CheckState => ({ running: false, result, error: null });
const failing = (ids: string[], afterReview: string | null = null): CheckOutput => ({
  change_id: "CHG-0002",
  stage: "design",
  passed: false,
  checks: ids.map((id) => ({ id, title: `检查 ${id}`, status: "fail", messages: [`${id} 的原话`] })),
  approve_after_review: afterReview,
});

describe("现在要你做的事：阶段审批", () => {
  it("自动检查通过：可以批准，按钮是退回修改和批准", () => {
    const card = buildCard(change("CHG-0002"), inbox.items, historyOf["CHG-0002"].events, done(checkOf["CHG-0002"]));
    expect(card).toMatchObject({ kind: "approval", needsYou: true, headline: "都准备好了，可以批准" });
    expect(card.actions.map((a) => [a.id, a.label, a.primary, a.disabled])).toEqual([
      ["reject", "退回修改", false, null],
      ["approve", "批准", true, null],
    ]);
    expect(card.checks).toEqual({ passed: true, failed: [], at: null });
    // 讨论入口照引擎的 discuss：这个示例项目的启动命令没有带守卫，开不了，写明原因
    expect(card.discuss?.label).toBe("先和 AI 讨论");
    expect(card.discuss?.note).toContain("--settings");
  });

  it("还没有当场的检查结果时，用流转记录里最近一次的", () => {
    const card = buildCard(change("CHG-0002"), inbox.items, historyOf["CHG-0002"].events);
    expect(card.headline).toBe("功能方案等你批准");
    expect(card.checks?.passed).toBe(true);
    expect(card.actions.find((a) => a.id === "approve")?.disabled).toBeNull();
  });

  it("检查还在跑：批准先不可点", () => {
    const card = buildCard(change("CHG-0002"), inbox.items, null, { running: true, result: null, error: null });
    expect(card.checking).toBe(true);
    expect(card.actions.find((a) => a.id === "approve")?.disabled).toBe("正在运行自动检查");
  });

  it("只差重新审查（引擎的 approve_after_review）：照样能批准，写明批准后审查者会再看一遍", () => {
    const card = buildCard(change("CHG-0002"), inbox.items, null, done(failing(["D4"], "spec")));
    expect(card.headline).toBe("AI 改过功能方案，批准后审查者会再看一遍");
    expect(card.actions.find((a) => a.id === "approve")?.disabled).toBeNull();
  });

  it("别的检查没通过：批准不了，列出没通过的检查和原话", () => {
    const card = buildCard(change("CHG-0002"), inbox.items, null, done(failing(["D2", "D4"])));
    expect(card.headline).toBe("现在批准不了：自动检查有 2 项没通过");
    expect(card.checkFailures).toEqual(["D2 检查 D2：D2 的原话", "D4 检查 D4：D4 的原话"]);
    expect(card.actions.find((a) => a.id === "approve")?.disabled).toBe("自动检查没通过");
  });

  it("检查运行不了：说原因，批准交给引擎判断", () => {
    const card = buildCard(change("CHG-0002"), inbox.items, null, { running: false, result: null, error: "超时" });
    expect(card.lines).toContain("自动检查运行不了：超时");
    expect(card.actions.find((a) => a.id === "approve")?.disabled).toBeNull();
  });

  it("还有待定问题时先说要回答几个，批准不可点", () => {
    const item: InboxItem = { ...approval, detail: { ...approval.detail, open_questions: { count: 2, ids: ["a", "b"] } } };
    const card = buildCard(change("CHG-0002"), [item], null, done(failing(["D3"])));
    expect(card.headline).toBe("批准前还要你回答 2 个问题");
    expect(card.openQuestions).toBe(2);
    expect(card.actions.find((a) => a.id === "approve")?.disabled).toBe("先回答待定问题");
  });

  it("重新审查没通过、签名作废：说明原因，可以看审查意见", () => {
    const rereview = { state: "voided", review: "spec", void_reason: "review_failed", void_reason_text: "重新审查没有通过", void_detail: "SC-1 不满足" };
    const item: InboxItem = { ...approval, detail: { ...approval.detail, rereview } };
    const card = buildCard(change("CHG-0002"), [item], null, done(failing(["D4"])));
    expect(card.headline).toBe("重新审查没有通过，这次批准作废");
    expect(card.lines.slice(0, 2)).toEqual(["SC-1 不满足", "让 AI 按意见改完，再批准一次。"]);
    expect(card.reviewKind).toBe("spec");
    expect(card.checkFailures).toEqual(["D4 检查 D4：D4 的原话"]);
    expect(card.actions.find((a) => a.id === "approve")?.disabled).toBe("自动检查没通过");
  });

  it("等审批的变更才运行自动检查", () => {
    expect(needsCheck(inbox.items, change("CHG-0002"))).toBe(true);
    expect(needsCheck(inbox.items, change("CHG-0003"))).toBe(false);
    expect(needsCheck(inbox.items, change("CHG-0004"))).toBe(false);
  });
});

describe("现在要你做的事：别的事项", () => {
  it("上报的问题：原话、谁问的、两个按钮", () => {
    const card = buildCard(change("CHG-0003"), inbox.items);
    expect(card.kind).toBe("question");
    expect(card.headline).toBe("AI 有问题要你决定");
    expect(card.quote).toContain("分隔符");
    expect(card.lines[0]).toMatch(/^designer 在功能方案阶段问的/);
    expect(card.actions.map((a) => [a.id, a.label])).toEqual([
      ["needs-plan-change", "这需要改方案，让 AI 提修改请求"],
      ["answer", "发送回答"],
    ]);
    expect(card.item?.detail?.question_id).toBe("Q-1");
  });

  it("修改请求：主张、证据、建议的改动，同意和不同意", () => {
    const item: InboxItem = {
      ...approval,
      type: "change_request",
      text: "截断规则和 intent 冲突",
      detail: { cr_id: "CR-001", level: "L3", target: "spec", raised_by: "dev", evidence: [{ ref: "spec.md", quote: "截断" }], proposed_change: "改成报错", blocking_tasks: ["T-02"] },
    };
    const card = buildCard(change("CHG-0002"), [item]);
    expect(card.headline).toBe("AI 想改已批准的功能方案，等你决定");
    expect(card.quote).toBe("截断规则和 intent 冲突");
    expect(card.lines[0]).toBe("修改请求 CR-001（L3）· 提出的角色：dev · 卡住了 1 个任务：T-02");
    expect(card.details).toEqual([
      { label: "证据", text: "spec.md：截断" },
      { label: "建议的改动", text: "改成报错" },
    ]);
    expect(card.actions.map((a) => a.id)).toEqual(["cr-reject", "cr-accept"]);
  });

  it("交给人的暂停：退回和恢复", () => {
    const item: InboxItem = { ...approval, type: "paused", title: "V7：同一个测试修了 3 次没通过", text: "TS-04 没通过" };
    expect(buildCard(change("CHG-0002"), [item]).actions.map((a) => [a.id, a.label])).toEqual([
      ["regress", "退回……"],
      ["resume", "恢复"],
    ]);
    expect(buildCard(change("CHG-0002"), [{ ...item, type: "approved_doc_edited" }]).actions[1].label).toBe("恢复文档后继续");
  });

  it("后面批次的事项：按钮照样显示，不可点", () => {
    const item: InboxItem = { ...approval, type: "release_approval", stage: "deploy" };
    const card = buildCard(change("CHG-0002"), [item]);
    expect(card.actions.map((a) => [a.id, a.disabled])).toEqual([
      [null, "下一批实现"],
      [null, "下一批实现"],
    ]);
  });

  it("项目级的问题也能回答", () => {
    const item: InboxItem = { ...approval, type: "question", change_id: null, detail: { question_id: "SIG-0009", role: "triager", stage: null, signal: "SIG-0009" } };
    const card = buildItemCard(item);
    expect(card.kind).toBe("question");
    expect(card.lines[0]).toMatch(/^triager 问的（项目级/);
  });
});

describe("现在不需要你", () => {
  it("写明，并说现在在干什么", () => {
    expect(buildCard(change("CHG-0004"), inbox.items)).toMatchObject({ needsYou: false, headline: "现在不需要你", lines: ["AI 正在写功能方案。"], actions: [] });
    expect(buildCard(change("CHG-0001"), inbox.items).lines).toEqual(["已上线，已关闭。"]);
    expect(buildCard(change("CHG-0007"), inbox.items).lines[0]).toMatch(/^已废弃。/);
  });

  it("暂缓的可以恢复", () => {
    const card = buildCard(change("CHG-0006"), inbox.items);
    expect(card.kind).toBe("suspended");
    expect(card.lines[0]).toBe("已暂缓：先把命令行改名做完再做这个。恢复之前 AI 不会接着做。");
    expect(card.actions.map((a) => [a.id, a.label])).toEqual([["resume", "恢复"]]);
  });

  it("已签名、等重新审查：谁什么时候签的，可以撤回签名或退回", () => {
    const c = { ...change("CHG-0002"), rereview: { state: "waiting", by: "alice", signed_at: "2026-12-09T05:00:00Z", review: "spec" } };
    const card = buildCard(c, []);
    expect(card.kind).toBe("rereview");
    expect(card.lines[0]).toBe("已批准，审查者正在看 AI 改过的地方。通过后自动进入下一阶段，不用等在这里。");
    expect(card.lines[1]).toMatch(/^alice 在 .+ 签的名/);
    expect(card.actions.map((a) => a.id)).toEqual(["withdraw", "reject"]);
  });
});

describe("自动检查", () => {
  it("取这个阶段最近的一次", () => {
    const events = [
      { at: "1", type: "gates", stage: "design", passed: false, results: [{ id: "D2", status: "fail" }, { id: "D1", status: "pass" }] },
      { at: "2", type: "gates", stage: "plan", passed: true, results: [] },
    ];
    expect(lastChecks(events, "design")).toEqual({ passed: false, failed: ["D2"], at: "1" });
    expect(lastChecks(events, "architect")).toBeNull();
    expect(lastChecks(null, "design")).toBeNull();
  });
});
