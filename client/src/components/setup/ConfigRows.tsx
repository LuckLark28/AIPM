// 项目配置里的三项一行的值（主干分支、Agent 启动命令、测试命令）：显示文件里的值和主干上不一样时的说明，点“修改”改。
// 改用 aipm config set（只改主检出里 aipm.yaml 的那一行，不提交）；能不能改由引擎判断（分支要存在、命令要一行）。
import { useState } from "react";
import type { ConfigGet } from "../../engine/types";
import type { Actions } from "../../hooks/useActions";
import { CONFIG_HINTS, mutationView, setupArgv, suggestTestReport, trunkNote, type ScalarKey } from "../../model/setup";
import { ResultBox, SettingRow } from "./parts";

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
    <SettingRow
      title={LABELS[k]}
      desc={CONFIG_HINTS[k]}
      warn={note}
      control={
        !editing && (
          <>
            <code title={value}>{value || "（空）"}</code>
            <button className="btn" onClick={() => (setText(value), setEditing(true))}>
              修改…
            </button>
          </>
        )
      }
    >
      {editing && (
        <div className="set-edit">
          <input
            className="text-input"
            value={text}
            placeholder={PLACEHOLDERS[k]}
            aria-label={LABELS[k]}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && void save()}
          />
          {value && (
            <button className="btn" onClick={() => (setEditing(false), setText(value))}>
              取消
            </button>
          )}
          <button className="btn primary" disabled={!args || args[3] === value || !!state.running} onClick={() => void save()}>
            保存
          </button>
        </div>
      )}
      {editing && suggestion && text !== suggestion && (
        <p className="small">
          按你的测试命令，可以用 <code>{suggestion}</code>{" "}
          <button className="link" onClick={() => setText(suggestion)}>
            填进去
          </button>
        </p>
      )}
      <ResultBox scope={state} onDismiss={() => actions.dismiss(scope)} />
    </SettingRow>
  );
}

export default function ConfigRows({ cfg, actions, onChanged, keys }: { cfg: ConfigGet; actions: Actions; onChanged: () => void; keys: ScalarKey[] }) {
  return (
    <>
      {keys.filter((k) => cfg.items[k]).map((k) => (
        <Row key={`${k}:${cfg.items[k]!.value ?? ""}`} k={k} cfg={cfg} actions={actions} onChanged={onChanged} />
      ))}
    </>
  );
}

const MUTATION = "config:mutation";

/** 变异检查：项目没有这条命令时，由人决定要不要放弃这一项核对（test_evidence.mutation）。 */
export function MutationRow({ cfg, actions, onChanged }: { cfg: ConfigGet; actions: Actions; onChanged: () => void }) {
  const v = mutationView(cfg);
  if (!v) return null;
  const state = actions.state(MUTATION);
  const set = (to: "required" | "off") => void actions.run(MUTATION, to === "off" ? "放弃变异检查" : "恢复变异检查", setupArgv.mutation(to)).then(onChanged);
  const hasCommand = !!cfg.items["commands.mutation"]?.value;
  return (
    <SettingRow
      title="核对测试是否真的管用（变异检查）"
      desc={hasCommand ? v.text : v.detail}
      warn={v.blocks ? v.text : null}
      control={
        hasCommand ? (
          <code title={v.detail ?? undefined}>{v.detail}</code>
        ) : (
          <select className="select" aria-label="没有变异检查命令时" value={v.value} disabled={!!state.running} onChange={(e) => set(e.target.value as "required" | "off")}>
            <option value="required">必须核对</option>
            <option value="off">放弃这一项核对</option>
          </select>
        )
      }
    >
      <ResultBox scope={state} onDismiss={() => actions.dismiss(MUTATION)} />
    </SettingRow>
  );
}
