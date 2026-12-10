// 草稿：还没交给引擎的需求（.aipm/drafts/<草稿>/，引擎管理；docs/design/03-workbench.md 3.1、9.6；画布 NewChange）。
// 显示引擎在草稿上核对的结果（aipm draft show 的 check：P1–P3、成功标准的结构、待定问题、通道），都过了才能交。
// “创建并批准”= aipm new --draft：一次签名建变更、提交、批准需求。和 AI 聊在右栏；上传已有的需求文档也是发给 AI 整理。
import { useEffect, useState } from "react";
import { engineSays, type EngineApi } from "../engine/api";
import type { Draft, DraftCheck, DraftShow, OpenQuestion } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import { useAsync } from "../hooks/useAsync";
import type { DiscussionHandle } from "../hooks/useDiscussion";
import { DRAFT_LANES, draftArgv, LANE_NOTES, type DraftLane } from "../model/actions";
import { draftDocPath } from "../model/docs";
import { isLive, money, uploadMessage } from "../model/discussion";
import { clock } from "../model/time";
import DocView from "./DocView";
import OpenQuestions from "./OpenQuestions";
import { CheckRow, Confirm } from "./setup/parts";

interface Props {
  engine: EngineApi;
  project: string;
  draft: Draft;
  version: number;
  actions: Actions;
  discussion: DiscussionHandle;
  onDiscuss: () => void;
  /** 交给引擎成功：打开新的变更 */
  onCreated: (changeId: string) => void;
  onDiscarded: () => void;
}

/** 画布上的说法；引擎的原话放在下面一行。 */
const GATE_TEXT: Record<string, string> = {
  P1: "必答的小节都写了",
  P2: "成功标准都有指标，或写明了为什么没有",
  P3: "有“AI 做的假设”和“待定问题”两节",
};

export function CheckList({ check, lane, reason }: { check: DraftCheck; lane: string | null; reason: string | null | undefined }) {
  const q = check.open_questions?.count ?? 0;
  const l = check.lane;
  return (
    <div className="gate-list">
      {check.gates.map((g) => (
        <CheckRow key={g.id} tone={g.status === "pass" ? "ok" : "danger"} text={`${GATE_TEXT[g.id] ?? g.title}（${g.id}）`} detail={g.messages.join("；") || null} />
      ))}
      {check.structure.length > 0 && <CheckRow tone="danger" text="成功标准的写法不对" detail={check.structure.join("；")} />}
      <CheckRow tone={q ? "danger" : "ok"} text={q ? `还有 ${q} 个待定问题没回答` : "没有待定问题"} detail={q ? "在下面的“待定问题”里选答案，或写你自己的" : null} />
      {l && (
        <CheckRow
          tone={l.holds ? "ok" : "warn"}
          text={`通道：${l.lane ?? lane ?? "—"}${lane && l.lane === lane ? "（起草时写的）" : ""}`}
          detail={l.holds ? reason ?? null : `按现在的文档不成立${l.why ? `：${l.why}` : ""}${l.would_become ? `，会是 ${l.would_become}` : ""}`}
        />
      )}
    </div>
  );
}

export default function DraftView({ engine, project, draft, version, actions, discussion, onDiscuss, onCreated, onDiscarded }: Props) {
  const id = draft.id;
  const scope = actions.state(`draft:${id}`);
  const busy = scope.running != null;
  const path = draftDocPath(project, draft.dir);
  const doc = useAsync(async () => (path ? engine.readFile(project, path) : null), [engine, project, path, version, scope.result], path ?? "");
  const show = useAsync(() => engine.run<DraftShow>(project, draftArgv.show(id)), [engine, project, id, version, scope.result], id);
  const [confirm, setConfirm] = useState<"discard" | "hand-in" | null>(null);
  const [lane, setLane] = useState<DraftLane>(((DRAFT_LANES as readonly string[]).includes(draft.lane ?? "") ? draft.lane : "feature") as DraftLane);
  const [reason, setReason] = useState("");
  const [pickError, setPickError] = useState<string | null>(null);
  const changedLane = lane !== draft.lane;
  const other = useAsync(
    async () => (confirm === "hand-in" && changedLane ? engine.run<DraftCheck>(project, draftArgv.check(id, lane)) : null),
    [engine, project, id, lane, confirm, changedLane, version],
    `${id}:${lane}`,
  );

  // 讨论开始时记下文档的样子，AI 改过的块标出来
  const live = isLive(discussion.state);
  const remember = discussion.remember;
  useEffect(() => {
    if (live && path && !doc.loading && !doc.error) remember(path, doc.value);
  }, [live, path, doc.loading, doc.error, doc.value, remember]);

  const check = show.value?.check ?? null;
  const ready = check?.ready === true;
  const engineOpen = show.value?.discussion != null || draft.discussion != null;
  const cost = show.value?.cost_usd ?? draft.cost_usd;
  const handInArgs = changedLane ? draftArgv.handIn(id, { lane, reason }) : draftArgv.handIn(id);

  // AI 正在做一轮时它可能在改文档，引擎也会拒绝；讨论只是开着不影响回答
  const aiBusy = discussion.state.running != null || discussion.state.queued.length > 0;
  const questions = check?.open_questions?.items ?? [];

  function resolve(q: OpenQuestion, how: { option: number } | { text: string }) {
    void actions.run(`draft:${id}`, "回答待定问题", "option" in how ? draftArgv.resolveOption(id, q.id, how.option) : draftArgv.resolveText(id, q.id, how.text));
  }

  async function resolveSuggested() {
    for (const args of draftArgv.resolveSuggested(id, questions)) {
      const out = await actions.run(`draft:${id}`, "回答待定问题", args);
      if (!out?.ok) return; // 停在这里，原因显示在上面的卡片里
    }
  }

  async function upload() {
    setPickError(null);
    try {
      const file = await engine.pickRequirementFile();
      if (!file) return;
      onDiscuss();
      await discussion.send(uploadMessage(file.name, file.text, ""));
    } catch (e) {
      setPickError(engineSays(e));
    }
  }

  async function handIn() {
    if (!handInArgs) return;
    setConfirm(null);
    const out = await actions.run(`draft:${id}`, "创建并批准", handInArgs);
    if (out?.ok && out.output.change_id) onCreated(String(out.output.change_id));
  }

  async function discard() {
    setConfirm(null);
    const out = await actions.run(`draft:${id}`, "丢弃草稿", draftArgv.discard(id));
    if (out?.ok) onDiscarded();
  }

  return (
    <>
      <header className="page-head">
        <div className="row">
          <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <h1>{draft.title}</h1>
            <p className="small muted">
              草稿 {id} · 还没有交给 AI 去做，不占变更号 · 最后活动 {clock(draft.updated_at)}
              {cost ? ` · 和 AI 聊已花 ${money(cost)}（交给引擎后转到变更上）` : ""}
            </p>
          </div>
        </div>
      </header>
      <section className={ready ? "card" : "card calm"} aria-label="现在要你做的事">
        <span className="eyebrow">草稿</span>
        <h2>{ready ? "聊清楚了，就可以交给 AI 开始做" : "还差几项，和 AI 接着聊"}</h2>
        {show.loading && !check && <p className="small muted">正在核对草稿……</p>}
        {show.error != null && <p className="small check-bad">读不了草稿：{engineSays(show.error)}</p>}
        {check && <CheckList check={check} lane={draft.lane} reason={draft.lane_reason} />}
        {draft.problems.length > 0 && <p className="small check-bad">草稿有问题：{draft.problems.join("；")}</p>}
        {(engineOpen || live) && <p className="small tone-warn">讨论开着：交给引擎、丢弃草稿要先在右栏结束讨论，否则引擎会拒绝。</p>}
        {scope.running && (
          <p className="small muted" role="status">
            正在{scope.running}……
          </p>
        )}
        {scope.result && (
          <div className={`result ${scope.result.tone}`} role="status">
            <div>
              <p>{scope.result.text}</p>
              {scope.result.lines.map((l, i) => (
                <p key={i} className="small">
                  {l}
                </p>
              ))}
            </div>
            <button className="link" onClick={() => actions.dismiss(`draft:${id}`)} aria-label="关掉这条结果">
              知道了
            </button>
          </div>
        )}
        <div className="row">
          <div className="facts small muted">交给引擎是一次签名：建变更、提交需求、批准需求，签名绑定这时的文档。</div>
          <div className="actions">
            <button className="btn" onClick={onDiscuss}>
              接着和 AI 聊
            </button>
            <button className="btn" disabled={busy} onClick={() => setConfirm("discard")}>
              丢弃草稿
            </button>
            <button
              className="btn primary"
              disabled={busy || !ready}
              title={!ready ? "上面的核对都通过才能交（P1–P3，9.6）" : undefined}
              aria-busy={scope.running === "创建并批准" || undefined}
              onClick={() => setConfirm("hand-in")}
            >
              {scope.running === "创建并批准" ? "正在创建并批准……" : "创建并批准"}
            </button>
          </div>
        </div>
      </section>
      <OpenQuestions
        list={{ can_resolve: !aiBusy, why_not: aiBusy ? "AI 正在处理，等它这一轮做完" : null, questions }}
        docs={["intent.md"]}
        busy={scope.running}
        onResolve={resolve}
        onAllSuggested={() => void resolveSuggested()}
      />
      <DocView
        title="需求文档"
        file="intent.md"
        note="和 AI 聊出来的草稿"
        text={doc.value ?? (doc.loading ? "" : null)}
        baseline={path ? discussion.baseline(path) : undefined}
        onClearMarks={path ? () => discussion.forget(path) : undefined}
        extra={
          <button className="btn" onClick={() => void upload()} title="选一份 Markdown 或纯文本的需求文档，交给 AI 整理成这份 intent.md">
            上传已有的需求文档
          </button>
        }
      />
      {pickError && <p className="small check-bad">读不了那份文档：{pickError}</p>}

      {confirm === "discard" && (
        <Confirm
          title={`丢弃草稿 ${id}？`}
          lines={["删掉这份草稿的目录（需求文档、成功标准）。不留下变更，也不能恢复；和 AI 聊的记录留在引擎的记录里。"]}
          confirm="丢弃草稿"
          danger
          onConfirm={() => void discard()}
          onCancel={() => setConfirm(null)}
        />
      )}
      {confirm === "hand-in" && (
        <Confirm
          title="创建并批准"
          lines={[
            "一次做完：建变更、放进这份需求文档、提交需求阶段、用你的密钥签名批准。签名绑定这时的文档内容。",
            "之后 AI 接着写功能方案（minor 通道是技术方案）。草稿交了就删掉。",
          ]}
          confirm="创建并批准（签名）"
          busy={!handInArgs || (changedLane && other.value?.ready === false)}
          onConfirm={() => void handIn()}
          onCancel={() => setConfirm(null)}
        >
          <fieldset className="choices">
            <legend className="small">通道（草稿里写的是 {draft.lane ?? "—"}；AI 在讨论里给的建议看右栏）</legend>
            {DRAFT_LANES.map((l) => (
              <label key={l} className={lane === l ? "choice on" : "choice"}>
                <input type="radio" name="hand-in-lane" value={l} checked={lane === l} onChange={() => setLane(l)} />
                {LANE_NOTES[l]}
              </label>
            ))}
          </fieldset>
          {changedLane && (
            <>
              <label className="field">
                <span className="small">为什么改成 {lane}（记进审批记录：人指定，草稿建议 {draft.lane}）</span>
                <textarea rows={2} value={reason} onChange={(e) => setReason(e.target.value)} />
              </label>
              {other.loading && <p className="small muted">正在按 {lane} 核对……</p>}
              {other.value && !other.value.ready && <p className="small check-bad">按 {lane} 核对不过：{other.value.problems.join("；") || "见上面的核对"}</p>}
              {other.value?.ready && <p className="small check-ok">按 {lane} 核对通过。</p>}
              {other.error != null && <p className="small check-bad">{engineSays(other.error)}</p>}
            </>
          )}
        </Confirm>
      )}
    </>
  );
}
