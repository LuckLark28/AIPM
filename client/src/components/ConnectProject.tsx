// 接入一个项目（docs/design/03-workbench.md 第 2 节；画布 Onboard.dc.html）：选目录 → 识别 Git 仓库和主干 → aipm init →
// 项目配置（主干分支、审批身份和 SSH 公钥、Agent 启动命令、测试命令）→ 环境检查（Git 和签名、隔离自检、发布凭据）→ 安装定时任务。
// 每一步显示引擎的结果，没做成的可以再做一次；做完进入项目。人不用自己在终端里运行 aipm init。
import { useCallback, useEffect, useState } from "react";
import { errorText, type EngineApi } from "../engine/api";
import type { DoctorIsolation } from "../engine/types";
import { useActions } from "../hooks/useActions";
import { useSetupData } from "../hooks/useSetupData";
import { useSigning } from "../hooks/useSigning";
import { configStep, envStep, folderView, gitLine, isolationLine, pendingView, RELEASE_LINE, scheduleTone, setupArgv, signingLine } from "../model/setup";
import ClaudeCommand from "./setup/ClaudeCommand";
import ConfigRows, { MutationRow } from "./setup/ConfigRows";
import EnvChecks from "./setup/EnvChecks";
import IsolationSwitches from "./setup/IsolationSwitches";
import MyKey from "./setup/MyKey";
import SigningNotice from "./SigningNotice";
import { ErrorLine, ResultBox, StepCard } from "./setup/parts";
import Schedule from "./setup/Schedule";

interface Props {
  engine: EngineApi;
  path: string;
  onOpen: (path: string) => void;
  onBack: () => void;
  onPickAnother: () => void;
}

export default function ConnectProject({ engine, path, onOpen, onBack, onPickAnother }: Props) {
  const [initDone, setInitDone] = useState(false);
  const mock = engine.mode === "mock";
  // 浏览器预览里接入不会真的执行：后面几步照样显示存下的样例，让人看得到整个流程
  const [initializedSeen, setInitializedSeen] = useState(false);
  const data = useSetupData(engine, path, initDone || initializedSeen || mock);
  const initialized = initDone || !!data.check?.initialized;
  useEffect(() => {
    if (data.check?.initialized) setInitializedSeen(true);
  }, [data.check?.initialized]);
  const reloadData = data.reload;
  const [changes, setChanges] = useState(0);
  const reload = useCallback(() => {
    reloadData();
    setChanges((n) => n + 1); // 选了密钥、改了审批人：重新看签名能不能用
  }, [reloadData]);
  const refresh = useCallback(async () => reload(), [reload]);
  // 接入之后马上准备签名密钥、登记审批人（core/src/identity.rs）
  const signing = useSigning(engine, path, initialized, 0, changes, reloadData);
  const actions = useActions(engine, path, refresh);
  const [isolation, setIsolation] = useState<DoctorIsolation | null>(null);
  const [opening, setOpening] = useState(false);
  const [openError, setOpenError] = useState<string | null>(null);
  const showLater = initialized || mock;

  async function init() {
    const out = await actions.run("init", "接入", setupArgv.init());
    if (out?.ok) setInitDone(true);
  }

  async function runIsolation() {
    const out = await actions.run("doctor:isolation", "运行隔离自检", setupArgv.doctorIsolation());
    if (out) setIsolation(out.output as DoctorIsolation);
  }

  async function finish() {
    setOpening(true);
    setOpenError(null);
    try {
      onOpen(await engine.openProject(path));
    } catch (e) {
      setOpenError(`进不了项目：${errorText(e)}`);
    } finally {
      setOpening(false);
    }
  }

  const folder = data.check ? folderView(data.check) : null;
  const pending = data.cfg ? pendingView(data.cfg) : null;
  const cfgStep = configStep(data.cfg);
  const env = envStep([gitLine(data.check), signingLine(data.signing, data.key), isolationLine(isolation), RELEASE_LINE]);
  const name = path.split("/").filter(Boolean).pop() ?? path;

  return (
    <div className="picker connect">
      <main>
        <header className="connect-head">
          <div>
            <h1>接入项目</h1>
            <p className="small muted">按下面四步走一遍，就可以开始提需求。</p>
          </div>
          <button className="btn" onClick={onBack}>
            返回
          </button>
        </header>
        {mock && (
          <p className="mock-note">
            浏览器预览（mock 模式）：下面是在一个临时的新仓库里照工作台的写法走一遍接入时存下的引擎输出（src/mock/fixtures/connect-*.json）。接入、改配置、选密钥、装定时任务都不会执行。
          </p>
        )}

        <StepCard title="1. 项目目录" status={data.loading && !data.check ? "正在识别" : initialized ? "已接入" : folder?.status} tone={initialized ? "ok" : folder?.tone}>
          <p>
            <span className="muted">目录：</span>
            {path}
          </p>
          {folder?.repo && (
            <p>
              <span className="muted">仓库：</span>
              {folder.repo}
            </p>
          )}
          {folder?.problems.map((p) => (
            <p key={p} className="tone-danger">
              {p}
            </p>
          ))}
          {folder?.notes.map((n) => (
            <p key={n} className="small muted">
              {n}
            </p>
          ))}
          <ErrorLine text={data.errors.check} />
          {data.check && !initialized && data.check.ok && (
            <p className="small muted">接入会在这个目录里建：{data.check.creates.join("、")}。都不提交，之后由你提交到主干。</p>
          )}
          {data.check?.initialized && !initDone && <p className="small muted">这个目录已经接入过 AIPM。下面可以补上没做完的设置。</p>}
          <ResultBox scope={actions.state("init")} onDismiss={() => actions.dismiss("init")} />
          <div className="row-buttons">
            {data.check && !initialized && data.check.ok && (
              <button className="btn primary" disabled={!!actions.state("init").running} onClick={() => void init()}>
                接入这个目录
              </button>
            )}
            {data.check && !initialized && !data.check.ok && (
              <button className="btn" disabled={data.loading} onClick={() => data.reload()}>
                改好了，重新识别
              </button>
            )}
            <button className="btn" onClick={onPickAnother}>
              换一个目录
            </button>
          </div>
        </StepCard>

        <StepCard title="2. 项目配置" status={showLater ? cfgStep.text : "接入之后填"} tone={showLater ? cfgStep.tone : "muted"}>
          {!showLater ? (
            <p className="small muted">主干分支、审批人和签名密钥、启动 AI 的命令、测试命令。</p>
          ) : (
            <>
              <ErrorLine text={data.errors.cfg} />
              {data.cfg && <ConfigRows cfg={data.cfg} actions={actions} onChanged={reload} keys={["base_branch"]} />}
              <div className="config-row">
                <span className="config-label">审批身份和 SSH 公钥</span>
                <div className="config-value">
                  <SigningNotice signing={signing} onSettings={() => document.getElementById("my-key")?.scrollIntoView({ behavior: "smooth", block: "center" })} />
                  <MyKey engine={engine} cfg={data.cfg} signing={data.signing} keyInfo={data.key} actions={actions} onChanged={reload} connect />
                </div>
              </div>
              {data.cfg && <ConfigRows cfg={data.cfg} actions={actions} onChanged={reload} keys={["agents.command"]} />}
              {data.cfg && <ClaudeCommand engine={engine} cfg={data.cfg} schedule={data.schedule} actions={actions} onChanged={reload} />}
              {data.cfg && <ConfigRows cfg={data.cfg} actions={actions} onChanged={reload} keys={["commands.test", "commands.test_report"]} />}
              {data.cfg && <MutationRow cfg={data.cfg} actions={actions} onChanged={reload} />}
              {pending && <p className="small tone-warn">{pending.text}</p>}
            </>
          )}
        </StepCard>

        <StepCard title="3. 环境检查" status={showLater ? env.text : "接入之后检查"} tone={showLater ? env.tone : "muted"}>
          {showLater ? (
            <>
              {data.cfg && (
                <div className="config-row">
                  <span className="config-label">隔离</span>
                  <div className="config-value">
                    <IsolationSwitches cfg={data.cfg} actions={actions} onChanged={reload} />
                  </div>
                </div>
              )}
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
            </>
          ) : (
            <p className="small muted">Git 和签名、隔离的设置和自检、发布凭据。</p>
          )}
        </StepCard>

        <StepCard title="4. 定时任务" status={showLater ? data.schedule?.text ?? "…" : "接入之后安装"} tone={showLater ? scheduleTone(data.schedule) : "muted"}>
          {showLater ? (
            <Schedule engine={engine} project={path} status={data.schedule} error={data.errors.schedule} onChanged={reload} />
          ) : (
            <p className="small muted">AI 靠一个每分钟运行一次的定时任务往前走。装好以后，关掉这个应用 AI 也照常干活。</p>
          )}
        </StepCard>

        <ErrorLine text={openError} />
        <div className="row-buttons">
          <button className="btn primary" disabled={!initialized || opening} onClick={() => void finish()} title={initialized ? undefined : "先接入这个目录"}>
            完成，进入 {name}
          </button>
        </div>
        {initialized && (cfgStep.tone !== "ok" || data.schedule?.state !== "installed") && (
          <p className="small muted">没做完的几步也可以先进入项目，之后在左下角的“设置”里补上。</p>
        )}
      </main>
    </div>
  );
}
