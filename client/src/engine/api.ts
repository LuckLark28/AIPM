// 客户端读写引擎的唯一入口。桌面应用里走 Rust 命令层（src-tauri/src/lib.rs）；浏览器里直接打开（pnpm dev）时用 mock，
// 数据是从真实引擎的输出存下来的（src/mock/fixtures，生成方法见 client/README.md）。
import type { ActOutcome, EngineError, KeyInfo, SchedulePlan, ScheduleStatus, SigningKeyInfo } from "./types";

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
  pickFolder(title?: string): Promise<string | null>;
  /** 一个目录的规范路径（接入项目时用）。 */
  canonicalPath(path: string): Promise<string>;
  /** 写命令现在用哪把签名密钥（只是路径）和它从哪里来。 */
  signingKey(): Promise<SigningKeyInfo>;
  /** 读选中的密钥旁边的公钥（不读私钥）。 */
  inspectKey(path: string): Promise<KeyInfo>;
  /** 存下签名密钥的路径（客户端自己的设置）；null 清掉。 */
  setSigningKey(path: string | null): Promise<SigningKeyInfo>;
  pickKeyFile(): Promise<string | null>;
  /** 调度器的定时任务：要装的内容、装没装、安装、移除（现在只支持 macOS 的 LaunchAgent）。 */
  schedulePlan(project: string): Promise<SchedulePlan>;
  scheduleStatus(project: string): Promise<ScheduleStatus>;
  scheduleInstall(project: string): Promise<ScheduleStatus>;
  scheduleRemove(project: string): Promise<ScheduleStatus>;
  /** 监听项目里引擎状态的变化，变了就回调（已经去抖）。返回取消监听的函数。 */
  watch(project: string, onChange: () => void): Promise<() => void>;
  /** 现在用的引擎命令（给出错时的提示用）。 */
  engineCommand(): Promise<string>;
}

/** 选目录的对话框标题：接入项目用这个（mock 据此给接入的示例目录）。 */
export const CONNECT_PICK_TITLE = "选要接入的项目目录";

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
