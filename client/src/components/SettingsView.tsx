// 设置（画布 Settings.dc.html；docs/design/03-workbench.md 9.12）：中栏的一个标签页。
// 项目配置（主干分支、测试命令、Agent 启动命令）和审批人用 aipm config 读写，文件里改了、主干上还不是这样的写明“还没提交到主干”；
// 这台电脑：定时任务（装没装、安装、移除）、签名密钥（客户端自己的设置，只存路径）、环境检查（Git、签名、隔离自检、发布凭据）。
// 系统健康、系统通知还没做。
import { useCallback, useEffect, useRef, useState } from "react";
import type { EngineApi } from "../engine/api";
import type { DoctorIsolation, SigningIdentity } from "../engine/types";
import { useActions } from "../hooks/useActions";
import { useSetupData } from "../hooks/useSetupData";
import { pendingView, setupArgv } from "../model/setup";
import Approvers from "./setup/Approvers";
import ClaudeCommand from "./setup/ClaudeCommand";
import ConfigRows, { MutationRow } from "./setup/ConfigRows";
import EnvChecks from "./setup/EnvChecks";
import IsolationSwitches from "./setup/IsolationSwitches";
import MyKey from "./setup/MyKey";
import { ErrorLine } from "./setup/parts";
import Schedule from "./setup/Schedule";

interface Props {
  engine: EngineApi;
  project: string;
  projectName: string;
  version: number;
  /** 工作台这次自动准备的签名身份 */
  identity: SigningIdentity | null;
  /** 设置改了：主窗口重新看签名能不能用 */
  onChanged: () => void;
}

export default function SettingsView({ engine, project, projectName, version, identity, onChanged }: Props) {
  const data = useSetupData(engine, project, true, version);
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

      <section className="settings-section">
        <h2>隔离</h2>
        <p className="small muted">AI 写的代码一旦被执行（测试、检查、会话里的命令）就以你的身份运行。隔离挡住它读私钥和凭据、写工作区之外的地方。</p>
        {data.cfg && (
          <IsolationSwitches
            cfg={data.cfg}
            actions={actions}
            onChanged={reload}
            isolation={isolation}
            showSelftest
            onSelftest={() => void runIsolation()}
            selftestRunning={actions.state("doctor:isolation").running != null}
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
            <EnvChecks
              check={data.check}
              signing={data.signing}
              keyInfo={data.key}
              isolation={isolation}
              isolationScope={actions.state("doctor:isolation")}
              onIsolation={() => void runIsolation()}
              onDismissIsolation={() => actions.dismiss("doctor:isolation")}
              onRecheck={reload}
            />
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
