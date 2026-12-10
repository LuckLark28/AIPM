import { describe, expect, it } from "vitest";
import blockedJson from "../mock/fixtures/connect-onboard-blocked.json";
import configJson from "../mock/fixtures/connect-config-get.json";
import doneJson from "../mock/fixtures/connect-onboard-done.json";
import queuedJson from "../mock/fixtures/connect-onboard-queued.json";
import runningJson from "../mock/fixtures/connect-onboard-running.json";
import type { ConfigGet, ConnectStop, Dispatcher, OnboardShow, ScheduleStatus } from "../engine/types";
import { askMutation, lastRun, onboardArgv, onboardNotice, stepText, type OnboardInput } from "./onboard";

const [queued, running, done, blocked] = [queuedJson, runningJson, doneJson, blockedJson] as unknown as OnboardShow[];
const none: OnboardShow = { ...queued, state: "none", needed: false, step: null, updated_at: null, notes: [] };
const after = (seconds: number) => new Date(Date.parse(queued.updated_at!) + seconds * 1000).toISOString();
const task = (over: Partial<ScheduleStatus> = {}) =>
  ({ state: "installed", active: true, text: "装着", label: "l", plist_path: "/p", log_path: "/logs/x.log", interval_secs: 60, job_state: null, last_exit: null, note: null, ...over }) as ScheduleStatus;
const never: Dispatcher = { running: false, current: null, last: null };
const ran = (at: string, ok = true): Dispatcher => ({ ...never, last: { started_at: at, ended_at: at, ok, error: ok ? null : "坏了", consecutive_failures: ok ? 0 : 4 } });
const stop = (at: ConnectStop["at"], problem = "原因"): ConnectStop => ({ at, problem, use_instead: null });
const notice = (over: Partial<OnboardInput>) => onboardNotice({ show: none, stop: null, busy: false, task: task(), dispatcher: never, now: after(10), seen: null, ...over });
const ids = (n: ReturnType<typeof notice>) => n!.buttons.map((b) => b.id);

describe("项目初始化的提示条", () => {
  it("参数和命令层的白名单一致", () => {
    expect([onboardArgv.show(), onboardArgv.start(), onboardArgv.again()]).toEqual([["onboard", "show"], ["onboard", "start"], ["onboard", "start", "--again"]]);
  });

  it("以前配好的项目、还没读到：不显示", () => {
    expect(notice({})).toBeNull();
    expect(notice({ show: null })).toBeNull();
  });

  it("进行中：现在这一步，可以先新建需求", () => {
    expect(notice({ show: running, dispatcher: { ...never, running: true } })).toMatchObject({ tone: "info", title: "项目正在初始化", lines: ["AI 正在了解项目。", expect.stringContaining("新建需求")], coversDispatcher: false });
    expect(stepText({ ...running, step: "isolation" })).toBe("正在检查隔离");
    expect(stepText({ ...running, step: "verify", attempt: 2 })).toBe("正在试运行测试指令（第 2 次）");
  });

  it("排着队：一分钟之内开始；刚装好时不说引擎的“还没有调度过”，也不另报调度器没在运行", () => {
    const n = notice({ show: queued })!;
    expect([n.tone, n.coversDispatcher]).toEqual(["info", true]);
    expect(n.lines.join()).not.toContain("还没有调度过");
    const waits = { ...queued, notes: ["在等别的会话做完"] };
    expect(notice({ show: waits, dispatcher: ran(after(5)) })!.lines).toContain("在等别的会话做完");
  });

  it("排着队但没有在跑：不会一直说正在初始化", () => {
    const failed = notice({ show: queued, stop: stop("schedule", "装不了：5: Input/output error") })!;
    expect([failed.tone, ids(failed), failed.lines[0], failed.coversDispatcher]).toEqual(["danger", ["resume", "settings"], "装不了：5: Input/output error", true]);
    const gone = notice({ show: queued, task: task({ state: "not_installed", active: false, text: "还没装" }) })!;
    expect([gone.tone, ids(gone)]).toEqual(["danger", ["settings"]]);
    const stuck = notice({ show: queued, now: after(200), task: task({ last_exit: "78", note: "项目在“文稿”里" }) })!;
    expect(stuck.title).toContain("没有跑起来");
    expect(stuck.lines.join()).toMatch(/78.*文稿.*\/logs\/x\.log/);
    const other = task({ state: "unsupported", active: false, text: "这个系统上要自己配 cron" });
    expect(notice({ show: queued, task: other, stop: stop("schedule", other.text) })!.lines[0]).toContain("cron");
    expect(notice({ show: queued, task: other, now: after(200) })!.lines[0]).toContain("cron");
    // 自己配了 cron，调度在跑：照常等
    expect(notice({ show: queued, task: other, stop: stop("schedule"), dispatcher: ran(after(195)), now: after(200) })!.tone).toBe("info");
    // 每次调度都出错：调度器那一条横幅照样显示
    expect(notice({ show: queued, dispatcher: ran(after(5), false) })!.coversDispatcher).toBe(false);
  });

  it("没做成：原因折叠，重试、去设置", () => {
    const n = notice({ show: blocked })!;
    expect([n.tone, ids(n)]).toEqual(["danger", ["start", "settings"]]);
    expect(n.lines[0]).toMatch(/^试了 3 次都没有通过。最后一次：测试指令 在主干 .*没有通过，退出码 4/);
    expect(n.more).toContain("unrecognized arguments");
  });

  it("做完了：只说项目是什么、测试指令能不能用、要人处理的事，别的折叠；关掉之后不再出现，重新做一次又有", () => {
    const n = notice({ show: done })!;
    expect([n.tone, n.title, ids(n)]).toEqual(["ok", "项目初始化好了", ["close"]]);
    expect(n.lines).toEqual([done.summary, "测试指令试过了，能用。"]);
    for (const part of [done.commands["commands.test_report"]!.value, "测试目录：tests/**", ...done.notes]) expect(n.more).toContain(part);
    const mine = { value: "make test", by: "human" as const, verified: false, detail: "没有试运行" };
    const unverified = notice({ show: { ...done, commands: { "commands.test": mine, "commands.test_report": mine } } })!;
    expect(unverified.lines).toEqual([done.summary, "测试指令还没有验证：没有试运行"]);
    expect(unverified.more).toContain("测试指令（你填的）：make test");
    const todo = notice({ show: { ...done, commands: { "commands.test": mine }, todo: ["commands.test 没有通过：没有试运行"] } })!;
    expect([todo.tone, todo.title, todo.lines]).toEqual(["warn", "项目初始化好了，还有 1 件事要你处理", [done.summary, "要你处理：测试指令 没有通过：没有试运行"]]);
    expect(notice({ show: done, seen: done.finished_at })).toBeNull();
    expect(notice({ show: { ...done, finished_at: after(9999) }, seen: done.finished_at })).not.toBeNull();
  });

  it("还没开始：找不到 Claude、没有令牌、哪一步没做成，各有下一步", () => {
    expect(ids(notice({ stop: stop("claude") }))).toEqual(["settings", "resume"]);
    expect(ids(notice({ stop: stop("token") }))).toEqual(["token"]);
    expect(notice({ stop: stop("config", "第一行\n第二行") })).toMatchObject({ lines: ["第一行"], more: "第一行\n第二行", buttons: [{ id: "resume" }, { id: "settings" }] });
    expect(notice({ stop: stop("claude"), busy: true })).toMatchObject({ title: "正在准备项目……", buttons: [] });
  });

  it("界面上不出现配置名（折叠起来的原始输出不管）", () => {
    const all = [...["claude", "token", "schedule"].map((at) => notice({ stop: stop(at as ConnectStop["at"]) })), ...[queued, running, done, blocked].map((show) => notice({ show }))];
    expect(JSON.stringify(all.map((n) => [n!.title, n!.lines, n!.buttons]))).not.toMatch(/onboard|isolation|agents\.|commands\./);
  });
});

describe("初始化之后要人决定的、设置里的", () => {
  it("变异检查：做完了、没有命令、没决定过才问；以后再说就不问", () => {
    const cfg = configJson as unknown as ConfigGet;
    expect(askMutation(done, cfg, false)).toBe(true);
    expect([askMutation(done, cfg, true), askMutation(running, cfg, false), askMutation(none, cfg, false), askMutation(done, null, false)]).toEqual([false, false, false, false]);
    const off = { ...cfg, items: { ...cfg.items, "test_evidence.mutation": { ...cfg.items["test_evidence.mutation"]!, value: "off" } } } as ConfigGet;
    expect(askMutation(done, off, false)).toBe(false);
  });

  it("最近一次的状态", () => {
    expect([none, queued, running, done, blocked].map((s) => lastRun(s).tone)).toEqual(["muted", "muted", "muted", "ok", "danger"]);
  });
});
