// 浏览器预览用的假引擎。数据都是真实引擎在示例项目上的输出（client/scripts/make_fixtures.py 生成），不手写。
// 写命令在浏览器预览里一律不执行，也不假装成功：抛出“浏览器预览里不能执行”，界面照常显示这条错误。
// 唯一的例外是批准前的自动检查（check）：返回示例项目上存下的那一次结果。
import { EngineFailure, type EngineApi, type RecentProject } from "./api";
import type { ActOutcome, StatusAll } from "./types";

const fixtures = import.meta.glob("../mock/fixtures/*.json", { eager: true, import: "default" }) as Record<string, unknown>;

function fixture<T>(name: string): T | undefined {
  return fixtures[`../mock/fixtures/${name}`] as T | undefined;
}

export const MOCK_PROJECT = "/demo/textkit";

const recent: RecentProject[] = [{ path: MOCK_PROJECT, name: "textkit", opened_at: 0 }];

function refuse(message: string): never {
  throw new EngineFailure({ kind: "not_allowed", message, exit_code: null, stderr: "" });
}

/** 和命令层的白名单对应的几条只读命令。 */
export function mockRun(args: string[]): unknown {
  const [cmd, a1, a2] = args;
  if (cmd === "inbox" && args.length === 1) return fixture("inbox.json");
  if (cmd === "draft" && a1 === "list" && args.length === 2) return fixture("draft-list.json");
  if (cmd === "status" && a1 === "--all" && args.length === 2) return fixture("status-all.json");
  if (cmd === "status" && a1 === "--change" && args.length === 3) {
    const all = fixture<StatusAll>("status-all.json");
    return { changes: (all?.changes ?? []).filter((c) => c.change_id === a2) };
  }
  if (cmd === "open-question" && a1 === "list" && args[2] === "--change" && args.length === 4) {
    const q = fixture(`open-questions-${args[3]}.json`);
    if (!q) throw new EngineFailure({ kind: "not_allowed", message: `mock 模式没有 ${args[3]} 的待定问题`, exit_code: null, stderr: "" });
    return q;
  }
  if (cmd === "history" && a1 === "--change" && args.length === 3) {
    const h = fixture(`history-${a2}.json`);
    if (!h) throw new EngineFailure({ kind: "exit", message: `aipm 退出码 2`, exit_code: 2, stderr: `错误：变更 ${a2} 不存在。` });
    return h;
  }
  return refuse(`mock 模式没有这条命令的样例数据：aipm ${args.join(" ")}`);
}

export const MOCK_WRITE = "浏览器预览（mock 模式）里不能执行写操作";

/** 写命令：只有自动检查有存下的结果，别的都拒绝。 */
export function mockAct(args: string[]): ActOutcome {
  if (args[0] === "check" && args[1] === "--change" && args.length === 3) {
    const out = fixture<Record<string, unknown>>(`check-${args[2]}.json`);
    if (out) return { exit_code: out.passed ? 0 : 1, ok: !!out.passed, unpushed: false, output: out, stderr: "" };
  }
  throw new EngineFailure({
    kind: "mock",
    message: `${MOCK_WRITE}：aipm ${args.join(" ")}。在桌面应用里打开真实项目才能做。`,
    exit_code: null,
    stderr: "",
  });
}

export const mockEngine: EngineApi = {
  mode: "mock",
  async run<T>(project: string, args: string[]) {
    if (project !== MOCK_PROJECT) refuse("mock 模式只有示例项目");
    return mockRun(args) as T;
  },
  async act(project: string, args: string[]) {
    if (project !== MOCK_PROJECT) refuse("mock 模式只有示例项目");
    await new Promise((r) => setTimeout(r, 300)); // 像真的命令一样要等一会儿，界面上的“正在……”看得见
    return mockAct(args);
  },
  async readFile(project, rel) {
    if (project !== MOCK_PROJECT) return null;
    const files = fixture<Record<string, string>>("files.json") ?? {};
    return files[rel] ?? null;
  },
  async openProject(path) {
    if (path !== MOCK_PROJECT) refuse("mock 模式只有示例项目 /demo/textkit");
    return path;
  },
  async recentProjects() {
    return recent;
  },
  async forgetProject() {
    return recent;
  },
  async pickFolder() {
    return MOCK_PROJECT;
  },
  async watch() {
    return () => undefined;
  },
  async engineCommand() {
    return "mock（浏览器预览，数据来自 src/mock/fixtures）";
  },
};
