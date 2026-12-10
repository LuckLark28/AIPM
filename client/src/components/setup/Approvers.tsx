// 审批人名单（画布 Settings 的“审批人”；9.12）：名字、公钥、能做什么；添加、修改（权限、换公钥）、删除。
// 都用 aipm config approver（只改 aipm.yaml 里那一项，不提交）。不能删掉最后一个能批准的人、公钥的格式、名字重复，都由引擎判断。
import { useState } from "react";
import type { Approver, ConfigGet } from "../../engine/types";
import type { Actions } from "../../hooks/useActions";
import { approverWithKey, canText, isApproverName, parseCan, setupArgv, shortKey } from "../../model/setup";
import { Confirm, ResultBox } from "./parts";

const SCOPE = "config:approvers";
const CAN_HINT = "all 表示全部；或者列出 approve、reject、deploy、rollback、suspend、resume、cancel……，只批准某个阶段写 approve:deploy";

function Editor({ a, myKey, actions, onDone }: { a: Approver; myKey: string | null; actions: Actions; onDone: () => void }) {
  const [can, setCan] = useState((a.can ?? ["all"]).join(", "));
  const [useMine, setUseMine] = useState(false);
  const [name, setName] = useState(a.name);
  const renamed = name.trim() !== a.name;
  const canList = parseCan(can);
  const canChanged = canList.join(",") !== (a.can ?? ["all"]).join(",");
  const args = setupArgv.approverUpdate(a.name, { publicKey: useMine ? myKey : null, can: canChanged ? canList : null });
  const mineDiffers = myKey && approverWithKey([a], myKey) == null;
  async function save() {
    if (args && !(await actions.run(SCOPE, `修改审批人 ${a.name}`, args))?.ok) return;
    if (renamed && !(await actions.run(SCOPE, `给审批人 ${a.name} 改名`, setupArgv.approverRename(a.name, name)))?.ok) return;
    onDone();
  }
  return (
    <div className="approver-editor">
      <label className="field">
        <span className="small">名字</span>
        <input className="text-input" value={name} onChange={(e) => setName(e.target.value)} />
        <span className="small muted">还没签过任何东西时可以改。签过之后改不了：签名按名字核对。</span>
      </label>
      <label className="field">
        <span className="small">能做什么</span>
        <input className="text-input" value={can} onChange={(e) => setCan(e.target.value)} />
        <span className="small muted">{CAN_HINT}</span>
      </label>
      {mineDiffers && (
        <label className="small">
          <input type="checkbox" checked={useMine} onChange={(e) => setUseMine(e.target.checked)} /> 公钥换成这台电脑上选的签名密钥（{shortKey(myKey!)}）
        </label>
      )}
      <div className="row-buttons">
        <button
          className="btn primary"
          disabled={(!args && !renamed) || (renamed && !isApproverName(name)) || !!actions.state(SCOPE).running}
          onClick={() => void save()}
        >
          保存
        </button>
        <button className="btn" onClick={onDone}>
          取消
        </button>
      </div>
    </div>
  );
}

function AddForm({ actions, onDone }: { actions: Actions; onDone: () => void }) {
  const [name, setName] = useState("");
  const [key, setKey] = useState("");
  const [can, setCan] = useState("all");
  const ok = isApproverName(name) && key.trim().split(/\s+/).length >= 2 && parseCan(can).length > 0;
  return (
    <div className="approver-editor">
      <label className="field">
        <span className="small">名字（字母、数字和 . _ @ -）</span>
        <input className="text-input" value={name} onChange={(e) => setName(e.target.value)} placeholder="例如 oncall" />
      </label>
      <label className="field">
        <span className="small">SSH 公钥那一行（他的 .pub 文件里的内容，ssh-ed25519 AAAA…）</span>
        <textarea rows={2} value={key} onChange={(e) => setKey(e.target.value)} />
      </label>
      <label className="field">
        <span className="small">能做什么</span>
        <input className="text-input" value={can} onChange={(e) => setCan(e.target.value)} />
        <span className="small muted">{CAN_HINT}</span>
      </label>
      <div className="row-buttons">
        <button
          className="btn primary"
          disabled={!ok || !!actions.state(SCOPE).running}
          onClick={() => void actions.run(SCOPE, `登记审批人 ${name.trim()}`, setupArgv.approverAdd(name, key.replace(/\s+/g, " "), parseCan(can))).then((out) => out?.ok && onDone())}
        >
          登记
        </button>
        <button className="btn" onClick={onDone}>
          取消
        </button>
      </div>
    </div>
  );
}

export default function Approvers({ cfg, myKey, actions }: { cfg: ConfigGet; myKey: string | null; actions: Actions }) {
  const list = cfg.items["approvals.approvers"].value ?? [];
  const [editing, setEditing] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState<string | null>(null);
  const state = actions.state(SCOPE);
  return (
    <div className="approvers">
      <p className="muted">人的动作（批准、发布、暂缓……）都用这里登记的 SSH 公钥签名。不能删掉最后一个能批准的人。</p>
      {cfg.approver_problems.map((p) => (
        <p key={p} className="small tone-danger">
          {p}
        </p>
      ))}
      {list.length === 0 ? (
        <p className="small tone-warn">还没有登记审批人：人的动作都做不了。</p>
      ) : (
        <div className="config-rows">
          {list.map((a) => (
            <div key={a.name} className="config-row">
              <span className="config-label">
                {a.name}
                {approverWithKey([a], myKey) && <span className="small muted">（这台电脑的密钥）</span>}
              </span>
              <div className="config-value">
                <code>{shortKey(a.key)}</code>
                {editing === a.name ? (
                  <Editor a={a} myKey={myKey} actions={actions} onDone={() => setEditing(null)} />
                ) : (
                  <span className="small">能做：{canText(a.can)}</span>
                )}
              </div>
              <div className="config-buttons">
                {editing !== a.name && (
                  <>
                    <button className="btn" disabled={!!state.running} onClick={() => setEditing(a.name)}>
                      修改
                    </button>
                    <button className="btn" disabled={!!state.running} onClick={() => setRemoving(a.name)}>
                      删除
                    </button>
                  </>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
      {adding ? (
        <AddForm actions={actions} onDone={() => setAdding(false)} />
      ) : (
        <div className="row-buttons">
          <button className="btn" onClick={() => setAdding(true)}>
            添加审批人
          </button>
        </div>
      )}
      <ResultBox scope={state} onDismiss={() => actions.dismiss(SCOPE)} />
      {removing && (
        <Confirm
          title={`删掉审批人 ${removing}？`}
          lines={["只改这台电脑上的 aipm.yaml；提交到主干、经过评审之后才在 CI 和别的机器上生效。"]}
          confirm="删除"
          danger
          onCancel={() => setRemoving(null)}
          onConfirm={() => {
            const name = removing;
            setRemoving(null);
            void actions.run(SCOPE, `删除审批人 ${name}`, setupArgv.approverRemove(name));
          }}
        />
      )}
    </div>
  );
}
