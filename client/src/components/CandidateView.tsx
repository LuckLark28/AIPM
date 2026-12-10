// 一条新需求建议的评审页（docs/design/03-workbench.md 3.9；画布 CandidateReview）：AI 为什么建议做、需求文档和核对、待定问题，
// 批准 / 否决 / 合并；右栏和 AI 讨论（AI 直接改这份需求文档）。逾期的复盘也在这一页处理。
import { useEffect, useState } from "react";
import { engineSays, type EngineApi } from "../engine/api";
import type { CandidateShow, InboxItem, OpenQuestion, OpenQuestionList } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import { useAsync } from "../hooks/useAsync";
import type { DiscussionHandle } from "../hooks/useDiscussion";
import { candidateArgv } from "../model/actions";
import { isLive } from "../model/discussion";
import { clock } from "../model/time";
import CandidateDialogs, { type CandidateAsk } from "./CandidateDialogs";
import { CandidateFacts, isCandidate } from "./CandidatesView";
import DocView from "./DocView";
import { CheckList } from "./DraftView";
import OpenQuestions from "./OpenQuestions";
import { ResultBox } from "./setup/parts";

interface Props {
  engine: EngineApi;
  project: string;
  id: string;
  items: InboxItem[];
  version: number;
  actions: Actions;
  discussion: DiscussionHandle;
  onDiscuss: () => void;
  onBack: () => void;
  onOpen: (id: string) => void;
  /** 批准了：打开新建的需求 */
  onApproved: (changeId: string) => void;
}

const STATUS: Record<string, string> = { approved: "已批准", rejected: "已否决", merged: "已并进另一条建议", pending: "等你看" };

export default function CandidateView({ engine, project, id, items, version, actions, discussion, onDiscuss, onBack, onOpen, onApproved }: Props) {
  const scopeKey = `candidate:${id}`;
  const scope = actions.state(scopeKey);
  const busy = scope.running != null;
  const cands = items.filter(isCandidate);
  const at = cands.findIndex((i) => i.detail?.candidate_id === id);
  const item = at >= 0 ? cands[at] : null;
  const next = cands.length > 1 && at >= 0 ? String(cands[(at + 1) % cands.length].detail?.candidate_id) : null;
  const [ask, setAsk] = useState<CandidateAsk | null>(null);

  const show = useAsync(() => engine.run<CandidateShow>(project, candidateArgv.show(id)), [engine, project, id, version, scope.result], id);
  const questions = useAsync(
    async () => (item ? engine.run<OpenQuestionList>(project, candidateArgv.questions(id)) : null),
    [engine, project, id, !item, version, scope.result],
    id,
  );
  const c = show.value;
  const doc = c?.doc ?? null;
  const intent = doc?.intent ?? null;

  // 讨论开始时记下文档的样子，AI 改过的块标出来
  const docKey = `candidate:${id}`;
  const live = isLive(discussion.state);
  const remember = discussion.remember;
  useEffect(() => {
    if (live && intent != null) remember(docKey, intent);
  }, [live, intent, docKey, remember]);

  function resolve(q: OpenQuestion, how: { option: number } | { text: string }) {
    void actions.run(scopeKey, "回答待定问题", "option" in how ? candidateArgv.resolveOption(id, q.id, how.option) : candidateArgv.resolveText(id, q.id, how.text));
  }

  return (
    <>
      <header className="page-head">
        <div className="row">
          <button className="link" onClick={onBack}>
            回到新需求建议
          </button>
          {item && cands.length > 1 && (
            <span className="small muted">
              第 {at + 1} 条，共 {cands.length} 条{" "}
              {next && (
                <button className="link" onClick={() => onOpen(next)}>
                  下一条
                </button>
              )}
            </span>
          )}
        </div>
        <h1>{item?.title ?? c?.title ?? id}</h1>
        <p className="small muted">
          新需求建议 {id}
          {c ? ` · ${clock(c.created_at)} 提出` : ""}
        </p>
      </header>
      {show.error != null && <p className="small check-bad">读不了这条建议：{engineSays(show.error)}</p>}

      <section className={item ? "card tall" : "card calm"} aria-label="现在要你做的事">
        <span className="eyebrow">{item ? "现在要你做的事" : "现在不需要你"}</span>
        {item ? <h2>看完需求文档，决定做不做</h2> : c && <p>这条建议{STATUS[c.status] ?? c.status}{c.decision?.reason ? `：${c.decision.reason}` : ""}。</p>}
        {item && <CandidateFacts item={item} />}
        {doc?.check && item && <CheckList check={doc.check} lane={doc.lane} reason={doc.lane_reason} />}
        {item && (item.discussion != null || live) && <p className="small tone-warn">讨论开着：批准、否决、合并、回答问题要先在右栏结束讨论，否则引擎会拒绝。</p>}
        <ResultBox scope={scope} onDismiss={() => actions.dismiss(scopeKey)} />
        {item && (
          <div className="row">
            <div className="facts" />
            <div className="actions">
              <button className="btn" onClick={onDiscuss}>
                先和 AI 讨论
              </button>
              <button className="btn" disabled={busy} onClick={() => setAsk({ kind: "reject", ids: [id] })}>
                否决
              </button>
              <button className="btn" disabled={busy || cands.length < 2} title={cands.length < 2 ? "没有别的建议可以合并" : undefined} onClick={() => setAsk({ kind: "merge", ids: [id] })}>
                合并到另一条建议
              </button>
              <button className="btn primary" disabled={busy || item.detail?.ready === false} title={item.detail?.why_not ?? undefined} onClick={() => setAsk({ kind: "approve", ids: [id] })}>
                批准，开始做
              </button>
            </div>
          </div>
        )}
      </section>

      {c && (c.problem || c.proposal) && (
        <section className="cand" aria-label="AI 为什么建议做这个">
          <h3>AI 为什么建议做这个</h3>
          {c.problem && <p>{c.problem}</p>}
          {c.proposal && <p>建议的做法：{c.proposal}</p>}
        </section>
      )}

      {item && questions.value && <OpenQuestions list={questions.value} docs={["intent.md"]} busy={scope.running} onResolve={resolve} />}

      <DocView
        title="需求文档"
        file="intent.md"
        note="AI 起草的"
        text={intent ?? (show.loading ? "" : null)}
        baseline={discussion.baseline(docKey)}
        onClearMarks={() => discussion.forget(docKey)}
        missing={doc?.why_not ?? "AI 还没有起草好这条建议的需求文档。"}
      />
      {ask && (
        <CandidateDialogs
          ask={ask}
          items={cands}
          actions={actions}
          scope={scopeKey}
          onClose={() => setAsk(null)}
          onDone={(kind, changes) => kind === "approve" && changes[0] && onApproved(changes[0])}
        />
      )}
    </>
  );
}
