// 项目初始化的提示条（docs/design/03-workbench.md 第 2 节、9.15）：自动接入停在哪里（命令层 core/src/connect.rs）、引擎的初始化做到哪一步
// （aipm onboard show）。一次只有一条；没有要说的（以前配好的项目、结果已经关掉）不显示。不会没有原因地一直“正在初始化”：
// 定时任务没在运行、等太久都换成原因和下一步。
import type { ConfigGet, ConnectStop, Dispatcher, OnboardShow, ScheduleStatus } from "../engine/types";
import { dispatcherView, RECENT_SECONDS } from "./dispatcher";
import { mutationView } from "./setup";
import { parseTime } from "./time";

export const onboardArgv = {
  show: () => ["onboard", "show"],
  start: () => ["onboard", "start"],
  again: () => ["onboard", "start", "--again"],
};

export interface OnboardInput {
  show: OnboardShow | null;
  stop: ConnectStop | null;
  /** 正在自动准备 */
  busy: boolean;
  task: ScheduleStatus | null;
  dispatcher: Dispatcher | null;
  now: string;
  /** 已经关掉的那次结果（它的 finished_at） */
  seen: string | null;
}

/** resume：接着自动准备；start：重新开始初始化；token：去令牌页；close：关掉结果 */
export type OnboardButton = "resume" | "start" | "settings" | "token" | "close";

export interface OnboardNotice {
  tone: "info" | "ok" | "warn" | "danger";
  title: string;
  lines: string[];
  /** 太长的原话，折叠起来 */
  more: string | null;
  buttons: { id: OnboardButton; label: string; primary?: boolean }[];
  /** 调度器没在运行这件事已经由这一条说明（或者就是它的结果），不另出横幅 */
  coversDispatcher: boolean;
}

const SETTINGS = { id: "settings", label: "去设置" } as const;
const RESUME = { id: "resume", label: "重试" } as const;
const BRIEF = 160;

const COMMANDS = [
  ["commands.test", "测试指令"],
  ["commands.test_report", "逐个用例的测试指令"],
] as const;

/** 几段引擎的原话：配置名换成人话，每段只留第一行（以冒号结尾的带上下一行）；有缩短的，more 是全文。 */
function brief(texts: string[]): { lines: string[]; more: string | null } {
  const plain = texts.map((t) => COMMANDS.reduceRight((s, [key, name]) => s.replaceAll(key, name), t).trim());
  const cut = (t: string) => {
    const [first, second] = t.split("\n");
    const line = first.endsWith("：") && second ? first + second : first;
    return line.length > BRIEF ? `${line.slice(0, BRIEF)}……` : line;
  };
  const long = plain.filter((t) => cut(t) !== t);
  return { lines: plain.map(cut), more: long.length ? long.join("\n\n") : null };
}

export function stepText(s: OnboardShow): string {
  if (s.step === "survey") return "AI 正在了解项目";
  if (s.step === "verify") return `正在试运行测试指令（第 ${Math.max(1, s.attempt)} 次）`;
  return "正在检查隔离";
}

const PATHS = [
  ["paths.src", "源码目录"],
  ["paths.unit_tests", "测试目录"],
  ["paths.e2e_tests", "端到端测试目录"],
] as const;

/** 做完的结果。平时只看三样：项目是什么、测试指令能不能用、要人处理的事；指令全文、目录、AI 记下的别的事折叠在 more 里。 */
export function resultText(s: OnboardShow): { lines: string[]; more: string | null } {
  const commands = COMMANDS.flatMap(([key, name]) => {
    const c = s.commands[key];
    return c?.value ? [{ ...c, name }] : []; // 空着的引擎在 todo 里说了
  });
  const unverified = commands.filter((c) => !c.verified && !s.todo.some((t) => t.includes(c.detail))).map((c) => `测试指令还没有验证：${c.detail}`);
  const works = commands.length > 0 && commands.every((c) => c.verified) ? ["测试指令试过了，能用。"] : [...new Set(unverified)];
  const short = brief([s.summary, ...works, ...s.todo.map((t) => `要你处理：${t}`)].filter(Boolean));
  const detail = [
    ...commands.map((c) => `${c.name}${c.by === "human" ? "（你填的）" : ""}：${c.value}`),
    ...PATHS.flatMap(([key, name]) => (s.paths[key]?.value.length ? [`${name}：${s.paths[key].value.join("、")}`] : [])),
    ...s.notes,
  ];
  return { lines: short.lines, more: [short.more, ...detail].filter(Boolean).join("\n\n") || null };
}

function stopNotice(stop: ConnectStop): Omit<OnboardNotice, "coversDispatcher"> {
  if (stop.at === "claude")
    return {
      tone: "warn",
      title: "没有找到 Claude，AI 还不能开始干活",
      lines: ["装好 Claude Code 或 Claude 桌面应用，再点“重新找”。装在别的位置的，去设置里填“启动 AI 的命令”，填好自动接着做。"],
      more: null,
      buttons: [{ ...SETTINGS, primary: true }, { id: "resume", label: "重新找" }],
    };
  if (stop.at === "token")
    return {
      tone: "warn",
      title: "还差 Claude 登录令牌",
      lines: ["AI 干活时用它登录。粘贴之后自动接着做。"],
      more: null,
      buttons: [{ id: "token", label: "去粘贴令牌", primary: true }],
    };
  if (stop.at === "schedule")
    return {
      tone: "danger",
      title: "初始化停着，定时任务没有在运行",
      ...brief([stop.problem, "AI 靠一个每分钟运行一次的定时任务干活，它运行起来就接着做。"]),
      buttons: [{ ...RESUME, primary: true }, SETTINGS],
    };
  return { tone: "danger", title: "项目还没有准备好", ...brief([stop.problem]), buttons: [{ ...RESUME, primary: true }, SETTINGS] };
}

function waiting(i: OnboardInput, s: OnboardShow): Omit<OnboardNotice, "coversDispatcher"> {
  const dispatching = dispatcherView(i.dispatcher, i.now).tone !== "off"; // 有一次在跑，或者几分钟之内跑过
  const gone = i.task && !i.task.active && i.task.state !== "unsupported" ? i.task : null;
  const stop = i.stop?.at === "schedule" ? i.stop : null;
  if (stop && (gone || !dispatching)) return stopNotice(stop);
  if (gone) return { ...stopNotice({ at: "schedule", problem: `定时任务：${gone.text}`, use_instead: null }), buttons: [{ ...SETTINGS, primary: true }] };
  const since = parseTime(s.updated_at);
  const now = parseTime(i.now);
  if (!dispatching && since != null && now != null && (now - since) / 1000 > RECENT_SECONDS)
    return {
      tone: "danger",
      title: "初始化停着，调度没有跑起来",
      ...brief(
        [
          i.task?.state === "unsupported" ? i.task.text : "定时任务装着，但好几分钟没有运行成功。",
          i.task?.last_exit ? `上次的退出码：${i.task.last_exit}` : "",
          i.task?.note ?? "",
          i.task?.log_path ? `原因看日志：${i.task.log_path}` : "",
        ].filter(Boolean),
      ),
      buttons: [{ ...SETTINGS, primary: true }],
    };
  // 一次都没调度过时，引擎的说明是“装上定时任务”，已经装好了，不用说
  const why = brief(i.dispatcher?.last || i.dispatcher?.running ? s.notes : []);
  return {
    tone: "info",
    title: "项目正在初始化",
    lines: [s.attempt > 0 ? "等下一次调度接着做，一般在一分钟之内。" : "排上队了，一般一分钟之内开始。", ...why.lines, MEANWHILE],
    more: why.more,
    buttons: [],
  };
}

const MEANWHILE = "不用等它，可以先新建需求。";

export function onboardNotice(i: OnboardInput): OnboardNotice | null {
  const s = i.show;
  // 只盖住“没有在运行”那一条；调度在跑但出错、可能卡住的照样显示
  const coversDispatcher = dispatcherView(i.dispatcher, i.now, i.task).tone === "off";
  if (i.busy) return { tone: "info", title: "正在准备项目……", lines: [], more: null, buttons: [], coversDispatcher };
  if (s?.state === "running") return { tone: "info", title: "项目正在初始化", lines: [`${stepText(s)}。`, MEANWHILE], more: null, buttons: [], coversDispatcher: false };
  if (s?.state === "blocked")
    return {
      tone: "danger",
      title: "初始化没有做成",
      ...brief([s.problem ?? "引擎没有写原因", "重试会从头再做一遍。也可以去设置里自己填好测试命令，再重试。"]),
      buttons: [{ id: "start", label: "重试", primary: true }, SETTINGS],
      coversDispatcher: false,
    };
  if (s?.state === "done")
    return i.seen === s.finished_at ? null : { tone: s.todo.length ? "warn" : "ok", title: s.todo.length ? `项目初始化好了，还有 ${s.todo.length} 件事要你处理` : "项目初始化好了", ...resultText(s), buttons: [{ id: "close", label: "知道了" }], coversDispatcher: false };
  if (s?.state === "queued") return { ...waiting(i, s), coversDispatcher };
  return i.stop ? { ...stopNotice(i.stop), coversDispatcher } : null;
}

/** 初始化做完、没有变异检查的命令、人还没决定过时问一次。它放宽的是质量检查，只由人决定。 */
export function askMutation(show: OnboardShow | null, cfg: ConfigGet | null, later: boolean): boolean {
  return show?.state === "done" && !later && !!cfg && !!mutationView(cfg)?.blocks;
}

export const MUTATION_ASK = {
  title: "要不要核对“测试真的管用”？",
  lines: [
    "AI 写完新代码和测试之后，引擎可以故意把代码改坏几处，看测试报不报错，防止测试怎么跑都通过。这要项目自己有一条做这件事的命令，现在没有。",
    "不做的话：写得太松的测试，引擎查不出来，靠审查的 AI 和你看。先不决定的话：加了新函数的需求会停在开发的检查那一步。",
  ],
};

/** 设置里的“项目初始化”：最近一次的状态。 */
export function lastRun(s: OnboardShow): { tone: "ok" | "warn" | "danger" | "muted"; text: string } {
  if (s.state === "done") return { tone: "ok", text: "初始化好了" };
  if (s.state === "blocked") return { tone: "danger", text: "没有做成" };
  if (s.state === "running") return { tone: "muted", text: stepText(s) };
  if (s.state === "queued") return { tone: "muted", text: "等着做" };
  return { tone: "muted", text: "还没有让 AI 了解过这个项目" };
}
