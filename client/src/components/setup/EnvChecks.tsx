// 环境检查（设置页的“这台电脑”）：Git、发布凭据。签名在 MyKey.tsx，隔离自检在 IsolationSwitches.tsx。
import type { InitCheck } from "../../engine/types";
import { gitLine, RELEASE_LINE } from "../../model/setup";
import { SettingRow, Status } from "./parts";

export default function EnvChecks({ check }: { check: InitCheck | null }) {
  const git = gitLine(check);
  return (
    <>
      <SettingRow title="Git" desc={git.detail} control={<Status tone={git.tone}>{git.text}</Status>} />
      <SettingRow title="发布凭据" desc={RELEASE_LINE.detail} control={<Status tone={RELEASE_LINE.tone}>这里查不了</Status>} />
    </>
  );
}
