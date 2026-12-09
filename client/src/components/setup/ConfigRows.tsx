// 项目配置里的三项一行的值（主干分支、Agent 启动命令、测试命令）：显示文件里的值和主干上不一样时的说明，点“修改”改。
// 改用 aipm config set（只改主检出里 aipm.yaml 的那一行，不提交）；能不能改由引擎判断（分支要存在、命令要一行）。
import { useState } from "react";
import type { ConfigGet } from "../../engine/types";
import type { Actions } from "../../hooks/useActions";
import { CONFIG_HINTS, mutationView, setupArgv, suggestTestReport, trunkNote, type ScalarKey } from "../../model/setup";
import { CheckRow, ResultBox } from "./parts";

const LABELS: Record<ScalarKey, string> = { base_branch: "主干分支", "agents.command": "启动 AI 的命令", "commands.test": "项目的测试命令", "commands.test_report": "逐个用例的测试命令" };
const PLACEHOLDERS: Record<ScalarKey, string> = {
  base_branch: "main",
  "agents.command": "claude 的完整路径和参数，例如 /path/to/claude",
  "commands.test": "例如 make test、npm test、pytest -q",
  "commands.test_report": "例如 pytest -q --junitxml={report} {tests}",
};

function Row({ k, cfg, actions, onChanged }: { k: ScalarKey; cfg: ConfigGet; actions: Actions; onChanged: () => void }) {
  const item = cfg.items[k]!;
  const value = item.value ?? "";
  const suggestion = k === "commands.test_report" && !value ? suggestTestReport(cfg.items["commands.test"].value) : null;
  const [editing, setEditing] = useState(!value);
  const [text, setText] = useState(value);
  const scope = `config:${k}`;
  const state = actions.state(scope);
  const args = setupArgv.configSet(k, text);
  const note = trunkNote(item);

  async function save() {
    if (!args) return;
    const out = await actions.run(scope, `保存${LABELS[k]}`, args);
    if (out?.ok) setEditing(false);
    onChanged();
  }

  return (
    <div className="config-row">
      <span className="config-label">{LABELS[k]}</span>
      <div className="config-value">
        {editing ? (
          <input
            className="text-input"
            value={text}
            placeholder={PLACEHOLDERS[k]}
            aria-label={LABELS[k]}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && void save()}
          />
        ) : (
          <code>{value || "（空）"}</code>
        )}
        <p className="small muted">{CONFIG_HINTS[k]}</p>
        {suggestion && text !== suggestion && (
          <p className="small">
            按你的测试命令，可以用 <code>{suggestion}</code>{" "}
            <button className="link" onClick={() => setText(suggestion)}>
              填进去
            </button>
          </p>
        )}
        {note && <p className="small tone-warn">{note}</p>}
        <ResultBox scope={state} onDismiss={() => actions.dismiss(scope)} />
      </div>
      <div className="config-buttons">
        {editing ? (
          <>
            <button className="btn primary" disabled={!args || args[3] === value || !!state.running} onClick={() => void save()}>
              保存
            </button>
            {value && (
              <button className="btn" onClick={() => (setEditing(false), setText(value))}>
                取消
              </button>
            )}
          </>
        ) : (
          <button className="btn" onClick={() => (setText(value), setEditing(true))}>
            修改
          </button>
        )}
      </div>
    </div>
  );
}

export default function ConfigRows({ cfg, actions, onChanged, keys }: { cfg: ConfigGet; actions: Actions; onChanged: () => void; keys: ScalarKey[] }) {
  return (
    <div className="config-rows">
      {keys.filter((k) => cfg.items[k]).map((k) => (
        <Row key={`${k}:${cfg.items[k]!.value ?? ""}`} k={k} cfg={cfg} actions={actions} onChanged={onChanged} />
      ))}
    </div>
  );
}

const MUTATION = "config:mutation";

/** 变异检查：项目没有这条命令时，由人决定要不要放弃这一项核对（test_evidence.mutation）。 */
export function MutationRow({ cfg, actions, onChanged }: { cfg: ConfigGet; actions: Actions; onChanged: () => void }) {
  const v = mutationView(cfg);
  if (!v) return null;
  const state = actions.state(MUTATION);
  const set = (to: "required" | "off") => void actions.run(MUTATION, to === "off" ? "放弃变异检查" : "恢复变异检查", setupArgv.mutation(to)).then(onChanged);
  return (
    <div className="config-row">
      <span className="config-label">变异检查</span>
      <div className="config-value">
        <CheckRow tone={v.blocks ? "warn" : "ok"} text={v.text} detail={v.detail} />
        <ResultBox scope={state} onDismiss={() => actions.dismiss(MUTATION)} />
      </div>
      <div className="config-buttons">
        {!cfg.items["commands.mutation"]?.value && (
          <button className="btn" disabled={!!state.running} onClick={() => set(v.value === "off" ? "required" : "off")}>
            {v.value === "off" ? "恢复这一项核对" : "放弃这一项核对"}
          </button>
        )}
      </div>
    </div>
  );
}
