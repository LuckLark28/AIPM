// 设置（画布 Settings.dc.html；docs/design/03-workbench.md 9.12）：中栏的一个标签页。
// 项目配置（主干分支、测试命令、Agent 启动命令）和审批人用 aipm config 读写，文件里改了、主干上还不是这样的写明“还没提交到主干”；
// 项目初始化最近一次的结果、重新了解项目；隔离的开关和自检。
// 这台电脑：定时任务（装没装、安装、移除）、签名密钥（客户端自己的设置，只存路径）、环境检查（Git、签名、发布凭据）。
// 一项一行：左边标题和说明，右边开关、下拉或按钮（setup/parts.tsx 的 SettingRow）。系统通知还没做，写明。
import { useCallback, useEffect, useRef, useState } from "react";
import { engineSays, type EngineApi } from "../engine/api";
import type { ClaudeInfo, DoctorIsolation, OnboardShow, SigningIdentity } from "../engine/types";
import { useActions, type Actions } from "../hooks/useActions";
import { useSetupData } from "../hooks/useSetupData";
import { lastRun, onboardArgv, resultText } from "../model/onboard";
import { pendingView, setupArgv } from "../model/setup";
import { clock } from "../model/time";
import Approvers from "./setup/Approvers";
import ClaudeCommand from "./setup/ClaudeCommand";
import ClaudeToken from "./setup/ClaudeToken";
import ConfigRows, { MutationRow } from "./setup/ConfigRows";
import EnvChecks from "./setup/EnvChecks";
import IsolationSwitches from "./setup/IsolationSwitches";
import MyKey from "./setup/MyKey";
import { CheckRow, ErrorLine, ResultBox, SettingRow } from "./setup/parts";
import Schedule from "./setup/Schedule";

interface Props {
  engine: EngineApi;
  project: string;
  projectName: string;
  version: number;
  /** 工作台这次自动准备的签名身份 */
  identity: SigningIdentity | null;
  onboard: OnboardShow | null;
  /** 设置改了：主窗口重新看签名能不能用 */
  onChanged: () => void;
}

export default function SettingsView({ engine, project, projectName, version, identity, onboard, onChanged }: Props) {
  const data = useSetupData(engine, project, version);
  const reloadOwn = data.reload;
  const tell = useRef(onChanged);
  tell.current = onChanged;
  const reload = useCallback(() => {
    reloadOwn();
    tell.current();
  }, [reloadOwn]);
  // 主窗口刚自动准备好密钥：这里跟着重新读
  useEffect(() => {
    if (identity) reloadOwn();
  }, [identity, reloadOwn]);
  const refresh = useCallback(async () => reload(), [reload]);
  const actions = useActions(engine, project, refresh);
  const [isolation, setIsolation] = useState<DoctorIsolation | null>(null);
  const [myPub, setMyPub] = useState<string | null>(null);
  const [engineCmd, setEngineCmd] = useState("");
  const [claude, setClaude] = useState<ClaudeInfo | null>(null);
  const [claudeError, setClaudeError] = useState<string | null>(null);
  useEffect(() => {
    engine.claudeInfo().then(setClaude, (e) => setClaudeError(engineSays(e)));
  }, [engine]);

  // 现在签名用的那把密钥的公钥：审批人名单里标出“这台电脑的密钥”
  const keyPath = data.key?.path ?? null;
  useEffect(() => {
    setMyPub(null);
    if (keyPath) engine.inspectKey(keyPath).then((k) => setMyPub(k.public_key), () => undefined);
  }, [engine, keyPath]);
  useEffect(() => {
    void engine.engineCommand().then(setEngineCmd, () => undefined);
  }, [engine]);

  async function runIsolation() {
    const out = await actions.run("doctor:isolation", "运行隔离自检", setupArgv.doctorIsolation());
    if (out) setIsolation(out.output as DoctorIsolation);
  }

  const pending = data.cfg ? pendingView(data.cfg) : null;
  return (
    <div className="page-body">
      <div className="settings">
        <header>
          <h1>设置</h1>
          <p className="muted">{projectName} 的项目配置（写在 aipm.yaml），和这台电脑上的设置</p>
        </header>
        <ErrorLine text={data.errors.cfg} />

        <section aria-label="项目">
          <h2>项目</h2>
          {pending && <SettingRow title={pending.title} warn={pending.text} />}
          {data.cfg ? (
            <>
              <ConfigRows cfg={data.cfg} actions={actions} onChanged={reload} keys={["base_branch", "commands.test", "commands.test_report"]} />
              <MutationRow cfg={data.cfg} actions={actions} onChanged={reload} />
              <ConfigRows cfg={data.cfg} actions={actions} onChanged={reload} keys={["agents.command"]} />
              <ClaudeCommand engine={engine} cfg={data.cfg} actions={actions} onChanged={reload} info={claude} setInfo={setClaude} error={claudeError} setError={setClaudeError} />
            </>
          ) : (
            !data.errors.cfg && <p className="muted">正在读取……</p>
          )}
          {onboard && <LastOnboard show={onboard} actions={actions} />}
        </section>

        <section aria-label="隔离">
          <h2>隔离</h2>
          <p className="small muted">AI 写的代码一旦被执行（测试、检查、会话里的命令）就以你的身份运行。隔离挡住它读私钥和凭据、写工作区之外的地方。</p>
          {data.cfg && (
            <IsolationSwitches
              cfg={data.cfg}
              actions={actions}
              onChanged={reload}
              isolation={isolation}
              auto={onboard?.isolation ?? null}
              selftest={actions.state("doctor:isolation")}
              onSelftest={() => void runIsolation()}
              onDismissSelftest={() => actions.dismiss("doctor:isolation")}
            />
          )}
        </section>

        <section aria-label="审批人">
          <h2>审批人</h2>
          {data.cfg && <Approvers cfg={data.cfg} myKey={myPub} actions={actions} />}
        </section>

        <section aria-label="这台电脑">
          <h2>这台电脑</h2>
          <Schedule engine={engine} project={project} status={data.schedule} error={data.errors.schedule} onChanged={reload} />
          <SettingRow title="有事等你处理时通知" desc="事项进入“等你处理”时发系统通知，由定时任务发" control={<span className="tag plain">还没做</span>} />
          <MyKey engine={engine} cfg={data.cfg} signing={data.signing} keyInfo={data.key} actions={actions} onChanged={reload} onRecheck={reload} />
          {data.cfg && <ClaudeToken engine={engine} cfg={data.cfg} command={claude?.setup_token ?? null} schedule={data.schedule} actions={actions} onChanged={reload} />}
          <EnvChecks check={data.check} />
          <SettingRow
            title="引擎"
            desc="还没有打包进客户端：用环境变量 AIPM_WORKBENCH_ENGINE 指定，没设时用这个仓库里的。定时任务运行的也是这一条"
            control={<code title={engineCmd}>{engineCmd || "…"}</code>}
          />
        </section>
      </div>
    </div>
  );
}

const AGAIN = "onboard:again";

/** 项目初始化：最近一次的结果，和“重新了解项目”。 */
function LastOnboard({ show, actions }: { show: OnboardShow; actions: Actions }) {
  const now = lastRun(show);
  const said = show.state === "blocked" ? { lines: [], more: show.problem } : show.state === "done" ? resultText(show) : { lines: [], more: null };
  const state = actions.state(AGAIN);
  const live = show.state === "queued" || show.state === "running";
  return (
    <SettingRow
      title="项目初始化"
      desc="AI 读一遍项目，找出怎么运行它的测试、源码和测试各在哪里。引擎核对过，能用才写进配置；你改过的不动"
      control={
        <button className="btn" disabled={live || !!state.running} onClick={() => void actions.run(AGAIN, "重新了解项目", onboardArgv.again())} title="启动一次 AI 会话，会花一点额度">
          {show.state === "none" ? "让 AI 了解项目" : "重新了解"}
        </button>
      }
    >
      <CheckRow tone={now.tone} text={now.text} detail={show.finished_at ? clock(show.finished_at) : null}>
        {said.lines.map((l, i) => (
          <span key={i} className="small">
            {l}
          </span>
        ))}
      </CheckRow>
      {said.more && (
        <details>
          <summary className="small">{show.state === "blocked" ? "看原因" : "看全部"}</summary>
          <pre className="plist">{said.more}</pre>
        </details>
      )}
      <ResultBox scope={state} onDismiss={() => actions.dismiss(AGAIN)} />
    </SettingRow>
  );
}
