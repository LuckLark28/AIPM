// 接入项目和设置页的数据：这个目录能不能接入（aipm init --check）、项目配置（aipm config get）、签名自检（aipm doctor signing）、
// 现在用哪把签名密钥（客户端自己的设置）、定时任务装没装（命令层向系统查询）。都是只读的；隔离自检会写缓存，按钮点了才运行。
import { useCallback, useEffect, useState } from "react";
import { engineSays, type EngineApi } from "../engine/api";
import type { ConfigGet, DoctorSigning, InitCheck, ScheduleStatus, SigningKeyInfo } from "../engine/types";
import { setupArgv } from "../model/setup";

export interface SetupData {
  check: InitCheck | null;
  cfg: ConfigGet | null;
  signing: DoctorSigning | null;
  key: SigningKeyInfo | null;
  schedule: ScheduleStatus | null;
  /** 每一样读不了时的原因 */
  errors: Partial<Record<"check" | "cfg" | "signing" | "key" | "schedule", string>>;
  loading: boolean;
}

const EMPTY: SetupData = { check: null, cfg: null, signing: null, key: null, schedule: null, errors: {}, loading: true };

/** initialized：已经接入了（不然 config get、doctor signing、定时任务都没有意义）。version 变了（项目里的文件变了）重新读。 */
export function useSetupData(engine: EngineApi, project: string, initialized: boolean, version = 0): SetupData & { reload: () => void } {
  const [data, setData] = useState<SetupData>(EMPTY);
  const [nonce, setNonce] = useState(0);
  const reload = useCallback(() => setNonce((n) => n + 1), []);

  useEffect(() => {
    let alive = true;
    setData((d) => ({ ...d, loading: true }));
    const skip = Promise.resolve(null);
    const jobs = [
      engine.run<InitCheck>(project, setupArgv.initCheck()),
      initialized ? engine.run<ConfigGet>(project, setupArgv.configGet()) : skip,
      initialized ? engine.run<DoctorSigning>(project, setupArgv.doctorSigning()) : skip,
      engine.signingKey(),
      initialized ? engine.scheduleStatus(project) : skip,
    ] as const;
    void Promise.allSettled(jobs).then(([check, cfg, signing, key, schedule]) => {
      if (!alive) return;
      const errors: SetupData["errors"] = {};
      const take = <T,>(name: keyof SetupData["errors"], r: PromiseSettledResult<T>): T | null => {
        if (r.status === "fulfilled") return r.value;
        errors[name] = engineSays(r.reason);
        return null;
      };
      setData({
        check: take("check", check),
        cfg: take("cfg", cfg),
        signing: take("signing", signing),
        key: take("key", key),
        schedule: take("schedule", schedule),
        errors,
        loading: false,
      });
    });
    return () => {
      alive = false;
    };
  }, [engine, project, initialized, version, nonce]);

  return { ...data, reload };
}
