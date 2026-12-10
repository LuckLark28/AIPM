// 签名的提示条（内容见 model/signing.ts）：只在要人决定、用不了、没准备成时出现。
import type { Signing } from "../hooks/useSigning";
import { signingNotice, type SigningButton } from "../model/signing";
import NoticeBar from "./NoticeBar";

export default function SigningNotice({ signing, onSettings }: { signing: Signing; onSettings: () => void }) {
  const n = signingNotice(signing);
  if (!n) return null;
  const on: Record<SigningButton, () => void> = { join: () => void signing.join(), retry: () => void signing.retry(), settings: onSettings };
  return (
    <NoticeBar label="签名" tone={n.tone} title={n.title} lines={n.lines}>
      {n.buttons.map((b) => (
        <button key={b.id} className={b.primary ? "btn primary" : "btn"} disabled={signing.preparing} onClick={on[b.id]}>
          {signing.preparing && b.primary ? "正在准备……" : b.label}
        </button>
      ))}
    </NoticeBar>
  );
}
