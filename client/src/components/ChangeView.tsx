// 一个需求的标签页：标题行、更多操作、阶段条、操作栏（这几样固定在上面），下面滚的是要你做的事的内容、待定问题、当前阶段（或回看的阶段）的文档。
// 按钮运行的命令见 model/actions.ts；能不能做由引擎判断，拒绝时卡片上显示它的原话。
import { useEffect, useState } from "react";
import { EngineFailure, engineSays, type EngineApi } from "../engine/api";
import type { ChangeStatus, CheckOutput, HistoryEvent, InboxItem, OpenQuestion, OpenQuestionList, ReleaseSheet as Sheet, ReviewShow } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import type { DiscussionHandle } from "../hooks/useDiscussion";
import { isLive } from "../model/discussion";
import { useAsync } from "../hooks/useAsync";
import { argv, dialogArgs, dialogFor, NEEDS_PLAN_CHANGE, regressTargets, type ActionId, type DialogSpec } from "../model/actions";
import { buildCards, filesToAllow, needsCheck, needsSheet, rollbackBlocked, type CardModel, type CheckState } from "../model/card";
import { docName, docPath } from "../model/docs";
import { DOC_TITLES, inReview, stageName } from "../model/labels";
import { cardOptions } from "../model/options";
import { clickStage, stageBar } from "../model/stages";
import { clock } from "../model/time";
import Dialog from "./Dialog";
import DocView from "./DocView";
import Evaluation from "./Evaluation";
import MoreMenu, { type MenuItem } from "./MoreMenu";
import OpenQuestions from "./OpenQuestions";
import PageHead from "./PageHead";
import Progress from "./Progress";
import ReleaseSheet from "./ReleaseSheet";
import ReviewNotes from "./ReviewNotes";
import StageBar from "./StageBar";
import { ActionBar, TaskBody } from "./Task";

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
  onHistory: () => void;
  onSettings: () => void;
  /** 从左栏点了哪一件事：滚到它的卡片（n 变了就再滚一次） */
  focus: { item: string; n: number } | null;
}

const barId = (key: string) => `bar-${key}`;
const cardId = (key: string) => `card-${key}`;

function scrollTo(id: string, block: ScrollLogicalPosition = "start"): boolean {
  const el = document.getElementById(id);
  el?.scrollIntoView({ behavior: "smooth", block });
  return !!el;
}
const RELEASE_KINDS = ["release_approval", "awaiting_release", "rolled_back"];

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

export default function ChangeView({ engine, project, change, items, events, reviewing, version, actions, onReview, discussion, onDiscuss, onHistory, onSettings, focus }: Props) {
  const id = change.change_id;
  const scope = actions.state(id);
  const [nonce, setNonce] = useState(0);
  const [dialog, setDialog] = useState<{ spec: DialogSpec; item: InboxItem | null } | null>(null);
  const [releaseCheck, setReleaseCheck] = useState(0); // 点了几次“重新检查”（发布前检查不自动运行）
  const [last, setLast] = useState<string | null>(null); // 上一次操作的是哪一件事：结果写在它的卡片上
  const [showReview, setShowReview] = useState(false);
  const [answers, setAnswers] = useState<Record<string, string>>({}); // 每个问题写了一半的回答

  // 做完一次操作（不论成败）之后重新检查、重新读待定问题
  useEffect(() => {
    if (scope.result) setNonce((n) => n + 1);
    if (scope.result?.tone === "ok" && last) setAnswers((a) => ({ ...a, [last]: "" })); // 发出去了，清掉
    // eslint-disable-next-line react-hooks/exhaustive-deps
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

  const mine = items.filter((i) => i.change_id === id);
  const releaseWaiting = mine.some((i) => i.type === "release_approval");
  const checkKey = needsCheck(items, change) ? `${change.stage}:${change.updated_at}:${nonce}` : releaseWaiting && releaseCheck ? `release:${releaseCheck}` : null;
  const check = useCheck(engine, project, id, checkKey);
  const wantSheet = needsSheet(items, change);
  const sheetRead = useAsync(
    async () => (wantSheet ? engine.run<Sheet>(project, argv.deployShow(id)) : null),
    [engine, project, id, wantSheet, change.updated_at, version],
    id,
  );
  const sheet = sheetRead.value ?? (sheetRead.error ? null : undefined);
  const wantQuestions = change.state === "awaiting_approval" && QUESTION_STAGES.includes(change.stage) && change.rereview?.state !== "waiting";
  const questions = useAsync(
    async () => (wantQuestions ? engine.run<OpenQuestionList>(project, ["open-question", "list", "--change", id]) : null),
    [engine, project, id, wantQuestions, change.updated_at, nonce],
    id,
  );
  const cards = buildCards(change, items, { events, check, sheet });
  const reviewKind = cards.find((c) => c.reviewKind)?.reviewKind ?? null;
  const review = useAsync(
    async () => (showReview && reviewKind ? engine.run<ReviewShow>(project, ["review", "show", "--change", id, "--kind", reviewKind]) : null),
    [engine, project, id, showReview, reviewKind, version],
    `${id}:${reviewKind}`,
  );

  // 左栏点了同一个需求的另一件事：滚到它的操作栏和内容
  const focusItem = focus?.item;
  const focusN = focus?.n;
  useEffect(() => {
    if (!focusItem) return;
    scrollTo(cardId(focusItem));
    document.getElementById(barId(focusItem))?.scrollIntoView({ block: "nearest" });
  }, [focusItem, focusN]);

  const approval = [...(change.approvals ?? [])].reverse().find((a) => a.stage === shown && a.decision === "approved");
  const current = bar.find((s) => s.status === "current");
  const ended = change.state === "done" || change.state === "cancelled" ? "这个需求已经结束" : null;
  const busy = scope.running != null;

  function run(label: string, args: string[], item: InboxItem | null = null) {
    setLast(item?.key ?? null);
    return actions.run(id, label, args);
  }

  function open(action: ActionId, item: InboxItem | null = null) {
    const spec = dialogFor(action, change, { crTarget: item?.detail?.target ?? null, sheet, item });
    if (spec) setDialog({ spec, item });
  }

  function onAction(card: CardModel, action: ActionId, text?: string) {
    const item = card.item;
    const qid = item?.detail?.question_id as string | undefined;
    if (action === "approve") return void run("批准", argv.approve(id), item);
    if (action === "answer" && qid && text) return void run("发送回答", argv.answer(id, qid, text), item);
    if (action === "allow-write" && qid)
      return void run(card.actions.find((a) => a.id === action)?.label ?? "允许", argv.allowWrite(id, qid, filesToAllow(item), text ?? ""), item);
    if (action === "needs-plan-change" && qid) return void run("这需要改方案，让 AI 提修改请求", argv.answer(id, qid, NEEDS_PLAN_CHANGE), item);
    open(action, item);
  }

  async function confirmed(spec: DialogSpec, item: InboxItem | null, args: string[]) {
    setDialog(null);
    if (spec.facts) {
      // 确认框开着的时候分支或方案变了：人看到的就不是要做的，拿新的内容再确认一次
      const now = await engine.run<Sheet>(project, argv.deployShow(id)).catch(() => null);
      const fresh = now && dialogFor(spec.action, change, { sheet: now, item });
      if (fresh && JSON.stringify(fresh.facts) !== JSON.stringify(spec.facts)) {
        setDialog({ spec: { ...fresh, lines: ["内容刚刚变了，上面是新的，请再确认一次。", ...fresh.lines] }, item });
        return;
      }
    }
    const label = cards.find((c) => c.item === item)?.actions.find((a) => a.id === spec.action)?.label ?? spec.confirm;
    const out = await run(label, args, item);
    // 提交通过了再批准；批准没做成时需求已经在等批准，普通的审批卡片接着处理
    if (spec.action === "submit-approve" && out?.ok && out.output.state === "awaiting_approval") await run("批准", argv.approve(id), item);
  }

  function resolve(q: OpenQuestion, how: { option: number } | { text: string }) {
    void run("回答待定问题", "option" in how ? argv.resolveOption(id, q.id, how.option) : argv.resolveText(id, q.id, how.text));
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
    { key: "history", label: "流转历史", note: "谁在什么时候做了什么", disabled: null, onSelect: onHistory },
    ...(wantSheet
      ? [{ key: "rollback", label: "手动回滚…", note: "线上回到这次发布之前的版本", divide: true, disabled: rollbackBlocked(change, sheet), onSelect: () => open("rollback") }]
      : []),
    {
      key: "suspend",
      label: "暂缓…",
      divide: !wantSheet,
      note: "先停住，以后可以恢复",
      disabled: ended ?? (change.suspended ? "已经暂缓了" : null),
      onSelect: () => open("suspend"),
    },
    {
      key: "regress",
      label: "退回到更早的阶段…",
      note: "重做，之后的批准作废",
      disabled: ended ?? (regressTargets(change).length ? null : "没有更早的阶段可以退回"),
      onSelect: () => open("regress"),
    },
    { key: "cancel", label: "废弃…", note: "不做了，分支留作记录", divide: true, disabled: ended, onSelect: () => open("cancel") },
  ];

  let note = "AI 起草";
  if (approval) note = `${clock(approval.at)} 由 ${approval.by} 批准，只读`;
  else if (!reviewing && change.rereview?.state === "waiting") note = "已签名，等重新审查，只读";
  else if (!reviewing && change.state === "awaiting_approval") note = "AI 起草，等你批准";
  else if (!reviewing && change.state === "in_progress") note = inReview(change) ? "AI 写好了，正在独立审查" : "AI 正在写";

  const several = cards.length > 1;
  const owner = last && cards.some((c) => c.item?.key === last) ? last : null;
  const keyOf = (card: CardModel) => card.item?.key ?? card.kind;
  // 上一次的结果写在那件事的内容里；那件事已经处理完了，就写在最前面的内容里
  const scopeOf = (card: CardModel, i: number) => ((owner ? owner === card.item?.key : i === 0) ? scope : { ...scope, result: null });

  return (
    <>
      <PageHead title={change.title} lane={change.lane} meta={id}>
        <MoreMenu items={menu} disabled={busy ? `正在${scope.running}` : null} />
      </PageHead>
      <StageBar items={bar} reviewing={reviewing} onClick={(s) => onReview(clickStage(bar, s, reviewing))} />

      {reviewing ? (
        <section className="action-bar calm" aria-label="正在回看">
          <p className="what">
            <strong>正在回看{DOC_TITLES[reviewing] ?? stageName(reviewing)}</strong>
            <span className="muted small">
              {approval ? `${clock(approval.at)} 已批准，` : ""}只读。现在的阶段是{stageName(change.stage)}，{current?.note}。
            </span>
          </p>
          <div className="actions">
            <button className="btn" onClick={() => onReview(null)}>
              回到{stageName(change.stage)}
            </button>
          </div>
        </section>
      ) : (
        <div className="action-bars">
          {cards.map((card, i) => {
            const key = keyOf(card);
            return (
              <ActionBar
                key={key}
                id={barId(key)}
                card={card}
                options={cardOptions(card, change)}
                scope={scopeOf(card, i)}
                answer={answers[key]}
                onAction={(action, text) => onAction(card, action, text)}
                onRecheck={card.kind === "approval" || card.kind === "plan_discussion" ? () => setNonce((n) => n + 1) : card.kind === "release_approval" ? () => setReleaseCheck((n) => n + 1) : undefined}
                onJumpToQuestions={() => scrollTo("open-questions")}
                onShowReview={() => {
                  setShowReview(true);
                  scrollTo(cardId(key));
                }}
                onDiscuss={onDiscuss}
                onSettings={onSettings}
                onJump={several ? () => scrollTo(cardId(key)) : undefined}
              />
            );
          })}
        </div>
      )}

      <div className="page-body">
        {!reviewing &&
          cards.map((card, i) => {
            const key = keyOf(card);
            return (
              <TaskBody
                key={key}
                id={cardId(key)}
                card={card}
                several={several}
                options={cardOptions(card, change)}
                onAction={(action, text) => onAction(card, action, text)}
                scope={scopeOf(card, i)}
                answer={answers[key]}
                onAnswer={(t) => setAnswers((a) => ({ ...a, [key]: t }))}
                onDismiss={() => actions.dismiss(id)}
                discussing={change.discussion != null && card.needsYou}
              >
                {RELEASE_KINDS.includes(card.kind) ? (
                  <ReleaseSheet change={change} sheet={sheet} error={sheetRead.error ? engineSays(sheetRead.error) : null} events={events} />
                ) : card.kind === "evaluation" ? (
                  <Evaluation criteria={card.item?.detail?.all ?? card.item?.detail?.criteria ?? []} scope={scope} onSet={(sc, met, why) => void run(`记录 ${sc}`, argv.outcome(id, sc, met, why), card.item)} />
                ) : showReview && card.reviewKind ? (
                  <ReviewNotes review={review.value} error={review.error ? engineSays(review.error) : null} onClose={() => setShowReview(false)} />
                ) : null}
              </TaskBody>
            );
          })}

      {!reviewing && questions.value && (
        <OpenQuestions list={questions.value} docs={change.docs?.files?.[change.stage] ?? []} busy={scope.running} onResolve={resolve} />
      )}
      {!reviewing && questions.error != null && <p className="small check-bad">读不了待定问题：{engineSays(questions.error)}</p>}

      {(shown === "develop" || shown === "deploy" || shown === "maintain") && <Progress change={change} stage={shown} />}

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
        shown !== "develop" && shown !== "maintain" && <p className="placeholder">{stageName(shown)}阶段没有单独的文档。</p>
      )}

      </div>

      {dialog && (
        <Dialog
          key={`${dialog.spec.action}:${JSON.stringify(dialog.spec.facts ?? "")}`}
          spec={dialog.spec}
          toArgs={(text, choice, list) =>
            dialogArgs(dialog.spec, change, text, choice, { cr: dialog.item?.detail?.cr_id ?? null, signal: dialog.item?.detail?.signal ?? null, list })
          }
          onCancel={() => setDialog(null)}
          onConfirm={(args) => void confirmed(dialog.spec, dialog.item, args)}
        />
      )}
    </>
  );
}
