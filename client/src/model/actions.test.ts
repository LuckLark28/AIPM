import { describe, expect, it } from "vitest";
import type { ActOutcome } from "../engine/types";
import { argv, candidateArgv, CR_ACCEPT_REASON, dialogArgs, dialogFor, draftArgv, isRelease, NEEDS_PLAN_CHANGE, regressTargets, RESUME_REASON, resultView } from "./actions";
import { change, liveSheet } from "./fixtures";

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

describe("新建需求、草稿、交给引擎（第四批）", () => {
  it("参数和命令层的白名单一致", () => {
    expect(draftArgv.create("  导出 CSV ", "feature")).toEqual(["draft", "new", "--title", "导出 CSV", "--lane", "feature"]);
    expect(draftArgv.create(" ", "feature")).toBeNull();
    expect(draftArgv.create("a\nb", "minor")).toBeNull();
    expect(draftArgv.create("字".repeat(201), "minor")).toBeNull();
    expect(draftArgv.discard("D-0001")).toEqual(["draft", "discard", "D-0001"]);
    expect(draftArgv.check("D-0001", "critical")).toEqual(["draft", "check", "D-0001", "--lane", "critical"]);
    expect(draftArgv.handIn("D-0001")).toEqual(["new", "--draft", "D-0001"]);
    expect(draftArgv.handIn("D-0001", { lane: "critical", reason: " 涉及支付 " })).toEqual(["new", "--draft", "D-0001", "--lane", "critical", "--reason", "涉及支付"]);
    expect(draftArgv.handIn("D-0001", { lane: "critical", reason: "" })).toBeNull();
  });

  it("草稿的待定问题：都按 AI 的建议，跳过已回答的、没有建议的", () => {
    const q = { doc: "intent.md", answered: false, answer: null, in_section: true, resolvable: true, why_not: null };
    const opts = [{ text: "是", suggested: false }, { text: "否", suggested: true }];
    expect(
      draftArgv.resolveSuggested("D-0001", [
        { ...q, id: "intent.md:00000001", text: "a", options: opts, suggestion: "否" },
        { ...q, id: "intent.md:00000002", text: "b", options: [], suggestion: "截断" },
        { ...q, id: "intent.md:00000003", text: "c", options: [], suggestion: null },
        { ...q, id: "intent.md:00000004", text: "d", options: opts, suggestion: "否", answered: true },
      ]),
    ).toEqual([
      ["open-question", "resolve", "intent.md:00000001", "--draft", "D-0001", "--option", "2"],
      ["open-question", "resolve", "intent.md:00000002", "--draft", "D-0001", "--text", "截断"],
    ]);
  });

  it("交给引擎的结果：做完、做了一半", () => {
    const ok = resultView(["new", "--draft", "D-0001"], { exit_code: 0, ok: true, unpushed: false, output: { change_id: "CHG-0009", stage: "design", notes: [] }, stderr: "" });
    expect(ok).toMatchObject({ tone: "ok", text: "已创建并批准 CHG-0009，进入功能方案" });
    const half = resultView(["new", "--draft", "D-0001"], {
      exit_code: 2,
      ok: false,
      unpushed: false,
      output: { ok: false, partial: true, change_id: "CHG-0009", failed_step: "approve", reason: "签名失败", next: "aipm approve --change CHG-0009" },
      stderr: "",
    });
    expect(half.tone).toBe("danger");
    expect(half.text).toContain("CHG-0009 建了");
    expect(half.lines).toContain("接下来：aipm approve --change CHG-0009");
    expect(resultView(["draft", "new", "--title", "x", "--lane", "minor"], { exit_code: 0, ok: true, unpushed: false, output: { draft: { id: "D-0002" } }, stderr: "" }).text).toBe("已新建草稿 D-0002");
  });
});

describe("发布、回滚、裁决、忽略、新需求建议", () => {
  const c = change("CHG-0001");
  const out = (o: Partial<ActOutcome>): ActOutcome => ({ exit_code: 0, ok: true, unpushed: false, output: {}, stderr: "", ...o });

  it("执行发布：确认框写明提交、命令、失败会怎样、运行中关掉应用会怎样", () => {
    const spec = dialogFor("deploy", c, { sheet: liveSheet })!;
    expect(spec.danger).toBe(true);
    expect(spec.facts!.map((f) => f.text)).toEqual([liveSheet.commit, liveSheet.plan!.deploy!.command, liveSheet.plan!.verify!.command, liveSheet.plan!.rollback!.command]);
    expect(spec.lines.join("")).toContain("马上运行上面的回滚命令");
    expect(spec.lines.join("")).toContain("每一步最多 1 小时");
    expect(spec.lines.join("")).toContain("关掉这个应用不会打断它");
    expect(dialogArgs(spec, c, "", null)).toEqual(["deploy", "run", "--change", "CHG-0001"]);
  });

  it("没有审核单就没有发布、回滚、批准发布的确认框", () => {
    for (const a of ["deploy", "rollback", "approve-release"] as const) {
      expect(dialogFor(a, c)).toBeNull();
      expect(dialogFor(a, c, { sheet: null })).toBeNull();
    }
    expect(dialogFor("rollback", c, { sheet: { ...liveSheet, live: null } })).toBeNull();
  });

  it("手动回滚：理由必填", () => {
    const spec = dialogFor("rollback", c, { sheet: liveSheet })!;
    expect(spec.facts!.map((f) => f.text)).toContain(liveSheet.plan!.rollback!.command);
    expect(dialogArgs(spec, c, " ", null)).toBeNull();
    expect(dialogArgs(spec, c, "首页打不开", null)).toEqual(["rollback", "run", "--change", "CHG-0001", "--reason", "首页打不开"]);
  });

  it("再发布一次只是恢复，不发布", () => {
    const spec = dialogFor("retry-release", c)!;
    expect(dialogArgs(spec, c, "地址写错了", null)).toEqual(["resume", "--change", "CHG-0001", "--reason", "地址写错了"]);
    expect(isRelease(dialogArgs(spec, c, "地址写错了", null)!)).toBe(false);
  });

  it("测试争议：条款一行一条；方案没写清楚要选改哪一层", () => {
    const x = { cr: "CR-001", list: "spec.md#AC-1\n\n spec.md#AC-2 " };
    expect(dialogArgs(dialogFor("code-wrong", c)!, c, "断言对", null, x)).toEqual(["cr", "arbitrate", "CR-001", "--change", "CHG-0001", "--verdict", "code_wrong", "--cite", "spec.md#AC-1", "--cite", "spec.md#AC-2", "--reasoning", "断言对"]);
    const vague = dialogFor("spec-ambiguous", c)!;
    expect(dialogArgs(vague, c, "没写", null, x)).toBeNull();
    expect(dialogArgs(vague, c, "没写", "spec", { cr: "CR-001" })).toEqual(["cr", "arbitrate", "CR-001", "--change", "CHG-0001", "--verdict", "spec_ambiguous", "--retarget", "spec", "--reasoning", "没写"]);
    expect(resultView(["cr", "arbitrate", "CR-001", "--verdict", "spec_ambiguous"], out({})).text).toContain("接着等你决定");
  });

  it("忽略提醒、评估、新需求建议的参数", () => {
    expect(dialogArgs(dialogFor("dismiss", c)!, c, "看过了", null, { signal: "SIG-0002" })).toEqual(["signal", "dismiss", "SIG-0002", "--reason", "看过了"]);
    expect(argv.outcome("CHG-0001", "SC-1", false, "没人用")).toEqual(["outcome", "set", "SC-1", "not_met", "--change", "CHG-0001", "--note", "没人用"]);
    expect(candidateArgv.approve(["CAND-0001", "CAND-0002"])).toEqual(["candidate", "approve", "CAND-0001", "CAND-0002"]);
    expect(candidateArgv.reject("CAND-0001", " ")).toBeNull();
    expect(candidateArgv.merge("CAND-0001", "CAND-0002")).toEqual(["candidate", "merge", "CAND-0001", "CAND-0002"]);
  });

  it("发布的结果：成功、自动回滚了、回滚也失败", () => {
    const args = argv.deploy("CHG-0001");
    expect(resultView(args, out({ output: { deployed: true, notes: ["发布成功"] } }))).toMatchObject({ tone: "ok", lines: ["发布成功"] });
    expect(resultView(args, out({ ok: false, exit_code: 1, output: { deployed: false, notes: ["CHG-0001 已回滚"], urgent: null } }))).toMatchObject({ tone: "danger", text: "发布没有成功", lines: ["CHG-0001 已回滚"] });
    expect(resultView(args, out({ ok: false, exit_code: 1, output: { deployed: false, notes: [], urgent: { signal: "SIG-0003", hotfix: "CHG-0009" } } })).text).toContain("线上的状态不确定");
  });

  it("批量批准：部分做成时逐条说明", () => {
    const r = resultView(candidateArgv.approve(["CAND-0001", "CAND-0002"]), out({ ok: false, exit_code: 1, output: { approved: 1, failed: 1, results: [{ ok: true, candidate: "CAND-0001", change_id: "CHG-0008", stage: "design" }, { ok: false, candidate: "CAND-0002", error: "AI 正在起草需求文档" }] } }));
    expect(r).toMatchObject({ tone: "warn", text: "批准了 1 条，1 条没有批准" });
    expect(r.lines).toEqual(["CAND-0001 → CHG-0008，进入功能方案", "CAND-0002 没有批准：AI 正在起草需求文档"]);
  });
});
