// 一个需求的标签页：标题、阶段进度条、“现在要你做的事”、当前阶段（或回看的阶段）的文档。
import type { EngineApi } from "../engine/api";
import type { ChangeStatus, HistoryEvent, InboxItem } from "../engine/types";
import { useAsync } from "../hooks/useAsync";
import { buildCard } from "../model/card";
import { docCandidates, docName } from "../model/docs";
import { DOC_TITLES, NEXT_BATCH, stageName } from "../model/labels";
import { clickStage, stageBar } from "../model/stages";
import { clock } from "../model/time";
import ActionCard from "./ActionCard";
import DocView from "./DocView";
import StageBar from "./StageBar";

interface Props {
  engine: EngineApi;
  project: string;
  change: ChangeStatus;
  items: InboxItem[];
  events: HistoryEvent[] | null;
  stages: string[] | null;
  reviewing: string | null;
  version: number;
  onReview: (stage: string | null) => void;
}

/** 依次试几个位置，返回第一个存在的文件。 */
async function readFirst(engine: EngineApi, project: string, paths: string[]): Promise<{ path: string; text: string } | null> {
  for (const p of paths) {
    const text = await engine.readFile(project, p);
    if (text != null) return { path: p, text };
  }
  return null;
}

export default function ChangeView({ engine, project, change, items, events, stages, reviewing, version, onReview }: Props) {
  const bar = stageBar(stages, change);
  const shown = reviewing ?? change.stage;
  const doc = useAsync(() => readFirst(engine, project, docCandidates(change.change_id, shown)), [engine, project, change.change_id, shown, version], `${change.change_id}:${shown}`);
  const card = buildCard(change, items, events);
  const mine = items.filter((i) => i.change_id === change.change_id);
  const approval = [...(change.approvals ?? [])].reverse().find((a) => a.stage === shown && a.decision === "approved");
  const current = bar.find((s) => s.status === "current");
  const file = docName(shown);

  let note = "AI 起草";
  if (approval) note = `${clock(approval.at)} 由 ${approval.by} 批准，只读`;
  else if (!reviewing && change.state === "awaiting_approval") note = "AI 起草，等你批准";
  else if (!reviewing && change.state === "in_progress") note = "AI 正在写";

  return (
    <>
      <header className="page-head">
        <div className="row">
          <div style={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
            <h1>{change.title}</h1>
            <p className="small muted">
              {change.change_id} · 通道 {change.lane}（引擎判定）
            </p>
          </div>
          <button className="btn" disabled title={NEXT_BATCH}>
            更多操作
          </button>
        </div>
        <StageBar items={bar} reviewing={reviewing} onClick={(s) => onReview(clickStage(bar, s, reviewing))} />
      </header>

      {reviewing ? (
        <section className="review-banner" aria-label="正在回看">
          <p>
            <span style={{ fontWeight: 700 }}>正在回看{DOC_TITLES[reviewing] ?? stageName(reviewing)}</span>
            <span className="muted">
              {" "}
              · {approval ? `${clock(approval.at)} 已批准，` : ""}只读。现在的阶段是{stageName(change.stage)}，{current?.note}。
            </span>
          </p>
          <button className="btn" onClick={() => onReview(null)}>
            回到{stageName(change.stage)}
          </button>
        </section>
      ) : (
        <ActionCard card={card} commands={mine[0]?.commands} />
      )}

      {file ? (
        <DocView title={DOC_TITLES[shown] ?? stageName(shown)} file={file} note={note} text={doc.value?.text ?? (doc.loading ? "" : null)} />
      ) : (
        <div className="placeholder">{stageName(shown)}阶段没有单独的文档。{shown === "develop" ? "开发的进展（任务、测试、审查）下一批显示。" : ""}</div>
      )}
    </>
  );
}
