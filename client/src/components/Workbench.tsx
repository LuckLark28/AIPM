// 主窗口：左栏需求列表、中栏标签页和文档、右栏动态（docs/design/03-workbench.md 第 2 节）。
import { useEffect, useMemo, useState } from "react";
import { errorText, type EngineApi } from "../engine/api";
import type { ConfigGet, ConnectOutcome, History } from "../engine/types";
import { useActions } from "../hooks/useActions";
import { useAsync } from "../hooks/useAsync";
import { say, useDiscussion } from "../hooks/useDiscussion";
import { useOnboard, useRemembered } from "../hooks/useOnboard";
import { useProjectData } from "../hooks/useProjectData";
import { useSigning } from "../hooks/useSigning";
import { dispatcherView } from "../model/dispatcher";
import { buildGroups } from "../model/groups";
import { onboardNotice } from "../model/onboard";
import { setupArgv } from "../model/setup";
import { activateTab, activeTab, closeTab, EMPTY_TABS, openTab, setReview, type Tab, type TabRef, type TabsState } from "../model/tabs";
import CandidatesView, { isCandidate } from "./CandidatesView";
import CandidateView from "./CandidateView";
import ChangeView from "./ChangeView";
import DiscussionPane from "./DiscussionPane";
import DraftView from "./DraftView";
import ItemView from "./ItemView";
import LeftColumn from "./LeftColumn";
import NewDraftDialog, { type NewDraft } from "./NewDraftDialog";
import OnboardBar from "./OnboardBar";
import RightColumn from "./RightColumn";
import SettingsView from "./SettingsView";
import SigningNotice from "./SigningNotice";
import TabBar from "./TabBar";

const RIGHT_KEY = "aipm.workbench.rightCollapsed"; // 窗口状态：右栏收起没有

function projectName(path: string): string {
  return path.split("/").filter(Boolean).pop() ?? path;
}

interface Props {
  engine: EngineApi;
  project: string;
  /** 打开时自动接入的结果 */
  opened: ConnectOutcome;
  onSwitchProject: () => void;
  /** 去令牌页 */
  onToken: () => void;
}

export default function Workbench({ engine, project, opened, onSwitchProject, onToken }: Props) {
  const data = useProjectData(engine, project);
  const actions = useActions(engine, project, data.refresh);
  const [tabs, setTabs] = useState<TabsState>(EMPTY_TABS);
  const [collapsed, setCollapsed] = useState(() => localStorage.getItem(RIGHT_KEY) === "1");
  const [engineCmd, setEngineCmd] = useState("");

  useEffect(() => {
    localStorage.setItem(RIGHT_KEY, collapsed ? "1" : "0");
  }, [collapsed]);
  useEffect(() => {
    void engine.engineCommand().then(setEngineCmd, () => undefined);
  }, [engine]);

  const groups = useMemo(() => buildGroups(data.inbox, data.changes, data.drafts), [data.inbox, data.changes, data.drafts]);
  const items = data.inbox?.items ?? [];
  // 定时任务装没装、启用没有（第 7 节的第一个条件）：命令层向系统查询；浏览器预览里查不了，只看调度记录
  const task = useAsync(async () => (engine.mode === "tauri" ? engine.scheduleStatus(project) : null), [engine, project, data.version]);
  const now = data.inbox?.at ?? new Date().toISOString();
  const dispatcher = dispatcherView(data.inbox?.dispatcher, now, task.value);
  const tab = activeTab(tabs);
  const changeId = tab?.ref.kind === "change" ? tab.ref.id : null;
  const draftId = tab?.ref.kind === "draft" ? tab.ref.id : null;
  const activeChange = changeId ? data.changes.find((c) => c.change_id === changeId) ?? null : null;
  const candidateId = tab?.ref.kind === "candidate" ? tab.ref.id : null;
  const discussion = useDiscussion(engine, project, changeId ?? draftId ?? candidateId);
  const [settingsChanged, setSettingsChanged] = useState(0);
  const onboard = useOnboard(engine, project, opened, data.version, settingsChanged, () => void data.refresh());
  const [seen, setSeen] = useRemembered(`aipm.workbench.onboardSeen:${project}`);
  const notice = data.loaded
    ? onboardNotice({ show: onboard.show, stop: onboard.stop, busy: onboard.busy, task: task.value, dispatcher: data.inbox?.dispatcher ?? null, now, seen })
    : null;
  const initialized = onboard.show?.state === "done"; // 做完之后才看要不要问变异检查
  const cfg = useAsync(async () => (initialized ? engine.run<ConfigGet>(project, setupArgv.configGet()) : null), [engine, project, initialized, data.version]);
  const signing = useSigning(engine, project, !onboard.busy, data.version, settingsChanged + actions.failures, () => void data.refresh());
  const [focusItem, setFocusItem] = useState<{ item: string; n: number } | null>(null);
  const [focus, setFocus] = useState(0);
  const [newDraft, setNewDraft] = useState(false);

  /** 点了“先和 AI 讨论”“接着和 AI 聊”：展开右栏，光标放进输入框 */
  function openDiscussion() {
    setCollapsed(false);
    setFocus((n) => n + 1);
  }

  async function createDraft(d: NewDraft) {
    const out = await actions.run("new-draft", "新建草稿", d.args);
    const id = out?.ok ? String(out.output.draft?.id ?? "") : "";
    if (!id) return; // 引擎的原话显示在对话框里
    setNewDraft(false);
    actions.dismiss("new-draft");
    await data.refresh();
    setTabs((t) => openTab(t, { kind: "draft", id }));
    openDiscussion();
    await say(engine, project, id, d.first);
  }

  // 打开第一件等你处理的事，省一次点击
  useEffect(() => {
    if (data.loaded && tabs.tabs.length === 0 && groups.waiting[0]) setTabs((t) => (t.tabs.length ? t : openTab(t, groups.waiting[0].ref)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data.loaded]);

  const history = useAsync(
    async () => (changeId ? (await engine.run<History>(project, ["history", "--change", changeId])).events : null),
    [engine, project, changeId, data.version],
    changeId ?? "",
  );

  function title(t: Tab): string {
    const r = t.ref;
    if (r.kind === "change") return data.changes.find((c) => c.change_id === r.id)?.title ?? r.id;
    if (r.kind === "draft") return data.drafts.find((d) => d.id === r.id)?.title ?? r.id;
    if (r.kind === "candidates") return "新需求建议";
    if (r.kind === "candidate") return items.find((i) => i.detail?.candidate_id === r.id)?.title ?? r.id;
    if (r.kind === "settings") return "设置";
    return items.find((i) => i.key === r.key)?.title ?? "事项";
  }

  function body(t: Tab | null) {
    if (!t) return <div className="placeholder">从左边选一个需求。</div>;
    const r: TabRef = t.ref;
    if (r.kind === "change") {
      const change = data.changes.find((c) => c.change_id === r.id);
      if (!change) return <div className="placeholder">找不到 {r.id}。</div>;
      return (
        <ChangeView
          key={t.key}
          engine={engine}
          project={project}
          change={change}
          items={items}
          events={history.value}
          reviewing={t.reviewStage}
          version={data.version}
          actions={actions}
          onReview={(s) => setTabs((x) => setReview(x, t.key, s))}
          discussion={discussion}
          onDiscuss={openDiscussion}
          onSettings={() => setTabs((x) => openTab(x, { kind: "settings" }))}
          focus={focusItem}
        />
      );
    }
    if (r.kind === "draft") {
      const draft = data.drafts.find((d) => d.id === r.id);
      return draft ? (
        <DraftView
          key={t.key}
          engine={engine}
          project={project}
          draft={draft}
          version={data.version}
          actions={actions}
          discussion={discussion}
          onDiscuss={openDiscussion}
          onCreated={(cid) => {
            void data.refresh().then(() => setTabs((x) => openTab(closeTab(x, t.key), { kind: "change", id: cid })));
          }}
          onDiscarded={() => setTabs((x) => closeTab(x, t.key))}
        />
      ) : (
        <div className="placeholder">草稿 {r.id} 已经不在了（交给了引擎，或者丢弃了）。</div>
      );
    }
    if (r.kind === "candidates") return <CandidatesView items={items} actions={actions} onOpen={(id) => setTabs((x) => openTab(x, { kind: "candidate", id }))} />;
    if (r.kind === "candidate")
      return (
        <CandidateView
          key={t.key}
          engine={engine}
          project={project}
          id={r.id}
          items={items}
          version={data.version}
          actions={actions}
          discussion={discussion}
          onDiscuss={openDiscussion}
          onBack={() => setTabs((x) => openTab(x, { kind: "candidates" }))}
          onOpen={(id) => setTabs((x) => openTab(x, { kind: "candidate", id }))}
          onApproved={(cid) => void data.refresh().then(() => setTabs((x) => openTab(closeTab(x, t.key), { kind: "change", id: cid })))}
        />
      );
    if (r.kind === "settings")
      return (
        <SettingsView engine={engine} project={project} projectName={projectName(project)} version={data.version} identity={signing.identity} onboard={onboard.show} onChanged={() => setSettingsChanged((n) => n + 1)} />
      );
    return <ItemView key={r.key} itemKey={r.key} item={items.find((i) => i.key === r.key) ?? null} actions={actions} />;
  }

  const errors = [...data.errors, ...(onboard.error ? [onboard.error] : [])].map(errorText);
  const openSettings = () => setTabs((t) => openTab(t, { kind: "settings" }));

  return (
    <div className="workbench">
      <LeftColumn
        projectName={projectName(project)}
        groups={groups}
        activeKey={tabs.active}
        dispatcher={dispatcher}
        onOpen={(ref, item) => {
          setTabs((t) => openTab(t, ref));
          if (item) setFocusItem((f) => ({ item, n: (f?.n ?? 0) + 1 }));
        }}
        onSwitchProject={onSwitchProject}
        onNew={() => setNewDraft(true)}
      />
      <main className="middle">
        {engine.mode === "mock" && (
          <p className="mock-note">浏览器预览（mock 模式）：数据来自 src/mock/fixtures，是示例项目上真实引擎的输出。按钮和确认框都能点开，但写操作不会执行。</p>
        )}
        {errors.length > 0 && (
          <div className="global-alert danger">
            读取引擎状态出错（显示的是上一次读到的）：{errors.join("\n")}
            {engineCmd ? `\n引擎命令：${engineCmd}` : ""}
          </div>
        )}
        {dispatcher.tone !== "ok" && data.loaded && !notice?.coversDispatcher && (
          <div className="global-alert warn">
            {dispatcher.text}
            {dispatcher.detail ? `。${dispatcher.detail}` : ""}
            {task.value && !task.value.active && task.value.state !== "unsupported" && tab?.ref.kind !== "settings" && (
              <>
                {" "}
                <button className="link" onClick={openSettings}>
                  去设置
                </button>
              </>
            )}
          </div>
        )}
        <OnboardBar
          notice={notice}
          onboard={onboard}
          project={project}
          cfg={cfg.value}
          actions={actions}
          onSettings={openSettings}
          onToken={onToken}
          onClose={() => setSeen(onboard.show?.finished_at ?? "")}
        />
        <SigningNotice signing={signing} onSettings={openSettings} />
        <TabBar tabs={tabs.tabs} active={tabs.active} title={title} onActivate={(k) => setTabs((t) => activateTab(t, k))} onClose={(k) => setTabs((t) => closeTab(t, k))} />
        {data.loaded ? body(tab) : <div className="placeholder">正在读取项目……</div>}
      </main>
      <RightColumn
        collapsed={collapsed}
        onToggle={() => setCollapsed(!collapsed)}
        events={history.value}
        hasChange={!!changeId}
        isDraft={!!draftId || !!candidateId}
        error={history.error ? errorText(history.error) : null}
        discussion={
          (draftId && data.drafts.some((d) => d.id === draftId)) ||
          (candidateId && (items.some((i) => isCandidate(i) && i.detail?.candidate_id === candidateId) || discussion.state.entries.length > 0)) ||
          (activeChange && (activeChange.discuss || discussion.state.entries.length > 0)) ? (
            <DiscussionPane
              key={draftId ?? candidateId ?? changeId}
              kind={draftId ? "draft" : candidateId ? "candidate" : "change"}
              target={(draftId ?? candidateId ?? changeId) as string}
              discussion={discussion}
              offer={activeChange?.discuss ?? null}
              focus={focus}
              mock={engine.mode === "mock"}
            />
          ) : null
        }
      />
      {newDraft && (
        <NewDraftDialog
          engine={engine}
          scope={actions.state("new-draft")}
          onCreate={(d) => void createDraft(d)}
          onCancel={() => {
            setNewDraft(false);
            actions.dismiss("new-draft");
          }}
        />
      )}
    </div>
  );
}
