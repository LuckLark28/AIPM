// 隔离的两个开关（aipm.yaml 的 isolation.mode、isolation.session.replace_claude_sandbox；02-engine.md 第 26 节）：
// 真实运行默认按生产配置：隔离开着（隔离用不上时不运行），会话里由引擎的隔离代替 Claude Code 自己的命令沙箱（两层沙箱套不上）。
// 改用 aipm config set，只改那一行、不提交；改完运行隔离自检（aipm doctor isolation）看在这台电脑上用不用得上。
import type { ConfigGet, DoctorIsolation } from "../../engine/types";
import type { Actions } from "../../hooks/useActions";
import { isolationArgv, isolationView, ISOLATION_RECOMMENDED, isolationLine } from "../../model/setup";
import { CheckRow, ResultBox } from "./parts";

const SCOPE = "config:isolation";

interface Props {
  cfg: ConfigGet;
  actions: Actions;
  onChanged: () => void;
  /** 最近一次隔离自检；showSelftest 时显示在这里 */
  isolation?: DoctorIsolation | null;
  showSelftest?: boolean;
  onSelftest?: () => void;
  selftestRunning?: boolean;
}

export default function IsolationSwitches({ cfg, actions, onChanged, isolation, showSelftest, onSelftest, selftestRunning }: Props) {
  const v = isolationView(cfg);
  const state = actions.state(SCOPE);
  const busy = state.running != null;

  async function set(args: string[][], label: string) {
    for (const a of args) {
      const out = await actions.run(SCOPE, label, a);
      if (!out?.ok) break;
    }
    onChanged();
  }

  const iso = isolation ? isolationLine(isolation) : null;
  return (
    <div className="isolation-switches">
      {!v.supported && <p className="small tone-warn">引擎版本太旧，读不到隔离的配置（config get 里没有 isolation.mode）。</p>}
      <CheckRow tone={v.mode.tone} text={v.mode.text} detail={v.mode.detail}>
        <div className="row-buttons">
          {(["required", "warn"] as const).map((m) => (
            <button key={m} className={v.mode.value === m ? "btn primary" : "btn"} disabled={busy || v.mode.value === m || !v.supported} onClick={() => void set([isolationArgv.mode(m)], m === "required" ? "打开隔离" : "改成用不上时照常运行")}>
              {m === "required" ? "用不上就不运行（推荐）" : "用不上也照常运行"}
            </button>
          ))}
        </div>
      </CheckRow>
      <CheckRow tone={v.replace.tone} text={v.replace.text} detail={v.replace.detail}>
        <div className="row-buttons">
          {([true, false] as const).map((b) => (
            <button key={String(b)} className={v.replace.value === b ? "btn primary" : "btn"} disabled={busy || v.replace.value === b || !v.supported} onClick={() => void set([isolationArgv.replace(b)], b ? "由引擎的隔离代替" : "保留 Claude Code 自己的沙箱")}>
              {b ? "由引擎的隔离代替（推荐）" : "不代替"}
            </button>
          ))}
        </div>
      </CheckRow>
      {v.supported && !v.recommended && (
        <div className="row-buttons">
          <button className="btn primary" disabled={busy} onClick={() => void set(v.toRecommended, "按推荐设置")}>
            按推荐设置（{ISOLATION_RECOMMENDED}）
          </button>
        </div>
      )}
      <ResultBox scope={state} onDismiss={() => actions.dismiss(SCOPE)} />
      {showSelftest && (
        <>
          {iso ? (
            <CheckRow tone={iso.tone} text={iso.text} detail={iso.detail}>
              {iso.lines.length > 0 && (
                <ul className="small iso-lines">
                  {iso.lines.map((l) => (
                    <li key={l}>{l}</li>
                  ))}
                </ul>
              )}
              {isolation?.claude_sandbox?.length ? (
                <ul className="small iso-lines">
                  {isolation.claude_sandbox.map((l) => (
                    <li key={l}>{l}</li>
                  ))}
                </ul>
              ) : null}
            </CheckRow>
          ) : (
            <p className="small muted">改完运行一次隔离自检：真的在隔离里试一遍，看这台电脑上用不用得上。</p>
          )}
          {onSelftest && (
            <div className="row-buttons">
              <button className="btn" disabled={selftestRunning} onClick={onSelftest}>
                {selftestRunning ? "正在运行隔离自检……" : isolation ? "重新运行隔离自检" : "运行隔离自检"}
              </button>
            </div>
          )}
        </>
      )}
    </div>
  );
}
