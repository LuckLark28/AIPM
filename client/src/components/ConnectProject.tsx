// 打开项目时停下来的两种情况（docs/design/03-workbench.md 第 2 节）：这个目录接入不了，或者还没有 Claude 登录令牌。
// 别的都自动做（命令层 core/src/connect.rs）。令牌存进钥匙串之后界面上不再出现它。
import { useEffect, useState } from "react";
import { fusedTitleBar } from "../platform";
import { errorText, type EngineApi } from "../engine/api";
import type { ClaudeInfo, ConnectStop } from "../engine/types";
import { looksLikeToken, TOKEN_SHAPE } from "../model/setup";
import { ErrorLine } from "./setup/parts";
import SetupToken from "./setup/SetupToken";

interface Props {
  engine: EngineApi;
  path: string;
  stop: ConnectStop;
  /** 再打开一次（做好的不会重做）。skipToken：没有令牌也先进主窗口 */
  onOpen: (path: string, skipToken?: boolean) => Promise<void>;
  onBack: () => void;
}

export default function ConnectProject({ engine, path, stop, onOpen, onBack }: Props) {
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function run(label: string, f: () => Promise<void>) {
    setBusy(label);
    setError(null);
    try {
      await f();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  }
  const open = (label: string, to = path, skipToken = false) => void run(label, () => onOpen(to, skipToken));

  const name = path.split("/").filter(Boolean).pop() ?? path;
  const title = stop.at === "token" ? "还差一样：Claude 登录令牌" : stop.at === "claude" ? "没有找到 Claude" : `还打不开 ${name}`;
  return (
    <div className="picker">
      {fusedTitleBar && <div className="drag-strip" data-tauri-drag-region />}
      <main>
        <header className="connect-head">
          <div>
            <h1>{title}</h1>
            <p className="small muted">{path}</p>
          </div>
          <button className="btn" onClick={onBack}>
            返回
          </button>
        </header>
        {stop.at === "token" && (
          <TokenForm engine={engine} busy={!!busy} onToken={(token) => void run("准备项目", () => engine.claudeTokenSave(token).then(() => onOpen(path)))} />
        )}
        {stop.at === "claude" && (
          <section className="connect-card">
            <p>AI 用 Claude 干活，这台电脑上没有找到它。先装好 Claude Code 或 Claude 桌面应用。</p>
            <div className="row-buttons">
              <button className="btn primary" disabled={!!busy} onClick={() => open("找 Claude")}>
                装好了，重新找
              </button>
              <button className="btn" disabled={!!busy} onClick={() => open("准备项目", path, true)}>
                装在别处，进去自己填
              </button>
            </div>
            <p className="small muted">自己填的话：进去之后在“设置”的“启动 AI 的命令”里填 claude 的位置。进去就会接入这个项目。</p>
            <ScheduleNote />
          </section>
        )}
        {(stop.at === "folder" || stop.at === "config") && (
          <section className="connect-card">
            {stop.problem.split("\n").map((p, i) => (
              <p key={i}>{p}</p>
            ))}
            <div className="row-buttons">
              {stop.use_instead && (
                <button className="btn primary" disabled={!!busy} onClick={() => open("打开项目", stop.use_instead!)}>
                  改用 {stop.use_instead}
                </button>
              )}
              <button className={stop.use_instead ? "btn" : "btn primary"} disabled={!!busy} onClick={() => open("识别")}>
                改好了，重新识别
              </button>
            </div>
          </section>
        )}
        {busy && (
          <p className="small muted" role="status">
            正在{busy}……
          </p>
        )}
        <ErrorLine text={error} />
      </main>
    </div>
  );
}

const ScheduleNote = () => <p className="small muted">继续之后，会在这台电脑上装一个每分钟运行一次的定时任务，AI 靠它干活。设置里可以移除。</p>;

function TokenForm({ engine, busy, onToken }: { engine: EngineApi; busy: boolean; onToken: (token: string) => void }) {
  const [info, setInfo] = useState<ClaudeInfo | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [token, setToken] = useState("");

  useEffect(() => {
    engine.claudeInfo().then(setInfo, (e) => setProblem(errorText(e)));
    engine.claudeTokenStatus().then((s) => setProblem((p) => p ?? s.problem), () => undefined);
  }, [engine]);

  return (
    <section className="connect-card">
      <p>AI 在后台替你干活，要用你的 Claude 账号登录。只要这一次，这台电脑上的项目都用它；它只存在系统的钥匙串里。</p>
      <p>
        <b>1.</b> 运行下面这条命令，在浏览器里登录：
      </p>
      {info && <SetupToken engine={engine} command={info.setup_token} />}
      <p>
        <b>2.</b> 把它最后给出的那一串粘贴到这里：
      </p>
      <form
        className="key-picker"
        onSubmit={(e) => {
          e.preventDefault();
          if (!looksLikeToken(token) || busy) return;
          setToken(""); // 不论成没成，输入框里都不留着它
          onToken(token);
        }}
      >
        <input
          className="text-input"
          type="password"
          autoComplete="off"
          spellCheck={false}
          autoFocus
          value={token}
          placeholder="粘贴令牌"
          aria-label="Claude 登录令牌"
          onChange={(e) => setToken(e.target.value)}
        />
        <button className="btn primary" type="submit" disabled={!looksLikeToken(token) || busy}>
          继续
        </button>
      </form>
      {token.trim() !== "" && !looksLikeToken(token) && <p className="small tone-warn">{TOKEN_SHAPE}</p>}
      {problem && <p className="small tone-warn">{problem}</p>}
      <ScheduleNote />
    </section>
  );
}
