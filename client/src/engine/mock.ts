// 浏览器预览用的假引擎。数据都是真实引擎在示例项目上的输出（client/scripts/make_fixtures.py 生成），不手写。
import { EngineFailure, type EngineApi, type RecentProject } from "./api";
import type { StatusAll } from "./types";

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
  if (cmd === "history" && a1 === "--change" && args.length === 3) {
    const h = fixture(`history-${a2}.json`);
    if (!h) throw new EngineFailure({ kind: "exit", message: `aipm 退出码 2`, exit_code: 2, stderr: `错误：变更 ${a2} 不存在。` });
    return h;
  }
  return refuse(`mock 模式没有这条命令的样例数据：aipm ${args.join(" ")}`);
}

export const mockEngine: EngineApi = {
  mode: "mock",
  async run<T>(project: string, args: string[]) {
    if (project !== MOCK_PROJECT) refuse("mock 模式只有示例项目");
    return mockRun(args) as T;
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
