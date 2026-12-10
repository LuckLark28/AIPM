// 签名的提示（第 7 节“签名密钥用不了”）：能不能签名看 aipm doctor signing；密钥和登记由命令层准备（core/src/identity.rs）。
// 一次只有一条提示：项目里有别的审批人要不要加你、密钥用不了、准备没做成。签名可以用时不显示：自动准备好了不用告诉人，要改去设置。
import type { DoctorSigning, SigningIdentity } from "../engine/types";

export interface SigningState {
  doctor: DoctorSigning | null;
  /** 最近一次准备的结果 */
  identity: SigningIdentity | null;
  /** 准备没做成的原因 */
  error: string | null;
}

export type SigningButton = "join" | "retry" | "settings";

export interface SigningNotice {
  kind: "needs_you" | "unusable" | "failed";
  tone: "warn" | "danger";
  title: string;
  lines: string[];
  buttons: { id: SigningButton; label: string; primary?: boolean }[];
}

const BLOCKED = "批准、发布这些要你签名的操作现在都做不了。";

export function signingNotice(s: SigningState): SigningNotice | null {
  const { doctor: d, identity: i, error } = s;
  if (!d || !d.enabled || d.ok) return null;
  if (error)
    return {
      kind: "failed",
      tone: "danger",
      title: "签名还没准备好",
      lines: [BLOCKED, error],
      buttons: [{ id: "retry", label: "重试", primary: true }, { id: "settings", label: "选别的密钥" }],
    };
  // 没有准备的结果时（浏览器预览）只看 doctor：有审批人、没有密钥，就是“你不在里面”
  if (i?.registration === "needs_you" || (!i && d.approvers.length > 0 && !d.key))
    return {
      kind: "needs_you",
      tone: "warn",
      title: "你还不是这个项目的审批人",
      lines: [
        `登记了的审批人：${d.approvers.join("、")}。${i?.key_path ? `这台电脑的密钥 ${i.key_path} 不在里面。` : "这台电脑还没有选签名密钥。"}${BLOCKED}`,
        "你就是其中一位的，选他用的那把密钥；不是的，把自己加进去。",
      ],
      buttons: [{ id: "join", label: "把我加为审批人", primary: true }, { id: "settings", label: "选别的密钥" }],
    };
  if (!i && !d.approvers.length) return null; // 正在准备
  return { kind: "unusable", tone: "danger", title: "签名密钥用不了", lines: [BLOCKED, d.problem ?? ""].filter(Boolean), buttons: [{ id: "settings", label: "检查密钥", primary: true }] };
}
