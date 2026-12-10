// Claude 登录令牌（claude setup-token 的长期令牌）：macOS 上 AI 会话在引擎的隔离里刷新不了钥匙串里的登录（docs/design/isolation.md），
// 要给引擎一个不用刷新的令牌。令牌存进钥匙串（命令层 core/src/keychain.rs），不写进任何文件；aipm.yaml 的 agents.env 只列它的名字
// （aipm config env add）。两样都有，会话才拿得到。存进去之后界面上不再出现它：命令层没有把它交回来的命令。
import { useEffect, useState } from "react";
import { EngineFailure, errorText, type EngineApi } from "../../engine/api";
import type { ClaudeTokenStatus, ConfigGet, ScheduleStatus } from "../../engine/types";
import type { Actions } from "../../hooks/useActions";
import { claudeTokenArgv, claudeTokenView, looksLikeToken, TOKEN_SHAPE } from "../../model/setup";
import { Confirm, ErrorLine, ResultBox, SettingRow, Status } from "./parts";
import SetupToken from "./SetupToken";

const SCOPE = "config:agents.env";

interface Props {
  engine: EngineApi;
  cfg: ConfigGet;
  schedule: ScheduleStatus | null;
  actions: Actions;
  onChanged: () => void;
  /** 得到令牌的命令（找到 claude 的位置之后才有） */
  command: string | null;
}

export default function ClaudeToken({ engine, cfg, command, schedule, actions, onChanged }: Props) {
  const [status, setStatus] = useState<ClaudeTokenStatus | null>(null);
  const [open, setOpen] = useState(false);
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [removing, setRemoving] = useState(false);
  const [message, setMessage] = useState<{ tone: "ok" | "warn" | "danger"; text: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const state = actions.state(SCOPE);

  useEffect(() => {
    let alive = true;
    engine.claudeTokenStatus().then(
      (s) => alive && setStatus(s),
      (e) => alive && setError(errorText(e)),
    );
    return () => {
      alive = false;
    };
  }, [engine]);

  async function run(label: string, done: string, f: () => Promise<ClaudeTokenStatus>) {
    setBusy(label);
    setMessage(null);
    try {
      setStatus(await f());
      setMessage({ tone: "ok", text: done });
    } catch (e) {
      const mock = e instanceof EngineFailure && e.error.kind === "mock";
      setMessage({ tone: mock ? "warn" : "danger", text: mock ? e.message : `${label}没有做成：${errorText(e)}` });
    } finally {
      setBusy(null);
      onChanged();
    }
  }

  function save() {
    const value = token;
    setToken(""); // 不论成没成，输入框里都不留着它
    void run("存进钥匙串", "已存进钥匙串", () => engine.claudeTokenSave(value));
  }

  async function env(op: "add" | "remove") {
    await actions.run(SCOPE, op === "add" ? "加进 agents.env" : "从 agents.env 去掉", claudeTokenArgv[op]());
    onChanged();
  }

  const v = claudeTokenView(status, cfg, schedule);
  return (
    <>
    <SettingRow
      title="Claude 登录令牌"
      desc="macOS 上 AI 会话在隔离里刷新不了钥匙串里的 Claude 登录，要给它一个长期令牌。只存在钥匙串里，不写进任何文件，这台电脑上的项目都用它"
      warn={v.stored.detail}
      control={
        <>
          <Status tone={v.stored.tone}>{v.stored.text}</Status>
          {status?.supported && (
            <button className="btn" aria-expanded={open} onClick={() => (setOpen(!open), setToken(""))}>
              {open ? "收起" : status.stored ? "修改…" : "添加…"}
            </button>
          )}
        </>
      }
    >
      <ErrorLine text={error} />
      {status?.supported && open && (
        <div className="approver-editor">
          <p className="small muted">运行这条命令，把它给出的令牌粘贴到下面：</p>
          {command && <SetupToken engine={engine} command={command} />}
          <form
            className="key-picker"
            onSubmit={(e) => {
              e.preventDefault();
              if (looksLikeToken(token) && !busy) save();
            }}
          >
            <input
              className="text-input"
              type="password"
              autoComplete="off"
              spellCheck={false}
              value={token}
              placeholder={status.stored ? "粘贴新的令牌，换掉现在这个" : "粘贴令牌"}
              aria-label="Claude 登录令牌"
              onChange={(e) => setToken(e.target.value)}
            />
            <button className="btn" type="submit" disabled={!looksLikeToken(token) || !!busy}>
              存进钥匙串
            </button>
            {status.stored && (
              <button className="btn" type="button" disabled={!!busy} onClick={() => setRemoving(true)}>
                删掉…
              </button>
            )}
          </form>
          {token.trim() !== "" && !looksLikeToken(token) && (
            <p className="small tone-warn">{TOKEN_SHAPE}</p>
          )}
        </div>
      )}
      {busy && (
        <p className="small muted" role="status">
          正在{busy}……
        </p>
      )}
      {message && (
        <div className={`result ${message.tone}`} role="status">
          {message.text}
        </div>
      )}
      {v.schedule && <p className="small tone-warn">{v.schedule}</p>}
    </SettingRow>
    <SettingRow
      title="把令牌交给 AI 会话"
      desc={v.env.tone === "ok" ? v.env.text : v.env.detail}
      warn={v.env.tone === "ok" ? v.env.detail : v.env.text}
      control={
        v.canAdd ? (
          <button className="btn" disabled={!!state.running} onClick={() => void env("add")}>
            加进 agents.env
          </button>
        ) : v.canRemove ? (
          <button className="btn" disabled={!!state.running} onClick={() => void env("remove")}>
            从 agents.env 去掉
          </button>
        ) : null
      }
    >
      <ResultBox scope={state} onDismiss={() => actions.dismiss(SCOPE)} />
    </SettingRow>
      {removing && (
        <Confirm
          title="删掉钥匙串里的 Claude 登录令牌？"
          lines={["这台电脑上所有项目的定时任务和讨论都用它。删掉之后，隔离里的 AI 会话可能登录不了。", "只删钥匙串里的这一份，令牌本身没有作废。要再用，得重新粘贴一次。"]}
          confirm="删掉"
          danger
          busy={!!busy}
          onCancel={() => setRemoving(false)}
          onConfirm={() => {
            setRemoving(false);
            void run("从钥匙串删掉", "已从钥匙串删掉", () => engine.claudeTokenDelete());
          }}
        />
      )}
    </>
  );
}
