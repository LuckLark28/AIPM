// 项目初始化的提示条（内容见 model/onboard.ts），和做完之后要人决定的一件事：没有变异检查命令时要不要放弃那项核对。
import type { Actions } from "../hooks/useActions";
import { useRemembered, type Onboard } from "../hooks/useOnboard";
import type { ConfigGet } from "../engine/types";
import { askMutation, MUTATION_ASK, onboardArgv, type OnboardButton, type OnboardNotice } from "../model/onboard";
import { setupArgv } from "../model/setup";
import NoticeBar from "./NoticeBar";
import { ResultBox } from "./setup/parts";

const START = "onboard";
const MUTATION = "onboard:mutation";

interface Props {
  notice: OnboardNotice | null;
  onboard: Onboard;
  project: string;
  cfg: ConfigGet | null;
  actions: Actions;
  onSettings: () => void;
  onToken: () => void;
  onClose: () => void;
}

export default function OnboardBar({ notice, onboard, project, cfg, actions, onSettings, onToken, onClose }: Props) {
  const [later, setLater] = useRemembered(`aipm.workbench.mutationLater:${project}`);
  const start = actions.state(START);
  const mutation = actions.state(MUTATION);
  const on: Record<OnboardButton, () => void> = {
    resume: () => void onboard.resume(),
    // 重新开始之后看一眼定时任务还在不在（停着时 onboard.stop 说明）
    start: () => void actions.run(START, "重新开始初始化", onboardArgv.start()).then((out) => (out?.ok ? onboard.resume() : undefined)),
    settings: onSettings,
    token: onToken,
    close: onClose,
  };
  return (
    <>
      {notice && (
        <NoticeBar label="项目初始化" tone={notice.tone} title={notice.title} lines={notice.lines} more={notice.more}>
          {notice.buttons.length > 0 &&
            notice.buttons.map((b) => (
              <button key={b.id} className={b.primary ? "btn primary" : "btn"} disabled={!!start.running} onClick={on[b.id]}>
                {b.label}
              </button>
            ))}
        </NoticeBar>
      )}
      {start.result && start.result.tone !== "ok" && <ResultBox scope={start} onDismiss={() => actions.dismiss(START)} />}
      {askMutation(onboard.show, cfg, later != null) && (
        <NoticeBar label="要你决定的一件事" tone="info" title={MUTATION_ASK.title} lines={MUTATION_ASK.lines}>
          <button className="btn" disabled={!!mutation.running} onClick={() => void actions.run(MUTATION, "记下来", setupArgv.mutation("off"))}>
            不做这项核对
          </button>
          <button className="btn" disabled={!!mutation.running} onClick={() => setLater("1")} title="不再问。之后在设置的“变异检查”里改">
            以后再说
          </button>
        </NoticeBar>
      )}
      {mutation.result && mutation.result.tone !== "ok" && <ResultBox scope={mutation} onDismiss={() => actions.dismiss(MUTATION)} />}
    </>
  );
}
