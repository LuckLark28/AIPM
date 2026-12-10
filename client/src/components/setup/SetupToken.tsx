// 怎么得到 Claude 登录令牌：一条能直接运行的命令（完整路径，claude 常常不在 PATH 上），复制，或者打开终端运行它。令牌页和设置用。
import { useState } from "react";
import { errorText, type EngineApi } from "../../engine/api";

export default function SetupToken({ engine, command }: { engine: EngineApi; command: string }) {
  const [said, setSaid] = useState<string | null>(null);
  const tell = (p: Promise<void>, done: string) => void p.then(() => setSaid(done), (e) => setSaid(errorText(e)));
  return (
    <div className="setup-token">
      <pre className="command-text">
        <code>{command}</code>
      </pre>
      <div className="row-buttons">
        <button className="btn" type="button" onClick={() => tell(engine.claudeSetupInTerminal(), "终端打开了：照它说的在浏览器里登录，把最后给出的那一串复制回来。")}>
          在终端里运行
        </button>
        <button className="btn" type="button" onClick={() => tell(navigator.clipboard.writeText(command), "复制好了。")}>
          复制命令
        </button>
        {said && (
          <span className="small muted" role="status">
            {said}
          </span>
        )}
      </div>
    </div>
  );
}
