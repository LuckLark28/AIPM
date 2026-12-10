// 设置（画布 Settings.dc.html；docs/design/03-workbench.md 9.12）：中栏的一个标签页。
// 项目配置（主干分支、测试命令、Agent 启动命令）和审批人用 aipm config 读写，文件里改了、主干上还不是这样的写明“还没提交到主干”；
// 项目初始化最近一次的结果、重新了解项目；隔离的开关和自检。
// 这台电脑：定时任务（装没装、安装、移除）、签名密钥（客户端自己的设置，只存路径）、环境检查（Git、签名、发布凭据）。
// 系统健康、系统通知还没做。
import { useCallback, useEffect, useRef, useState } from "react";
import type { EngineApi } from "../engine/api";
import type { DoctorIsolation, OnboardShow, SigningIdentity } from "../engine/types";
import { useActions, type Actions } from "../hooks/useActions";
import { useSetupData } from "../hooks/useSetupData";
import { lastRun, onboardArgv, resultText } from "../model/onboard";
import { pendingView, setupArgv } from "../model/setup";
import { clock } from "../model/time";
import Approvers from "./setup/Approvers";
import ClaudeCommand from "./setup/ClaudeCommand";
import ConfigRows, { MutationRow } from "./setup/ConfigRows";
import EnvChecks from "./setup/EnvChecks";
import IsolationSwitches from "./setup/IsolationSwitches";
import MyKey from "./setup/MyKey";
import { CheckRow, ErrorLine, ResultBox } from "./setup/parts";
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
    <div className="settings">
      <header className="page-head">
        <h1>设置</h1>
        <p className="small muted">{projectName} · 项目配置写在 aipm.yaml；本机的设置只在这台电脑上</p>
      </header>
      {pending && (
        <section className="card" aria-label="现在要你做的事">
          <h2>{pending.title}</h2>
          <p className="small">{pending.text}</p>
        </section>
      )}
      <ErrorLine text={data.errors.cfg} />

      <section className="settings-section">
        <h2>项目配置</h2>
        {data.cfg ? (
          <>
            <ConfigRows cfg={data.cfg} actions={actions} onChanged={reload} keys={["base_branch", "commands.test", "commands.test_report", "agents.command"]} />
            <MutationRow cfg={data.cfg} actions={actions} onChanged={reload} />
            <ClaudeCommand engine={engine} cfg={data.cfg} schedule={data.schedule} actions={actions} onChanged={reload} />
          </>
        ) : (
          !data.errors.cfg && <p className="muted">正在读取……</p>
        )}
      </section>

      {onboard && <LastOnboard show={onboard} actions={actions} />}

      <section className="settings-section">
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

      <section className="settings-section">
        <h2>审批人</h2>
        {data.cfg && <Approvers cfg={data.cfg} myKey={myPub} actions={actions} />}
      </section>

      <section className="settings-section">
        <h2>这台电脑</h2>
        <div className="machine-cards">
          <div className="machine-card">
            <h3>定时任务</h3>
            <Schedule engine={engine} project={project} status={data.schedule} error={data.errors.schedule} onChanged={reload} />
          </div>
          <div className="machine-card">
            <h3>签名密钥</h3>
            <MyKey engine={engine} cfg={data.cfg} signing={data.signing} keyInfo={data.key} actions={actions} onChanged={reload} />
          </div>
          <div className="machine-card">
            <h3>环境检查</h3>
            <EnvChecks check={data.check} signing={data.signing} keyInfo={data.key} onRecheck={reload} />
          </div>
          <div className="machine-card">
            <h3>系统通知</h3>
            <p className="small muted">事项进入“等你处理”时发系统通知，由定时任务发。这个功能还没做。</p>
          </div>
          <div className="machine-card">
            <h3>引擎</h3>
            <p className="small">
              <code>{engineCmd || "…"}</code>
            </p>
            <p className="small muted">引擎还没有打包进客户端：用环境变量 AIPM_WORKBENCH_ENGINE 指定，没设时用这个仓库里的。定时任务运行的也是这一条。</p>
          </div>
        </div>
      </section>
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
    <section className="settings-section">
      <h2>项目初始化</h2>
      <p className="small muted">AI 读一遍项目，找出怎么运行它的测试、源码和测试各在哪里。引擎核对过，能用才写进配置；你改过的不动。</p>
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
      <div className="row-buttons">
        <button className="btn" disabled={live || !!state.running} onClick={() => void actions.run(AGAIN, "重新了解项目", onboardArgv.again())} title="启动一次 AI 会话，会花一点额度">
          {show.state === "none" ? "让 AI 了解项目" : "重新了解项目"}
        </button>
      </div>
    </section>
  );
}
