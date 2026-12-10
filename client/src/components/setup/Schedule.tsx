// 调度器的定时任务（设计 1.1、第 2 节最后一步、第 7 节）：AI 靠它每分钟运行一次 aipm dispatch 往前走。
// 装之前把要装的东西原样给人看（标签、命令、间隔、日志、plist 的全文），人点了“安装”才装；装了可以移除。
import { useState } from "react";
import { errorText, EngineFailure, type EngineApi } from "../../engine/api";
import type { SchedulePlan, ScheduleStatus } from "../../engine/types";
import { scheduleDetail, scheduleTone } from "../../model/setup";
import { Confirm, ErrorLine, SettingRow, Status } from "./parts";

interface Props {
  engine: EngineApi;
  project: string;
  status: ScheduleStatus | null;
  error?: string;
  onChanged: () => void;
}

export default function Schedule({ engine, project, status, error, onChanged }: Props) {
  const [plan, setPlan] = useState<SchedulePlan | null>(null);
  const [removing, setRemoving] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<{ tone: "warn" | "danger"; text: string } | null>(null);

  async function run(label: string, f: () => Promise<unknown>) {
    setBusy(label);
    setMessage(null);
    try {
      await f();
    } catch (e) {
      const mock = e instanceof EngineFailure && e.error.kind === "mock";
      setMessage({ tone: mock ? "warn" : "danger", text: mock ? e.message : `${label}没有做成：${errorText(e)}` });
    } finally {
      setBusy(null);
      onChanged();
    }
  }

  async function preview() {
    setMessage(null);
    try {
      setPlan(await engine.schedulePlan(project));
    } catch (e) {
      setMessage({ tone: "danger", text: errorText(e) });
    }
  }

  const unsupported = status?.state === "unsupported";
  const installed = status && status.state !== "not_installed" && !unsupported;
  const detail = status ? scheduleDetail(status) : null;
  return (
    <SettingRow
      title="在后台运行 AI"
      desc="AI 靠一个每分钟运行一次的定时任务往前走（aipm dispatch）。装好以后，关掉这个应用 AI 也照常干活"
      warn={detail}
      control={
        <>
          {status && <Status tone={scheduleTone(status)}>{status.text}</Status>}
          {!unsupported && (
            <button className={installed ? "btn" : "btn primary"} disabled={!!busy} onClick={() => void preview()}>
              {installed ? "重新安装…" : "安装…"}
            </button>
          )}
          {installed && (
            <button className="btn" disabled={!!busy} onClick={() => setRemoving(true)}>
              移除…
            </button>
          )}
        </>
      }
    >
      {installed && (
        <p className="small muted">
          日志：<code>{status.log_path}</code>
        </p>
      )}
      <ErrorLine text={error} />
      {message && <div className={`result ${message.tone}`}>{message.text}</div>}
      {busy && <p className="small muted" role="status">正在{busy}……</p>}
      {plan && (
        <Confirm
          title={installed ? "重新安装定时任务？" : "安装定时任务？"}
          lines={[
            `每 ${plan.interval_secs} 秒在项目里运行一次：${plan.command_text}`,
            `写一个文件 ${plan.plist_path}，用 launchctl 加载（只对你这个用户，不要管理员权限）。输出写到 ${plan.log_path}。`,
            `再写一个启动脚本 ${plan.shim_path}，放在定时任务的 PATH 最前面：AI 在会话里运行 aipm 命令时用它找到引擎。它启动引擎时从钥匙串读 Claude 登录令牌（存了的话）；令牌不写进这两个文件。`,
            "定时任务里不带你的签名密钥：调度器只推进 AI 的工作，不以你的身份签名。随时可以在设置里移除。",
          ]}
          confirm={installed ? "重新安装" : "安装"}
          busy={!!busy}
          onCancel={() => setPlan(null)}
          onConfirm={() => {
            setPlan(null);
            void run(installed ? "重新安装" : "安装", () => engine.scheduleInstall(project));
          }}
        >
          {plan.note && <p className="small tone-warn">{plan.note}</p>}
          <details>
            <summary className="small">要写进去的内容（{plan.label}.plist）</summary>
            <pre className="plist">{plan.plist}</pre>
          </details>
          <details>
            <summary className="small">启动脚本（{plan.shim_path}）</summary>
            <pre className="plist">{plan.shim}</pre>
          </details>
        </Confirm>
      )}
      {removing && status && (
        <Confirm
          title="移除定时任务？"
          lines={[`卸掉 ${status.label}，删掉 ${status.plist_path}。日志留着。`, "移除之后 AI 不会自己往前走，直到重新安装。"]}
          confirm="移除"
          danger
          onCancel={() => setRemoving(false)}
          onConfirm={() => {
            setRemoving(false);
            void run("移除", () => engine.scheduleRemove(project));
          }}
        />
      )}
    </SettingRow>
  );
}
