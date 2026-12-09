// 签名能不能用。打开项目时看一次；用不了时先请命令层准备（没有密钥就生成，项目没有审批人就登记；别的情况只说明，等人决定），
// 之后数据每刷新一次就再看一次，好了提示自己消失。可以用之后只在设置变了、操作失败了的时候再看
// （doctor signing 会试签一份不记录的内容，硬件密钥每次都要按一下，不能定时去试）。
import { useCallback, useEffect, useRef, useState } from "react";
import { engineSays, type EngineApi } from "../engine/api";
import type { DoctorSigning } from "../engine/types";
import { setupArgv } from "../model/setup";
import type { SigningState } from "../model/signing";

export interface Signing extends SigningState {
  preparing: boolean;
  /** 人点了“把我加为审批人” */
  join: () => Promise<void>;
  /** 重新准备、重新检查 */
  retry: () => Promise<void>;
  dismiss: () => void;
}

const EMPTY: SigningState = { doctor: null, identity: null, error: null };

/** ready：项目已经接入。version：数据刷新的次数。poke：设置变了、操作失败了就加一。 */
export function useSigning(engine: EngineApi, project: string, ready: boolean, version: number, poke: number, onChanged?: () => void): Signing {
  const [state, setState] = useState<SigningState>(EMPTY);
  const [preparing, setPreparing] = useState(false);
  const busy = useRef(false);
  const seen = useRef<{ ok: boolean; poke: number; problem: string | null } | null>(null);
  const changed = useRef(onChanged);
  changed.current = onChanged;

  const look = useCallback(
    async (join: boolean, force: boolean): Promise<boolean> => {
      if (busy.current) return false;
      busy.current = true;
      try {
        const read = () => engine.run<DoctorSigning>(project, setupArgv.doctorSigning());
        let doctor = await read();
        const before = seen.current;
        seen.current = { ok: doctor.ok, poke: before?.poke ?? 0, problem: doctor.problem };
        if (doctor.ok && !join) {
          setState((s) => ({ ...s, doctor, error: null }));
          return true;
        }
        // 用不了：同一个问题只自动准备一次，别的时候等人点
        if (!join && !force && before && before.problem === doctor.problem) {
          setState((s) => ({ ...s, doctor }));
          return true;
        }
        if (engine.mode === "mock" && !join) {
          setState((s) => ({ ...s, doctor }));
          return true;
        }
        setPreparing(true);
        try {
          const identity = await engine.prepareSigning(project, join);
          doctor = await read();
          seen.current = { ok: doctor.ok, poke: seen.current.poke, problem: doctor.problem };
          setState({ doctor, identity, error: null });
          if (identity.registration === "added" || identity.generated) changed.current?.();
        } catch (e) {
          setState((s) => ({ ...s, doctor, error: engineSays(e) }));
        } finally {
          setPreparing(false);
        }
      } catch {
        // doctor 都运行不了：引擎的错误在页面顶上已经有了
      } finally {
        busy.current = false;
      }
      return true;
    },
    [engine, project],
  );

  useEffect(() => {
    if (!ready) return;
    const s = seen.current;
    if (s?.ok && s.poke === poke) return;
    void look(false, s != null && s.poke !== poke).then((ran) => {
      if (ran && seen.current) seen.current.poke = poke; // 正忙着没看成的，下一次刷新再看
    });
  }, [ready, version, poke, look]);

  return {
    ...state,
    preparing,
    join: async () => void (await look(true, true)),
    retry: async () => void (await look(false, true)),
    dismiss: () => setState((s) => ({ ...s, identity: null, error: null })),
  };
}
