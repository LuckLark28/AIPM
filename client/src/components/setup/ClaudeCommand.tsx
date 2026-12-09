// 启动 AI 的命令（aipm.yaml 的 agents.command）：给一条现成的 Claude Code 命令（命令层 core/src/claude.rs 找 claude、拼命令），
// 点“用这条命令”就写进项目（aipm config set agents.command）。PATH 上没有 claude、用 Claude 桌面应用自带的那一份时，
// 命令里写工作台的启动脚本（每次运行时现找版本号最大的那一份），先写好脚本再改配置。
import { useEffect, useState } from "react";
import { engineSays, type EngineApi } from "../../engine/api";
import type { ClaudeInfo, ConfigGet } from "../../engine/types";
import type { Actions } from "../../hooks/useActions";
import { setupArgv } from "../../model/setup";
import { ResultBox } from "./parts";

const SCOPE = "config:agents.command:suggested";

export default function ClaudeCommand({ engine, cfg, actions, onChanged }: { engine: EngineApi; cfg: ConfigGet; actions: Actions; onChanged: () => void }) {
  const [info, setInfo] = useState<ClaudeInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const state = actions.state(SCOPE);
  useEffect(() => {
    engine.claudeInfo().then(setInfo, (e) => setError(engineSays(e)));
  }, [engine]);

  if (error) return <p className="small check-bad">找不到 claude：{error}</p>;
  if (!info) return <p className="small muted">正在找 claude……</p>;
  const current = cfg.items["agents.command"].value ?? "";
  const same = info.command != null && current.trim() === info.command;

  async function use() {
    if (!info?.command) return;
    try {
      const ready = await engine.claudePrepare();
      setInfo(ready);
      const args = setupArgv.configSet("agents.command", ready.command ?? "");
      if (args) await actions.run(SCOPE, "用这条命令", args);
    } catch (e) {
      setError(engineSays(e));
    }
    onChanged();
  }

  return (
    <div className="claude-command">
      <p className="small">
        <strong>推荐的命令</strong>　{info.note}
      </p>
      {info.command && (
        <>
          <pre className="command-text">
            <code>{info.command}</code>
          </pre>
          <p className="small muted">
            照 aipm.yaml 模板里的写法：引擎的 hook 用 --settings 指定、只给六个工具、stream-json 让引擎记下费用和缓存、后台会话缓存 5 分钟（讨论由引擎换成 1 小时）、每次会话最多 2 美元。
            {info.found === "bundled" && `启动脚本：${info.launcher_path}${info.launcher_ready ? "（已写好）" : "（点了才写）"}。`}
            macOS 上会话在隔离里读不了钥匙串里的登录：要用 claude setup-token 的长期令牌，放在运行调度器的环境变量 CLAUDE_CODE_OAUTH_TOKEN 里，并在 aipm.yaml 的 agents.env 里列出这个名字。令牌本身不要写进 aipm.yaml（它会提交进仓库）。工作台装的定时任务现在还带不上这个令牌。
          </p>
          <div className="row-buttons">
            <button className="btn" disabled={same || !!state.running} onClick={() => void use()} title={same ? "项目里已经是这条命令" : undefined}>
              {same ? "现在用的就是这条" : state.running ? "正在写进 aipm.yaml……" : "用这条命令"}
            </button>
          </div>
        </>
      )}
      <ResultBox scope={state} onDismiss={() => actions.dismiss(SCOPE)} />
    </div>
  );
}
