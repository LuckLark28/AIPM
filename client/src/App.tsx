import { useEffect, useState } from "react";
import { CONNECT_PICK_TITLE, getEngine, type EngineApi } from "./engine/api";
import ConnectProject from "./components/ConnectProject";
import ProjectPicker from "./components/ProjectPicker";
import Workbench from "./components/Workbench";

// 三个页面：项目选择、接入一个项目（还不是 AIPM 项目的目录，第 2 节）、主窗口
type View = { kind: "picker" } | { kind: "connect"; path: string } | { kind: "project"; path: string };

export default function App() {
  const [engine, setEngine] = useState<EngineApi | null>(null);
  const [view, setView] = useState<View>({ kind: "picker" });

  useEffect(() => {
    void getEngine().then(setEngine);
  }, []);

  if (!engine) return null;
  const picker = () => setView({ kind: "picker" });
  if (view.kind === "connect")
    return (
      <ConnectProject
        key={view.path}
        engine={engine}
        path={view.path}
        onOpen={(path) => setView({ kind: "project", path })}
        onBack={picker}
        onPickAnother={async () => {
          const p = await engine.pickFolder(CONNECT_PICK_TITLE).catch(() => null);
          if (p) setView({ kind: "connect", path: await engine.canonicalPath(p).catch(() => p) });
        }}
      />
    );
  if (view.kind === "project") return <Workbench key={view.path} engine={engine} project={view.path} onSwitchProject={picker} />;
  return <ProjectPicker engine={engine} onOpen={(path) => setView({ kind: "project", path })} onConnect={(path) => setView({ kind: "connect", path })} />;
}
