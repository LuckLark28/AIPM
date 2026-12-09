// 一个需求的标签页：标题、更多操作、阶段进度条、“现在要你做的事”、待定问题、当前阶段（或回看的阶段）的文档。
// 按钮运行的命令见 model/actions.ts；能不能做由引擎判断，拒绝时卡片上显示它的原话。
import { useEffect, useState } from "react";
import { EngineFailure, engineSays, type EngineApi } from "../engine/api";
import type { ChangeStatus, CheckOutput, HistoryEvent, InboxItem, OpenQuestion, OpenQuestionList, ReviewShow } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import type { DiscussionHandle } from "../hooks/useDiscussion";
import { isLive } from "../model/discussion";
import { useAsync } from "../hooks/useAsync";
import { argv, dialogArgs, dialogFor, NEEDS_PLAN_CHANGE, regressTargets, type ActionId, type DialogSpec } from "../model/actions";
import { buildCard, needsCheck, type CheckState } from "../model/card";
import { docName, docPath } from "../model/docs";
import { DOC_TITLES, stageName } from "../model/labels";
import { clickStage, stageBar } from "../model/stages";
import { clock } from "../model/time";
import ActionCard from "./ActionCard";
import Dialog from "./Dialog";
import DocView from "./DocView";
import MoreMenu, { laterItem, type MenuItem } from "./MoreMenu";
import OpenQuestions from "./OpenQuestions";
import ReviewNotes from "./ReviewNotes";
import StageBar from "./StageBar";

interface Props {
  engine: EngineApi;
  project: string;
  change: ChangeStatus;
  items: InboxItem[];
  events: HistoryEvent[] | null;
  reviewing: string | null;
  version: number;
  actions: Actions;
  onReview: (stage: string | null) => void;
  /** 这个需求的讨论（右栏）；AI 在讨论里改过的地方在文档里标出来 */
  discussion: DiscussionHandle;
  onDiscuss: () => void;
}

/** 回答待定问题只在需求、功能方案等审批时可以（引擎的 open-question 只管 intent.md、spec.md）。 */
const QUESTION_STAGES = ["plan", "design"];

/** 批准前的自动检查：等审批时运行 aipm check；key 变了（状态变了、做完一次操作、点了重新检查）再运行。 */
function useCheck(engine: EngineApi, project: string, id: string, key: string | null): CheckState | undefined {
  const [state, setState] = useState<CheckState | undefined>(undefined);
  useEffect(() => {
    if (!key) {
      setState(undefined);
      return;
    }
    let alive = true;
    setState((s) => ({ running: true, result: s?.result ?? null, error: null }));
    engine.act(project, argv.check(id)).then(
      (out) => alive && setState({ running: false, result: out.output as CheckOutput, error: null }),
      (e) => {
        if (!alive) return;
        // 浏览器预览里没有存下这个变更的检查结果：不报错，卡片用流转记录里最近一次的
        const mock = e instanceof EngineFailure && e.error.kind === "mock";
        setState({ running: false, result: null, error: mock ? null : engineSays(e) });
      },
    );
    return () => {
      alive = false;
    };
  }, [engine, project, id, key]);
  return state;
}

export default function ChangeView({ engine, project, change, items, events, reviewing, version, actions, onReview, discussion, onDiscuss }: Props) {
  const id = change.change_id;
  const scope = actions.state(id);
  const [nonce, setNonce] = useState(0);
  const [dialog, setDialog] = useState<DialogSpec | null>(null);
  const [showReview, setShowReview] = useState(false);

  // 做完一次操作（不论成败）之后重新检查、重新读待定问题
  useEffect(() => {
    if (scope.result) setNonce((n) => n + 1);
  }, [scope.result]);

  const bar = stageBar(change);
  const shown = reviewing ?? change.stage;
  const file = docName(change, shown);
  const path = docPath(change, shown);
  const doc = useAsync(async () => (path ? engine.readFile(project, path) : null), [engine, project, path, version], `${id}:${shown}`);

  // 讨论开始时记下文档的样子，之后 AI 改过的块标出来
  const live = isLive(discussion.state);
  const remember = discussion.remember;
  useEffect(() => {
    if (live && !reviewing && path && !doc.loading && doc.value !== undefined) remember(path, doc.value);
  }, [live, reviewing, path, doc.loading, doc.value, remember]);
  const baseline = !reviewing && path ? discussion.baseline(path) : undefined;

  const check = useCheck(engine, project, id, needsCheck(items, change) ? `${change.stage}:${change.updated_at}:${nonce}` : null);
  const wantQuestions = change.state === "awaiting_approval" && QUESTION_STAGES.includes(change.stage) && change.rereview?.state !== "waiting";
  const questions = useAsync(
    async () => (wantQuestions ? engine.run<OpenQuestionList>(project, ["open-question", "list", "--change", id]) : null),
    [engine, project, id, wantQuestions, change.updated_at, nonce],
    id,
  );
  const card = buildCard(change, items, events, check);
  const reviewKind = card.reviewKind;
  const review = useAsync(
    async () => (showReview && reviewKind ? engine.run<ReviewShow>(project, ["review", "show", "--change", id, "--kind", reviewKind]) : null),
    [engine, project, id, showReview, reviewKind, version],
    `${id}:${reviewKind}`,
  );

  const mine = items.filter((i) => i.change_id === id);
  const approval = [...(change.approvals ?? [])].reverse().find((a) => a.stage === shown && a.decision === "approved");
  const current = bar.find((s) => s.status === "current");
  const ended = change.state === "done" || change.state === "cancelled" ? "这个需求已经结束" : null;
  const busy = scope.running != null;

  function run(label: string, args: string[]) {
    void actions.run(id, label, args);
  }

  function onAction(action: ActionId, text?: string) {
    const qid = card.item?.detail?.question_id as string | undefined;
    if (action === "approve") return run("批准", argv.approve(id));
    if (action === "answer" && qid && text) return run("发送回答", argv.answer(id, qid, text));
    if (action === "needs-plan-change" && qid) return run("这需要改方案，让 AI 提修改请求", argv.answer(id, qid, NEEDS_PLAN_CHANGE));
    const spec = dialogFor(action, change, { crTarget: card.item?.detail?.target ?? null });
    if (spec) setDialog(spec);
  }

  function resolve(q: OpenQuestion, how: { option: number } | { text: string }) {
    run("回答待定问题", "option" in how ? argv.resolveOption(id, q.id, how.option) : argv.resolveText(id, q.id, how.text));
  }

  const lastDone = [...bar].reverse().find((s) => s.status === "done" && s.clickable);
  const menu: MenuItem[] = [
    {
      key: "review",
      label: "回看更早阶段的文档",
      note: lastDone ? `${DOC_TITLES[lastDone.stage] ?? lastDone.label}，只读` : "",
      disabled: lastDone ? null : "还没有做完的阶段",
      onSelect: () => lastDone && onReview(lastDone.stage),
    },
    laterItem("history", "流转历史", "谁在什么时候做了什么"),
    {
      key: "suspend",
      label: "暂缓",
      note: "先停住，以后可以恢复",
      disabled: ended ?? (change.suspended ? "已经暂缓了" : null),
      onSelect: () => setDialog(dialogFor("suspend", change)),
    },
    {
      key: "regress",
      label: "退回到更早的阶段",
      note: "重做，之后的批准作废",
      disabled: ended ?? (regressTargets(change).length ? null : "没有更早的阶段可以退回"),
      onSelect: () => setDialog(dialogFor("regress", change)),
    },
    { key: "cancel", label: "废弃", note: "不做了，分支留作记录", danger: true, disabled: ended, onSelect: () => setDialog(dialogFor("cancel", change)) },
  ];

  let note = "AI 起草";
  if (approval) note = `${clock(approval.at)} 由 ${approval.by} 批准，只读`;
  else if (!reviewing && change.rereview?.state === "waiting") note = "已签名，等重新审查，只读";
  else if (!reviewing && change.state === "awaiting_approval") note = "AI 起草，等你批准";
  else if (!reviewing && change.state === "in_progress") note = "AI 正在写";

  return (
    <>
      <header className="page-head">
        <div className="row">
          <div style={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
            <h1>{change.title}</h1>
            <p className="small muted">
              {id} · 通道 {change.lane}（引擎判定）
            </p>
          </div>
          <MoreMenu items={menu} disabled={busy ? `正在${scope.running}` : null} />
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
        <ActionCard
          card={card}
          commands={mine[0]?.commands}
          scope={scope}
          onAction={onAction}
          onDismiss={() => actions.dismiss(id)}
          onRecheck={card.kind === "approval" ? () => setNonce((n) => n + 1) : undefined}
          onJumpToQuestions={() => document.getElementById("open-questions")?.scrollIntoView({ behavior: "smooth", block: "start" })}
          onShowReview={() => setShowReview(true)}
          onDiscuss={onDiscuss}
          discussing={change.discussion != null}
        >
          {showReview && reviewKind && (
            <ReviewNotes review={review.value} error={review.error ? engineSays(review.error) : null} onClose={() => setShowReview(false)} />
          )}
        </ActionCard>
      )}

      {!reviewing && questions.value && (
        <OpenQuestions list={questions.value} docs={change.docs?.files?.[change.stage] ?? []} busy={scope.running} onResolve={resolve} />
      )}
      {!reviewing && questions.error != null && <p className="small check-bad">读不了待定问题：{engineSays(questions.error)}</p>}

      {file ? (
        <DocView
          title={DOC_TITLES[shown] ?? stageName(shown)}
          file={file}
          note={note}
          text={doc.value ?? (doc.loading ? "" : null)}
          baseline={baseline}
          onClearMarks={path ? () => discussion.forget(path) : undefined}
          missing={path ? undefined : `工作区已经收掉了，文档只在变更分支${change.branch ? ` ${change.branch} ` : ""}上。`}
        />
      ) : (
        <div className="placeholder">{stageName(shown)}阶段没有单独的文档。{shown === "develop" ? "开发的进展（任务、测试、审查）在后面的批次显示。" : ""}</div>
      )}

      {dialog && (
        <Dialog
          spec={dialog}
          toArgs={(text, choice) => dialogArgs(dialog, change, text, choice, { cr: card.item?.detail?.cr_id ?? null })}
          onCancel={() => setDialog(null)}
          onConfirm={(args) => {
            setDialog(null);
            run(dialog.confirm, args);
          }}
        />
      )}
    </>
  );
}
