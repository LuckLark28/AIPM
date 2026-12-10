// 这台电脑上签名用的密钥（设置页的“签名密钥”）。
// 没选过时工作台自动准备一把（core/src/identity.rs），这里可以换成自己的。人选自己的私钥文件（或 ssh-agent 里的密钥的 .pub）；客户端只读它旁边的公钥，登记审批人时把公钥交给 aipm config approver add，
// 只把私钥的路径存进客户端自己的设置，写命令运行时作为 AIPM_SIGNING_KEY 交给引擎。启动时环境变量里有 AIPM_SIGNING_KEY 的，它优先。
import { useEffect, useState } from "react";
import { errorText, type EngineApi } from "../../engine/api";
import type { ConfigGet, DoctorSigning, KeyInfo, SigningKeyInfo } from "../../engine/types";
import type { Actions } from "../../hooks/useActions";
import { approverWithKey, canText, isApproverName, keySourceText, setupArgv, signingLine } from "../../model/setup";
import { ErrorLine, ResultBox, SettingRow, Status } from "./parts";

const SCOPE = "config:my-key";
/** 工作台自己的密钥的文件名（core/src/identity.rs 的 KEY_FILE） */
const WORKBENCH_KEY = "aipm_workbench_ed25519";

/** 公钥注释里 @ 前面的部分当默认的名字（me@laptop → me），不合规就空着让人填。 */
function nameFrom(comment: string): string {
  const n = comment.split("@")[0].trim();
  return isApproverName(n) ? n : "";
}

interface Props {
  engine: EngineApi;
  cfg: ConfigGet | null;
  signing: DoctorSigning | null;
  keyInfo: SigningKeyInfo | null;
  actions: Actions;
  onChanged: () => void;
  onRecheck: () => void;
}

export default function MyKey({ engine, cfg, signing, keyInfo, actions, onChanged, onRecheck }: Props) {
  const [toggled, setOpen] = useState<boolean | null>(null);
  const open = toggled ?? keyInfo?.source === "none"; // 还没选过的直接展开
  const [path, setPath] = useState("");
  const [picked, setPicked] = useState<KeyInfo | null>(null);
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const state = actions.state(SCOPE);
  const approvers = cfg?.items["approvals.approvers"].value ?? [];
  const registered = picked ? approverWithKey(approvers, picked.public_key) : undefined;
  const overridden = keyInfo && (keyInfo.source === "env" || keyInfo.source === "engine");

  // 设置里已经存了：读出它的公钥，好认出登记的是谁
  useEffect(() => {
    if (keyInfo?.stored && !path) {
      setPath(keyInfo.stored);
      engine.inspectKey(keyInfo.stored).then(setPicked, () => undefined);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [keyInfo?.stored]);

  async function inspect(p: string) {
    setError(null);
    setPicked(null);
    if (!p.trim()) return;
    try {
      const info = await engine.inspectKey(p.trim());
      setPicked(info);
      setPath(info.key_path);
      if (!name) setName(nameFrom(info.comment));
    } catch (e) {
      setError(errorText(e));
    }
  }

  async function choose() {
    const p = await engine.pickKeyFile().catch((e) => (setError(errorText(e)), null));
    if (p) await inspect(p);
  }

  async function useKey(info: KeyInfo) {
    setSaving(true);
    setError(null);
    try {
      await engine.setSigningKey(info.key_path);
      onChanged();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setSaving(false);
    }
  }

  async function register(info: KeyInfo) {
    const out = await actions.run(SCOPE, `登记审批人 ${name.trim()}`, setupArgv.approverAdd(name, info.public_key, ["all"]));
    if (out?.ok) await useKey(info);
  }

  async function forget() {
    setSaving(true);
    try {
      await engine.setSigningKey(null);
      setPicked(null);
      setPath("");
      onChanged();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setSaving(false);
    }
  }

  const line = signingLine(signing, keyInfo);
  const inUse = picked && keyInfo?.stored === picked.key_path;
  return (
    <SettingRow
      title="签名密钥"
      desc={line.detail && line.detail !== keyInfo?.path ? line.detail : keyInfo?.path ? keySourceText(keyInfo) : null}
      control={
        <>
          <Status tone={line.tone}>{line.text}</Status>
          <button className="btn" onClick={onRecheck}>
            重新检查
          </button>
          <button className="btn" aria-expanded={open} onClick={() => setOpen(!open)}>
            {open ? "收起" : "修改…"}
          </button>
        </>
      }
    >
      {keyInfo?.path && (
        <p className="small muted">
          现在用的：<code>{keyInfo.path}</code>
        </p>
      )}
      {keyInfo?.path?.endsWith(`/${WORKBENCH_KEY}`) && (
        <p className="small muted">这把是工作台生成的，没有口令：以你的身份运行的别的程序也能读到它。介意的话，换成一把有口令、放在 ssh-agent 里的密钥。</p>
      )}
      {overridden && keyInfo?.stored && <p className="small tone-warn">设置里选的 {keyInfo.stored} 现在不生效：环境变量优先。</p>}
      {open && (
        <div className="approver-editor">
      <div className="key-picker">
        <input
          className="text-input"
          value={path}
          placeholder="~/.ssh/id_ed25519"
          aria-label="签名用的密钥文件"
          onChange={(e) => (setPath(e.target.value), setPicked(null))}
          onKeyDown={(e) => e.key === "Enter" && void inspect(path)}
          onBlur={() => !picked && path.trim() && void inspect(path)}
        />
        <button className="btn" onClick={() => void choose()}>
          选择文件…
        </button>
      </div>
      <ErrorLine text={error} />
      {picked && (
        <div className="key-found">
          <p className="small">
            公钥 <code>{picked.short}</code>
            {picked.comment ? `（${picked.comment}）` : ""}，在 <code>{picked.public_key_path}</code>
          </p>
          {registered ? (
            <>
              <p className="small">
                已登记为审批人 <b>{registered.name}</b>（{canText(registered.can)}）。
              </p>
              {!inUse && (
                <div className="row-buttons">
                  <button className="btn primary" disabled={saving} onClick={() => void useKey(picked)}>
                    用这把密钥签名
                  </button>
                </div>
              )}
            </>
          ) : cfg ? (
            <>
              <p className="small">这把密钥还没登记。登记成审批人（能做全部的事，之后可以在设置里改），并用它签名：</p>
              <div className="key-picker">
                <input className="text-input" value={name} placeholder="你的名字（字母、数字和 . _ @ -）" aria-label="审批人的名字" onChange={(e) => setName(e.target.value)} />
                <button className="btn primary" disabled={!isApproverName(name) || saving || !!state.running} onClick={() => void register(picked)}>
                  登记并用它签名
                </button>
              </div>
            </>
          ) : null}
        </div>
      )}
      {keyInfo?.stored && (
        <div className="row-buttons">
          <button className="link" disabled={saving} onClick={() => void forget()}>
            不再用设置里的这把密钥
          </button>
        </div>
      )}
        </div>
      )}
      <ResultBox scope={state} onDismiss={() => actions.dismiss(SCOPE)} />
    </SettingRow>
  );
}
