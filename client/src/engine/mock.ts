// 浏览器预览用的假引擎。数据都是真实引擎在示例项目上的输出（client/scripts/make_fixtures.py 生成），不手写。
// 写命令在浏览器预览里一律不执行，也不假装成功：抛出“浏览器预览里不能执行”，界面照常显示这条错误。
// 例外是批准前的自动检查（check）和隔离自检（doctor isolation）：返回存下的那一次结果（只看不改的检查，不是业务上的写）。
// 接入项目用另一个示例目录 /demo/new-project（MOCK_CONNECT），数据是在一个临时的新仓库里照工作台的写法走一遍接入存下的。
// 定时任务和签名密钥要碰本机，浏览器预览里一律是模拟的状态、不能操作。
// 讨论：回放示例项目上存下的一次讨论（make_fixtures.py 用假 agent 跑的，discuss-<对象>.json），开头写明是模拟的；文档不会变。
import { CONNECT_PICK_TITLE, EngineFailure, type EngineApi, type RecentProject } from "./api";
import type { ActOutcome, ClaudeInfo, DiscussEvent, DiscussLine, DiscussMessage, InitCheck, SchedulePlan, ScheduleStatus, StatusAll } from "./types";

const fixtures = import.meta.glob("../mock/fixtures/*.json", { eager: true, import: "default" }) as Record<string, unknown>;

function fixture<T>(name: string): T | undefined {
  return fixtures[`../mock/fixtures/${name}`] as T | undefined;
}

export const MOCK_PROJECT = "/demo/textkit";
export const MOCK_CONNECT = "/demo/new-project";

const recent: RecentProject[] = [{ path: MOCK_PROJECT, name: "textkit", opened_at: 0 }];

function refuse(message: string): never {
  throw new EngineFailure({ kind: "not_allowed", message, exit_code: null, stderr: "" });
}

/** 和命令层的白名单对应的几条只读命令。 */
export function mockRun(args: string[], project: string = MOCK_PROJECT): unknown {
  const [cmd, a1, a2] = args;
  const only = (...words: string[]) => args.length === words.length && words.every((w, i) => args[i] === w);
  if (project === MOCK_CONNECT) {
    if (only("init", "--check")) return fixture("connect-init-check.json");
    if (only("config", "get")) return fixture("connect-config-get.json");
    if (only("doctor", "signing")) return fixture("connect-doctor-signing.json");
    return refuse(`mock 模式里接入项目的示例只有接入用到的命令：aipm ${args.join(" ")}`);
  }
  if (only("init", "--check")) {
    // 示例项目已经接入：照新仓库那份的样子，改成“已接入”
    const c = fixture<InitCheck>("connect-init-check.json");
    return c && { ...c, root: MOCK_PROJECT, initialized: true, creates: [], notes: [], base_branch: "main" };
  }
  if (only("config", "get")) return fixture("config-get.json");
  if (only("doctor", "signing")) return fixture("doctor-signing.json");
  if (cmd === "inbox" && args.length === 1) return fixture("inbox.json");
  if (cmd === "draft" && a1 === "list" && args.length === 2) return fixture("draft-list.json");
  if (cmd === "status" && a1 === "--all" && args.length === 2) return fixture("status-all.json");
  if (cmd === "draft" && a1 === "show" && args.length === 3) {
    const d = fixture(`draft-show-${a2}.json`);
    if (d) return d;
    throw new EngineFailure({ kind: "exit", message: "aipm 退出码 2", exit_code: 2, stderr: `错误：草稿 ${a2} 不存在。` });
  }
  if (cmd === "draft" && a1 === "check" && (args.length === 3 || (args.length === 5 && args[3] === "--lane"))) {
    const d = fixture(`draft-check-${a2}${args[4] ? `-${args[4]}` : ""}.json`);
    if (d) return d;
    return refuse(`mock 模式没有这次核对的样例：aipm ${args.join(" ")}`);
  }
  if (cmd === "status" && a1 === "--change" && args.length === 3) {
    const all = fixture<StatusAll>("status-all.json");
    return { changes: (all?.changes ?? []).filter((c) => c.change_id === a2) };
  }
  if (cmd === "candidate" && a1 === "show" && args.length === 3) {
    const c = fixture(`candidate-show-${a2}.json`);
    if (c) return c;
    throw new EngineFailure({ kind: "exit", message: "aipm 退出码 2", exit_code: 2, stderr: `错误：候选 ${a2} 不存在。` });
  }
  if (cmd === "deploy" && a1 === "show" && a2 === "--change" && args.length === 4) {
    const s = fixture(`deploy-show-${args[3]}.json`);
    if (s) return s;
    return refuse(`mock 模式没有 ${args[3]} 的发布审核单`);
  }
  if (cmd === "open-question" && a1 === "list" && (args[2] === "--change" || args[2] === "--candidate") && args.length === 4) {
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

/** 写命令：只有自动检查、隔离自检有存下的结果，别的都拒绝。 */
export function mockAct(args: string[]): ActOutcome {
  if (args[0] === "check" && args[1] === "--change" && args.length === 3) {
    const out = fixture<Record<string, unknown>>(`check-${args[2]}.json`);
    if (out) return { exit_code: out.passed ? 0 : 1, ok: !!out.passed, unpushed: false, output: out, stderr: "" };
  }
  if (args[0] === "doctor" && args[1] === "isolation" && args.length === 2) {
    const out = fixture<Record<string, unknown>>("connect-doctor-isolation.json");
    if (out) return { exit_code: out.ok ? 0 : 1, ok: !!out.ok, unpushed: false, output: out, stderr: "" };
  }
  throw new EngineFailure({
    kind: "mock",
    message: `${MOCK_WRITE}：aipm ${args.join(" ")}。在桌面应用里打开真实项目才能做。`,
    exit_code: null,
    stderr: "",
  });
}

const SIMULATED = "浏览器预览里是模拟的状态";

function mockFailure(what: string): never {
  throw new EngineFailure({ kind: "mock", message: `${MOCK_WRITE}：${what}。在桌面应用里才能做。`, exit_code: null, stderr: "" });
}

/** 模拟的定时任务（照 schedule.rs 生成的样子写，标明是模拟的）。 */
export function mockSchedulePlan(project: string): SchedulePlan {
  const name = project.split("/").pop() ?? "project";
  const label = `dev.aipm.workbench.dispatch.${name}-0000abcd`;
  const shim = "~/Library/Application Support/AIPM Workbench/bin/aipm";
  const args = [shim, "dispatch"];
  return {
    label,
    project,
    plist_path: `~/Library/LaunchAgents/${label}.plist`,
    log_path: `~/Library/Logs/AIPM/${label}.log`,
    program_arguments: args,
    env: [["PYTHONPATH", "/demo/aipm/src"]],
    interval_secs: 60,
    command_text: `cd '${project}' && '${shim}' dispatch`,
    note: null,
    plist: `<!-- ${SIMULATED}：桌面应用里这里是真正要写进 ~/Library/LaunchAgents 的文件 -->\n<key>Label</key> <string>${label}</string>\n<key>ProgramArguments</key> ${args.join(" ")}\n<key>WorkingDirectory</key> ${project}\n<key>StartInterval</key> 60`,
    shim_path: shim,
    shim: `#!/bin/sh\n# ${SIMULATED}\nPYTHONPATH='/demo/aipm/src' exec 'python3' '-m' 'aipm' "$@"\n`,
  };
}

export function mockScheduleStatus(project: string): ScheduleStatus {
  const p = mockSchedulePlan(project);
  return {
    state: "not_installed",
    active: false,
    text: `还没装（${SIMULATED}）`,
    label: p.label,
    plist_path: p.plist_path,
    log_path: p.log_path,
    interval_secs: 60,
    job_state: null,
    last_exit: null,
  };
}

const MOCK_PROJECTS = [MOCK_PROJECT, MOCK_CONNECT];

/** 浏览器预览里讨论的说明（第一行显示）。 */
export const MOCK_DISCUSS_NOTE = "浏览器预览（mock 模式）：回放示例项目上存下的一次讨论，回答来自假 agent，不是真的 AI；文档不会改";

/** 存下的一次讨论：opened 一行，加上第一轮从 accepted 到 turn_done 的各行。 */
interface DiscussFixture {
  opened: DiscussLine;
  turn: DiscussLine[];
}

type Listener = (m: DiscussMessage) => void;
const listeners = new Set<Listener>();
const live = new Map<string, { project: string; target: string; timers: number[]; turn: number; closed: boolean; cost: number }>();
let pace = 350;

/** 测试里把回放的间隔改短。 */
export function setMockDiscussPace(ms: number) {
  pace = ms;
}

function emit(token: string, event: DiscussEvent) {
  const l = live.get(token);
  if (!l) return;
  const m: DiscussMessage = { ...event, token, project: l.project, target: l.target };
  listeners.forEach((f) => f(m));
}

function later(token: string, ms: number, f: () => void) {
  const l = live.get(token);
  if (!l) return;
  l.timers.push(setTimeout(f, ms) as unknown as number);
}

function closeMock(token: string, reason: string) {
  const l = live.get(token);
  if (!l || l.closed) return;
  l.closed = true;
  l.timers.forEach((t) => clearTimeout(t));
  emit(token, { kind: "line", line: { type: "closed", reason, turns: l.turn, cost_usd: l.cost } });
  emit(token, { kind: "exit", exit_code: 0, stderr: "", reason: "stopped" });
  live.delete(token);
}

/** 模拟的 claude 的位置（照 claude.rs 在一台装了 Claude 桌面应用的机器上给出的样子写，标明是模拟的）。 */
export function mockClaudeInfo(): ClaudeInfo {
  const launcher = "~/Library/Application Support/AIPM Workbench/bin/aipm-claude";
  return {
    found: "bundled",
    executable: "~/Library/Application Support/Claude/claude-code/2.1.337/56ff900bf913/claude.app/Contents/MacOS/claude",
    version: "2.1.337",
    program: launcher,
    launcher_path: launcher,
    launcher: `#!/bin/sh\n# ${SIMULATED}\n`,
    launcher_ready: false,
    command: `CLAUDE_CODE_PROMPT_CACHE_TTL=5m '${launcher}' -p "$(cat "$AIPM_PROMPT_FILE")" --model "$AIPM_MODEL" --effort "$AIPM_EFFORT" --settings "$AIPM_CLAUDE_SETTINGS" --setting-sources user --tools Bash,Read,Edit,Write,Glob,Grep --permission-mode acceptEdits --allowedTools Bash Read Edit Write Glob Grep --output-format stream-json --verbose --exclude-dynamic-system-prompt-sections --disable-slash-commands --strict-mcp-config --max-budget-usd 2 $AIPM_SESSION_ARGS`,
    note: `${SIMULATED}：PATH 上没有 claude，用 Claude 桌面应用自带的（2.1.337），命令里写工作台的启动脚本，每次运行时现找版本号最大的那一份。`,
  };
}

export const mockEngine: EngineApi = {
  mode: "mock",
  async run<T>(project: string, args: string[]) {
    if (!MOCK_PROJECTS.includes(project)) refuse("mock 模式只有示例项目");
    return mockRun(args, project) as T;
  },
  async act(project: string, args: string[]) {
    if (!MOCK_PROJECTS.includes(project)) refuse("mock 模式只有示例项目");
    await new Promise((r) => setTimeout(r, 300)); // 像真的命令一样要等一会儿，界面上的“正在……”看得见
    return mockAct(args);
  },
  async readFile(project, rel) {
    if (project !== MOCK_PROJECT) return null;
    const files = fixture<Record<string, string>>("files.json") ?? {};
    return files[rel] ?? null;
  },
  async openProject(path) {
    if (path === MOCK_CONNECT) mockFailure("接入之后打开 /demo/new-project（它没有真的接入）");
    if (path !== MOCK_PROJECT) refuse("mock 模式只有示例项目 /demo/textkit");
    return path;
  },
  async recentProjects() {
    return recent;
  },
  async forgetProject() {
    return recent;
  },
  async pickFolder(title) {
    return title === CONNECT_PICK_TITLE ? MOCK_CONNECT : MOCK_PROJECT;
  },
  async canonicalPath(path) {
    return path;
  },
  async signingKey() {
    return { path: null, source: "none", stored: null };
  },
  async inspectKey() {
    return mockFailure("读本机的密钥文件");
  },
  async setSigningKey() {
    return mockFailure("存签名密钥的路径");
  },
  async pickKeyFile() {
    return "~/.ssh/id_ed25519";
  },
  async prepareSigning() {
    return mockFailure("生成签名密钥、登记审批人");
  },
  async schedulePlan(project) {
    return mockSchedulePlan(project);
  },
  async scheduleStatus(project) {
    return mockScheduleStatus(project);
  },
  async scheduleInstall() {
    return mockFailure("安装定时任务");
  },
  async scheduleRemove() {
    return mockFailure("移除定时任务");
  },
  async watch() {
    return () => undefined;
  },
  async engineCommand() {
    return "mock（浏览器预览，数据来自 src/mock/fixtures）";
  },
  async onDiscussEvent(cb) {
    listeners.add(cb);
    return () => listeners.delete(cb);
  },
  async discussStart(project, target, _fresh, token) {
    if (project !== MOCK_PROJECT) refuse("mock 模式只有示例项目");
    const existing = [...live.entries()].find(([, l]) => l.project === project && l.target === target);
    if (existing) return { token: existing[0], reused: true };
    live.set(token, { project, target, timers: [], turn: 0, closed: false, cost: 0 });
    const f = fixture<DiscussFixture>(`discuss-${target}.json`);
    later(token, pace, () => {
      if (!f) {
        emit(token, { kind: "line", line: { type: "refused", target, reason: `浏览器预览里只有存下了样例的讨论（${SAMPLES.join("、")}），没有 ${target} 的` } });
        emit(token, { kind: "exit", exit_code: 2, stderr: "", reason: "exited" });
        live.delete(token);
        return;
      }
      emit(token, { kind: "line", line: { ...f.opened, target, at: new Date().toISOString() } });
      emit(token, { kind: "raw", text: MOCK_DISCUSS_NOTE });
    });
    return { token, reused: false };
  },
  async discussSend(token, _text, id) {
    const l = live.get(token);
    if (!l) return mockFailure("讨论已经结束了");
    const f = fixture<DiscussFixture>(`discuss-${l.target}.json`);
    if (!f) return;
    l.turn += 1;
    f.turn.forEach((line, i) => {
      later(token, pace * (i + 1), () => {
        const now = new Date().toISOString();
        const out: DiscussLine = { ...line, message_id: id, at: now };
        if (line.type === "turn_done") {
          l.cost += Number(line.cost_usd ?? 0);
        }
        emit(token, { kind: "line", line: out });
      });
    });
  },
  async discussInterrupt(token) {
    const l = live.get(token);
    if (!l) return mockFailure("讨论已经结束了");
    l.timers.forEach((t) => clearTimeout(t));
    l.timers = [];
    emit(token, { kind: "line", line: { type: "turn_done", ok: false, interrupted: true, seconds: 1, cost_usd: 0 } });
  },
  async discussEnd(token) {
    closeMock(token, "end");
  },
  async discussList() {
    return [...live.entries()].map(([token, l]) => ({ token, project: l.project, target: l.target }));
  },
  async discussHistory() {
    return [];
  },
  async claudeInfo() {
    return mockClaudeInfo();
  },
  async claudePrepare() {
    return mockFailure("写 claude 的启动脚本");
  },
  async claudeTokenStatus() {
    return { supported: true, stored: false, in_env: false, problem: SIMULATED };
  },
  async claudeTokenSave() {
    return mockFailure("把令牌存进钥匙串");
  },
  async claudeTokenDelete() {
    return mockFailure("从钥匙串删掉令牌");
  },
  async pickRequirementFile() {
    return {
      name: "示例需求.md（浏览器预览的样例）",
      text: "# 词频导出\n\n运营同事想把词频统计的结果放进表格里做图，现在只能在终端里看、手工抄。希望能导出成 CSV。\n",
    };
  },
};

/** 存下了样例的讨论（make_fixtures.py 生成的 discuss-<对象>.json）。 */
const SAMPLES = Object.keys(fixtures)
  .map((k) => /discuss-(.+)\.json$/.exec(k)?.[1])
  .filter((x): x is string => !!x);
