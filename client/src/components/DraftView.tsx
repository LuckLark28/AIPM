// 草稿：还没交给引擎的需求文档（.aipm/drafts/<草稿>/intent.md，引擎管理）。和 AI 接着聊、交给引擎都是下一批。
import type { EngineApi } from "../engine/api";
import type { Draft } from "../engine/types";
import { useAsync } from "../hooks/useAsync";
import { draftDocPath } from "../model/docs";
import { NEXT_BATCH } from "../model/labels";
import { clock } from "../model/time";
import DocView from "./DocView";

export default function DraftView({ engine, project, draft, version }: { engine: EngineApi; project: string; draft: Draft; version: number }) {
  const path = draftDocPath(project, draft.dir);
  const doc = useAsync(async () => (path ? engine.readFile(project, path) : null), [engine, project, path, version], path ?? "");
  return (
    <>
      <header className="page-head">
        <div className="row">
          <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <h1>{draft.title}</h1>
            <p className="small muted">
              草稿 {draft.id} · 建议通道 {draft.lane ?? "—"}
              {draft.lane_reason ? `（${draft.lane_reason}）` : ""} · 最后活动 {clock(draft.updated_at)}
            </p>
          </div>
        </div>
      </header>
      <section className="card calm" aria-label="现在要你做的事">
        <span className="eyebrow">草稿</span>
        <p>还没有交给引擎。和 AI 把需求聊清楚之后，一次点击完成创建、提交和批准。</p>
        {draft.problems.length > 0 && <p className="small check-bad">草稿有问题：{draft.problems.join("；")}</p>}
        <div className="actions">
          <button className="btn" disabled title={NEXT_BATCH}>
            接着和 AI 聊
          </button>
          <button className="btn" disabled title={NEXT_BATCH}>
            丢弃草稿
          </button>
          <button className="btn primary" disabled title={NEXT_BATCH}>
            交给引擎
          </button>
        </div>
      </section>
      <DocView title="需求文档（草稿）" file="intent.md" note="AI 和你一起起草" text={doc.value ?? (doc.loading ? "" : null)} />
    </>
  );
}
