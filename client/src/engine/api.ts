// 客户端读写引擎的唯一入口。桌面应用里走 Rust 命令层（src-tauri/src/lib.rs）；浏览器里直接打开（pnpm dev）时用 mock，
// 数据是从真实引擎的输出存下来的（src/mock/fixtures，生成方法见 client/README.md）。
import type {
  ActOutcome,
  ClaudeInfo,
  ClaudeTokenStatus,
  ConnectOutcome,
  DiscussLine,
  DiscussMessage,
  DiscussStarted,
  EngineError,
  KeyInfo,
  LiveDiscussion,
  RequirementFile,
  SchedulePlan,
  ScheduleStatus,
  SigningIdentity,
  SigningKeyInfo,
} from "./types";

export interface RecentProject {
  path: string;
  name: string;
  opened_at: number;
}

export class EngineFailure extends Error {
  readonly error: EngineError;
  constructor(error: EngineError) {
    super(error.message);
    this.error = error;
  }
}

export interface EngineApi {
  mode: "tauri" | "mock";
  /** 运行 aipm <args> --json（只读命令，命令层有白名单），返回解析好的 JSON。失败时抛 EngineFailure。 */
  run<T>(project: string, args: string[]): Promise<T>;
  /**
   * 运行一条写命令 aipm <args> --json（命令层有写命令的白名单，参数写法固定）。退出码 0、1、4、5 都返回结果（ok 区分做完和结果否定）；
   * 引擎出错（退出码 2，原话在 stderr）、不在白名单里、超时时抛 EngineFailure。浏览器预览（mock）里除了自动检查都不执行。
   */
  act(project: string, args: string[]): Promise<ActOutcome>;
  /** 读项目里的一个文件（相对路径）。不存在时返回 null。 */
  readFile(project: string, rel: string): Promise<string | null>;
  /** 打开一个项目：规范化路径，用只读命令核对它是 AIPM 项目，记进最近打开的项目。返回规范化之后的路径。 */
  openProject(path: string): Promise<string>;
  recentProjects(): Promise<RecentProject[]>;
  forgetProject(path: string): Promise<RecentProject[]>;
  pickFolder(): Promise<string | null>;
  /** 一个目录的规范路径（接入项目时用）。 */
  canonicalPath(path: string): Promise<string>;
  /**
   * 接入（或者接着做完）一个项目：能自动做的都做了，返回停在哪里、为什么。做过了再做一次没有影响，以前配好的项目什么都不动。
   * 没有 Claude 登录令牌时先停下来（什么都没动）；skipToken：人要先进主窗口去设置里填启动命令，没有令牌也接入。
   */
  connect(project: string, skipToken: boolean): Promise<ConnectOutcome>;
  /** 写命令现在用哪把签名密钥（只是路径）和它从哪里来。 */
  signingKey(): Promise<SigningKeyInfo>;
  /** 读选中的密钥旁边的公钥（不读私钥）。 */
  inspectKey(path: string): Promise<KeyInfo>;
  /** 存下签名密钥的路径（客户端自己的设置）；null 清掉。 */
  setSigningKey(path: string | null): Promise<SigningKeyInfo>;
  pickKeyFile(): Promise<string | null>;
  /**
   * 准备签名身份：没有密钥时生成工作台自己的，项目一个审批人都没有时登记。做过了再做一次没有影响。
   * join：人点了“把我加为审批人”，项目已经有别的审批人也登记。只准备，不签任何东西。
   */
  prepareSigning(project: string, join: boolean): Promise<SigningIdentity>;
  /** 调度器的定时任务：要装的内容、装没装、安装、移除（现在只支持 macOS 的 LaunchAgent）。 */
  schedulePlan(project: string): Promise<SchedulePlan>;
  scheduleStatus(project: string): Promise<ScheduleStatus>;
  scheduleInstall(project: string): Promise<ScheduleStatus>;
  scheduleRemove(project: string): Promise<ScheduleStatus>;
  /** 监听项目里引擎状态的变化，变了就回调（已经去抖）。返回取消监听的函数。 */
  watch(project: string, onChange: () => void): Promise<() => void>;
  /** 现在用的引擎命令（给出错时的提示用）。 */
  engineCommand(): Promise<string>;

  // ----- 讨论（aipm discuss 一直开着，输出一行一行地作为事件到达；命令层 core/src/discuss.rs） -----
  /** 订阅所有讨论的事件。返回取消订阅的函数。先订阅再开讨论。 */
  onDiscussEvent(cb: (m: DiscussMessage) => void): Promise<() => void>;
  /** 开讨论（token 由界面定，事件带着它）。这个对象已经有一个开着的（界面重新加载过）时接着用那个，返回它的 token。 */
  discussStart(project: string, target: string, fresh: boolean, token: string): Promise<DiscussStarted>;
  /** 说一句话；id 是界面给这句话的编号（accepted、output、turn_done 带着它）。 */
  discussSend(token: string, text: string, id: string): Promise<void>;
  discussInterrupt(token: string): Promise<void>;
  discussEnd(token: string): Promise<void>;
  /** 客户端开着的讨论。 */
  discussList(): Promise<LiveDiscussion[]>;
  /** 引擎的讨论记录的最后一段（.aipm/agents/discussions/<对象>.jsonl），一行一个对象。 */
  discussHistory(project: string, target: string): Promise<(DiscussLine & { dir?: string; line?: string })[]>;

  // ----- 新建需求、接入时的 Claude Code 命令 -----
  /** 找 claude，给出推荐的 agents.command。 */
  claudeInfo(): Promise<ClaudeInfo>;
  /** 用推荐的命令之前：要用工作台的启动脚本时先写好它。 */
  claudePrepare(): Promise<ClaudeInfo>;
  /** 打开终端运行 claude setup-token（命令层自己写的脚本）。 */
  claudeSetupInTerminal(): Promise<void>;
  /** Claude 登录令牌在不在钥匙串里。没有读出令牌的接口：存进去之后界面拿不到它。 */
  claudeTokenStatus(): Promise<ClaudeTokenStatus>;
  claudeTokenSave(token: string): Promise<ClaudeTokenStatus>;
  claudeTokenDelete(): Promise<ClaudeTokenStatus>;
  /** 选一份已有的需求文档，读出文字（不存）。没选时 null。 */
  pickRequirementFile(): Promise<RequirementFile | null>;
}

export function inTauri(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

let api: Promise<EngineApi> | null = null;

export function getEngine(): Promise<EngineApi> {
  if (!api) api = inTauri() ? import("./tauri").then((m) => m.tauriEngine) : import("./mock").then((m) => m.mockEngine);
  return api;
}

/** 引擎的原话：标准错误里从第一个“错误：”开始的那一段（引擎拒绝时的说明，可能有好几行）；没有时用整段错误。 */
export function engineSays(e: unknown): string {
  if (e instanceof EngineFailure && e.error.kind === "exit") {
    const stderr = (e.error.stderr ?? "").trim();
    const at = stderr.indexOf("错误：");
    if (at >= 0) return stderr.slice(at + 3).replace(/\n错误：/g, "\n");
    if (stderr) return stderr;
  }
  return errorText(e);
}

export function errorText(e: unknown): string {
  if (e instanceof EngineFailure) {
    const err = e.error;
    const tail = err.stderr?.trim() ? `\n${err.stderr.trim()}` : "";
    return `${err.message}${tail}`;
  }
  if (e instanceof Error) return e.message;
  return String(e);
}
