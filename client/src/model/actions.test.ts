import { describe, expect, it } from "vitest";
import type { ActOutcome } from "../engine/types";
import { argv, CR_ACCEPT_REASON, dialogArgs, dialogFor, NEEDS_PLAN_CHANGE, regressTargets, RESUME_REASON, resultView } from "./actions";
import { change } from "./fixtures";

// 参数的写法要和命令层的写命令白名单（src-tauri/core/src/engine.rs 的 WRITE）一致：那边的测试用的是同样的几种
describe("写命令的参数", () => {
  it("每个按钮一种固定的写法", () => {
    expect(argv.check("CHG-0002")).toEqual(["check", "--change", "CHG-0002"]);
    expect(argv.approve("CHG-0002")).toEqual(["approve", "--change", "CHG-0002"]);
    expect(argv.withdraw("CHG-0002", "再改改")).toEqual(["approve", "--withdraw", "--change", "CHG-0002", "--reason", "再改改"]);
    expect(argv.reject("CHG-0002", "AC-1")).toEqual(["reject", "--change", "CHG-0002", "--reason", "AC-1"]);
    expect(argv.resolveText("CHG-0002", "spec.md:3281e503", "截断")).toEqual(["open-question", "resolve", "spec.md:3281e503", "--change", "CHG-0002", "--text", "截断"]);
    expect(argv.resolveOption("CHG-0002", "spec.md:3281e503", 1)).toEqual(["open-question", "resolve", "spec.md:3281e503", "--change", "CHG-0002", "--option", "1"]);
    expect(argv.answer("CHG-0003", "Q-1", "好")).toEqual(["answer", "Q-1", "--change", "CHG-0003", "--text", "好"]);
    expect(argv.answer(null, "SIG-0002", "好")).toEqual(["answer", "SIG-0002", "--text", "好"]);
    expect(argv.crResolve("CHG-0002", "CR-001", true, "x")).toEqual(["cr", "resolve", "CR-001", "--change", "CHG-0002", "--accept", "--reason", "x"]);
    expect(argv.crResolve("CHG-0002", "CR-001", false, "x")[5]).toBe("--reject");
    expect(argv.regress("CHG-0003", "design", "x")).toEqual(["regress", "--change", "CHG-0003", "--to", "design", "--reason", "x"]);
    for (const cmd of ["suspend", "resume", "cancel"] as const) expect(argv[cmd]("CHG-0006", "x")).toEqual([cmd, "--change", "CHG-0006", "--reason", "x"]);
  });
});

describe("确认框", () => {
  it("退回修改：理由必填，退回需求时不说“需求不受影响”", () => {
    const spec = dialogFor("reject", change("CHG-0002"))!;
    expect(spec.title).toBe("退回修改功能方案？");
    expect(spec.lines).toContain("只退回这一份方案，之前已批准的需求不受影响。");
    expect(dialogArgs(spec, change("CHG-0002"), "  ", null)).toBeNull();
    expect(dialogArgs(spec, change("CHG-0002"), " 写清楚 AC-1 ", null)).toEqual(["reject", "--change", "CHG-0002", "--reason", "写清楚 AC-1"]);
    expect(dialogFor("reject", change("CHG-0005"))!.lines).not.toContain("只退回这一份方案，之前已批准的需求不受影响。");
  });

  it("退回到哪个阶段：只列这条通道里现在之前的需求、功能方案、技术方案", () => {
    expect(regressTargets(change("CHG-0002"))).toEqual(["plan"]);
    expect(regressTargets({ ...change("CHG-0002"), stage: "develop" })).toEqual(["plan", "design", "architect"]);
    expect(regressTargets({ ...change("CHG-0002"), stage: "develop", lane_stages: ["plan", "architect", "develop", "deploy"] })).toEqual(["plan", "architect"]);
    expect(regressTargets(change("CHG-0005"))).toEqual([]);
    const spec = dialogFor("regress", { ...change("CHG-0002"), stage: "develop" })!;
    expect(spec.choices?.map((c) => c.label)).toEqual(["需求", "功能方案", "技术方案"]);
    expect(dialogArgs(spec, change("CHG-0002"), "x", null)).toBeNull();
    expect(dialogArgs(spec, change("CHG-0002"), "x", "design")).toEqual(["regress", "--change", "CHG-0002", "--to", "design", "--reason", "x"]);
  });

  it("恢复、同意修改请求可以不写，带上固定的说明", () => {
    const resume = dialogFor("resume", change("CHG-0006"))!;
    expect(resume.title).toBe("恢复这个需求？");
    expect(dialogArgs(resume, change("CHG-0006"), "", null)).toEqual(["resume", "--change", "CHG-0006", "--reason", RESUME_REASON]);
    const accept = dialogFor("cr-accept", change("CHG-0002"), { crTarget: "spec" })!;
    expect(accept.lines[0]).toMatch(/^这个需求退回功能方案阶段/);
    expect(dialogArgs(accept, change("CHG-0002"), "", null, { cr: "CR-001" })).toEqual(["cr", "resolve", "CR-001", "--change", "CHG-0002", "--accept", "--reason", CR_ACCEPT_REASON]);
    expect(dialogArgs(accept, change("CHG-0002"), "", null, { cr: null })).toBeNull();
    const reject = dialogFor("cr-reject", change("CHG-0002"))!;
    expect(dialogArgs(reject, change("CHG-0002"), "", null, { cr: "CR-001" })).toBeNull();
  });

  it("暂缓、废弃要写理由；废弃是危险操作", () => {
    expect(dialogFor("suspend", change("CHG-0004"))!.field?.required).toBe(true);
    const cancel = dialogFor("cancel", change("CHG-0004"))!;
    expect([cancel.title, cancel.confirm, cancel.danger]).toEqual(["废弃这个需求？", "废弃", true]);
    expect(dialogArgs(cancel, change("CHG-0004"), "不做了", null)).toEqual(["cancel", "--change", "CHG-0004", "--reason", "不做了"]);
  });

  it("直接运行的按钮没有确认框", () => {
    expect(dialogFor("approve", change("CHG-0002"))).toBeNull();
    expect(dialogFor("answer", change("CHG-0003"))).toBeNull();
    expect(NEEDS_PLAN_CHANGE).toBe("这需要改方案");
  });
});

describe("做完之后", () => {
  const out = (o: Partial<ActOutcome>): ActOutcome => ({ exit_code: 0, ok: true, unpushed: false, output: {}, stderr: "", ...o });

  it("批准：直接批准、先签名等重新审查、自动检查没通过", () => {
    expect(resultView(argv.approve("CHG-0002"), out({ output: { stage: "architect", notes: ["进入 architect 阶段"] } })).text).toBe("已批准，进入技术方案");
    expect(resultView(argv.approve("CHG-0002"), out({ output: { rereview: { state: "waiting" }, notes: ["x"] } }))).toMatchObject({ tone: "ok", lines: [] });
    const refused = resultView(argv.approve("CHG-0002"), out({ exit_code: 1, ok: false, output: { passed: false, checks: [{ id: "D2", title: "验收标准", status: "fail", messages: ["缺预期结果"] }, { id: "D1", title: "x", status: "pass", messages: [] }] } }));
    expect(refused).toEqual({ tone: "warn", text: "没有批准：自动检查有 1 项没通过", lines: ["D2 验收标准：缺预期结果"] });
  });

  it("回答待定问题、裁决修改请求、没推上去", () => {
    expect(resultView(argv.resolveOption("CHG-0002", "spec.md:1", 1), out({ output: { answer: "截断", left: ["spec.md:2"] } })).text).toBe("已回答“截断”。还有 1 个问题没回答");
    expect(resultView(argv.resolveOption("CHG-0002", "spec.md:1", 1), out({ output: { answer: "截断", left: [] } })).text).toBe("已回答“截断”。问题都答完了");
    const cr = resultView(argv.crResolve("CHG-0002", "CR-001", true, "x"), out({ output: { notes: ["作废 T-02"] } }));
    expect(cr).toEqual({ tone: "ok", text: "已同意修改请求", lines: ["作废 T-02"] });
    const late = resultView(argv.cancel("CHG-0004", "x"), out({ exit_code: 4, unpushed: true, stderr: "连不上远端" }));
    expect(late.tone).toBe("warn");
    expect(late.lines[0]).toMatch(/还没推到远端.*连不上远端/);
  });
});
