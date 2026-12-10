// 环境检查（设置页的“这台电脑”）：Git、签名、发布凭据。隔离自检在“隔离”那一节（IsolationSwitches.tsx）。
import type { DoctorSigning, InitCheck, SigningKeyInfo } from "../../engine/types";
import { gitLine, RELEASE_LINE, signingLine } from "../../model/setup";
import { CheckRow } from "./parts";

export default function EnvChecks({ check, signing, keyInfo, onRecheck }: { check: InitCheck | null; signing: DoctorSigning | null; keyInfo: SigningKeyInfo | null; onRecheck: () => void }) {
  return (
    <div className="env-checks">
      {[gitLine(check), signingLine(signing, keyInfo), RELEASE_LINE].map((l) => (
        <CheckRow key={l.text} tone={l.tone} text={l.text} detail={l.detail} />
      ))}
      <div className="row-buttons">
        <button className="btn" onClick={onRecheck}>
          重新检查签名
        </button>
      </div>
    </div>
  );
}
