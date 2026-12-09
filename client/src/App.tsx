import { useEffect, useState } from "react";
import { getEngine, type EngineApi } from "./engine/api";
import ProjectPicker from "./components/ProjectPicker";
import Workbench from "./components/Workbench";

export default function App() {
  const [engine, setEngine] = useState<EngineApi | null>(null);
  const [project, setProject] = useState<string | null>(null);

  useEffect(() => {
    void getEngine().then(setEngine);
  }, []);

  if (!engine) return null;
  if (!project) return <ProjectPicker engine={engine} onOpen={setProject} />;
  return <Workbench key={project} engine={engine} project={project} onSwitchProject={() => setProject(null)} />;
}
