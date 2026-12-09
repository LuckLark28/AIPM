// 环境检查（接入项目的第 3 步；设置页的“这台电脑”）：Git、签名、AI 会话的隔离自检、发布凭据。
// 隔离自检真的在隔离里试一遍（aipm doctor isolation，几秒到一分钟，结果写进项目的 .aipm/ 缓存），所以要点了才运行。
import type { DoctorIsolation, DoctorSigning, InitCheck, SigningKeyInfo } from "../../engine/types";
import type { ScopeState } from "../../hooks/useActions";
import { gitLine, isolationLine, RELEASE_LINE, signingLine } from "../../model/setup";
import { CheckRow, ResultBox } from "./parts";

interface Props {
  check: InitCheck | null;
  signing: DoctorSigning | null;
  keyInfo: SigningKeyInfo | null;
  isolation: DoctorIsolation | null;
  isolationScope: ScopeState;
  onIsolation: () => void;
  onDismissIsolation: () => void;
  onRecheck: () => void;
}

export default function EnvChecks({ check, signing, keyInfo, isolation, isolationScope, onIsolation, onDismissIsolation, onRecheck }: Props) {
  const git = gitLine(check);
  const sign = signingLine(signing, keyInfo);
  const iso = isolationLine(isolation);
  const running = isolationScope.running != null;
  return (
    <div className="env-checks">
      <CheckRow tone={git.tone} text={git.text} detail={git.detail} />
      <CheckRow tone={sign.tone} text={sign.text} detail={sign.detail} />
      <CheckRow tone={iso.tone} text={iso.text} detail={iso.detail}>
        {iso.lines.length > 0 && (
          <ul className="small iso-lines">
            {iso.lines.map((l) => (
              <li key={l}>{l}</li>
            ))}
          </ul>
        )}
      </CheckRow>
      <CheckRow tone={RELEASE_LINE.tone} text={RELEASE_LINE.text} detail={RELEASE_LINE.detail} />
      {running ? (
        <p className="small muted" role="status">正在运行隔离自检……（真的在隔离里试一遍，可能要一分钟）</p>
      ) : (
        isolationScope.result?.tone === "danger" && <ResultBox scope={isolationScope} onDismiss={onDismissIsolation} />
      )}
      {isolationScope.result?.tone === "warn" && !isolation && <ResultBox scope={isolationScope} onDismiss={onDismissIsolation} />}
      <div className="row-buttons">
        <button className="btn" disabled={running} onClick={onIsolation}>
          {isolation ? "重新运行隔离自检" : "运行隔离自检"}
        </button>
        <button className="btn" disabled={running} onClick={onRecheck}>
          重新检查签名
        </button>
      </div>
    </div>
  );
}
