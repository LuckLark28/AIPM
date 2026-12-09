// 签名的提示条：主窗口顶上和接入项目时用同一个（内容见 model/signing.ts）。
import type { Signing } from "../hooks/useSigning";
import { signingNotice, type SigningButton } from "../model/signing";

export default function SigningNotice({ signing, onSettings }: { signing: Signing; onSettings: () => void }) {
  const n = signingNotice(signing);
  if (!n) return signing.preparing ? <p className="small muted" role="status">正在准备签名密钥……</p> : null;
  const on: Record<SigningButton, () => void> = { join: () => void signing.join(), retry: () => void signing.retry(), settings: onSettings, dismiss: signing.dismiss };
  return (
    <section className={`signing-notice ${n.tone}`} aria-label="签名" role="status">
      <div>
        <p>
          <b>{n.title}</b>
        </p>
        {n.lines.map((l) => (
          <p key={l} className="small">
            {l}
          </p>
        ))}
      </div>
      <div className="row-buttons">
        {n.buttons.map((b) => (
          <button key={b.id} className={b.primary ? "btn primary" : "btn"} disabled={signing.preparing} onClick={on[b.id]}>
            {signing.preparing && b.primary ? "正在准备……" : b.label}
          </button>
        ))}
      </div>
    </section>
  );
}
