import { useEffect, useState } from "react";
import { getEngine, type EngineApi } from "./engine/api";
import type { ConnectOutcome, ConnectStop } from "./engine/types";
import ConnectProject from "./components/ConnectProject";
import ProjectPicker from "./components/ProjectPicker";
import Workbench from "./components/Workbench";

// 三个页面：项目选择、打开时停下来的（接入不了、要令牌；第 2 节）、主窗口
type View = { kind: "picker" } | { kind: "connect"; path: string; stop: ConnectStop } | { kind: "project"; path: string; opened: ConnectOutcome };

const NEED_TOKEN: ConnectStop = { at: "token", problem: "", use_instead: null };

export default function App() {
  const [engine, setEngine] = useState<EngineApi | null>(null);
  const [view, setView] = useState<View>({ kind: "picker" });

  useEffect(() => {
    void getEngine().then(setEngine);
  }, []);

  if (!engine) return null;

  /** 打开一个目录：选的、最近的、重试都走这里。能自动做的由命令层做完（以前配好的什么都不动），停下来的给出原因。 */
  async function open(path: string, skipToken = false) {
    const real = await engine!.canonicalPath(path);
    const opened = await engine!.connect(real, skipToken);
    if (!opened.ready && opened.stop) setView({ kind: "connect", path: real, stop: opened.stop });
    else setView({ kind: "project", path: await engine!.openProject(real), opened });
  }

  const picker = () => setView({ kind: "picker" });
  if (view.kind === "connect") return <ConnectProject key={view.path} engine={engine} path={view.path} stop={view.stop} onOpen={open} onBack={picker} />;
  if (view.kind === "project")
    return (
      <Workbench
        key={view.path}
        engine={engine}
        project={view.path}
        opened={view.opened}
        onSwitchProject={picker}
        onToken={() => setView({ kind: "connect", path: view.path, stop: NEED_TOKEN })}
      />
    );
  return <ProjectPicker engine={engine} onOpen={open} />;
}
