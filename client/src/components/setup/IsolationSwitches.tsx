// 隔离的两个开关（aipm.yaml 的 isolation.mode、isolation.session.replace_claude_sandbox；02-engine.md 第 26 节）：
// 真实运行默认按生产配置：隔离开着（隔离用不上时不运行），会话里由引擎的隔离代替 Claude Code 自己的命令沙箱（两层沙箱套不上）。
// 改用 aipm config set，只改那一行、不提交；改完运行隔离自检（aipm doctor isolation）看在这台电脑上用不用得上。
import type { ConfigGet, DoctorIsolation, OnboardShow } from "../../engine/types";
import type { Actions, ScopeState } from "../../hooks/useActions";
import { isolationArgv, isolationView, ISOLATION_RECOMMENDED, isolationLine } from "../../model/setup";
import { ResultBox, SettingRow, Status } from "./parts";

const SCOPE = "config:isolation";

interface Props {
  cfg: ConfigGet;
  actions: Actions;
  onChanged: () => void;
  /** 人在这里点的最近一次自检 */
  isolation: DoctorIsolation | null;
  /** 项目初始化时引擎自动跑过的 */
  auto: OnboardShow["isolation"] | null;
  selftest: ScopeState;
  onSelftest: () => void;
  onDismissSelftest: () => void;
}

export default function IsolationSwitches({ cfg, actions, onChanged, isolation, auto, selftest, onSelftest, onDismissSelftest }: Props) {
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
  const checked = iso ? { tone: iso.tone, text: iso.text } : auto?.ok != null ? { tone: auto.ok ? ("ok" as const) : ("warn" as const), text: auto.ok ? "通过" : "没通过" } : null;
  const lines = iso ? [...iso.lines, ...(isolation?.claude_sandbox ?? [])] : auto?.ok != null ? auto.lines : [];
  return (
    <>
      {!v.supported && <p className="small tone-warn">引擎版本太旧，读不到隔离的配置（config get 里没有 isolation.mode）。</p>}
      <SettingRow
        title="隔离用不上时"
        desc={v.mode.tone === "ok" ? v.mode.text : v.mode.detail}
        warn={v.mode.tone === "ok" ? (v.mode.detail === "isolation.mode" ? null : v.mode.detail) : v.mode.text}
        control={
          <select
            className="select"
            aria-label="隔离用不上时"
            value={v.mode.value ?? ""}
            disabled={busy || !v.supported}
            onChange={(e) => {
              const m = e.target.value as "required" | "warn";
              void set([isolationArgv.mode(m)], m === "required" ? "打开隔离" : "改成用不上时照常运行");
            }}
          >
            {v.mode.value == null && <option value="">没有隔离</option>}
            <option value="required">不运行（推荐）</option>
            <option value="warn">照常运行</option>
          </select>
        }
      />
      <SettingRow
        title="代替 Claude Code 自己的命令沙箱"
        desc={v.replace.tone === "ok" ? v.replace.text : v.replace.detail}
        warn={v.replace.tone === "ok" ? (v.replace.detail?.startsWith("isolation.") ? null : v.replace.detail) : v.replace.text}
        control={
          <button
            className="switch"
            role="switch"
            aria-checked={v.replace.value === true}
            aria-label="代替 Claude Code 自己的命令沙箱"
            disabled={busy || !v.supported}
            onClick={() => void set([isolationArgv.replace(v.replace.value !== true)], v.replace.value !== true ? "由引擎的隔离代替" : "保留 Claude Code 自己的沙箱")}
          />
        }
      />
      {v.supported && !v.recommended && (
        <SettingRow
          title="改回推荐的设置"
          desc={ISOLATION_RECOMMENDED}
          control={
            <button className="btn primary" disabled={busy} onClick={() => void set(v.toRecommended, "按推荐设置")}>
              按推荐设置
            </button>
          }
        />
      )}
      <ResultBox scope={state} onDismiss={() => actions.dismiss(SCOPE)} />
      <SettingRow
        title="隔离自检"
        desc={`真的在隔离里试一遍，看这台电脑上用不用得上。${iso ? iso.detail ?? "" : auto?.ok != null ? "上次是初始化时自动检查的。" : "初始化时会自动跑一次。"}`}
        control={
          <>
            {checked && <Status tone={checked.tone}>{checked.text}</Status>}
            <button className="btn" disabled={!!selftest.running} title="可能要一分钟" onClick={onSelftest}>
              {selftest.running ? "正在检查……" : checked ? "重新检查" : "检查"}
            </button>
          </>
        }
      >
        <Lines of={lines} />
        {!isolation && selftest.result && <ResultBox scope={selftest} onDismiss={onDismissSelftest} />}
      </SettingRow>
    </>
  );
}

function Lines({ of }: { of: string[] }) {
  return of.length ? (
    <ul className="small iso-lines">
      {of.map((l) => (
        <li key={l}>{l}</li>
      ))}
    </ul>
  ) : null;
}
