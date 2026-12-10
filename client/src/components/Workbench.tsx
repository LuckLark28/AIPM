// 主窗口：左栏；右边从上到下是标签栏、一行提示、页面和右栏（docs/design/03-workbench.md 第 2 节）。
import { useEffect, useMemo, useRef, useState } from "react";
import { errorText, type EngineApi } from "../engine/api";
import type { ConfigGet, ConnectOutcome, History } from "../engine/types";
import { useActions } from "../hooks/useActions";
import { useAsync } from "../hooks/useAsync";
import { useMediaQuery } from "../hooks/useMediaQuery";
import { say, useDiscussion } from "../hooks/useDiscussion";
import { useOnboard, useRemembered } from "../hooks/useOnboard";
import { useProjectData } from "../hooks/useProjectData";
import { useSigning } from "../hooks/useSigning";
import { dispatcherView } from "../model/dispatcher";
import { buildGroups, isLive, type EntryTone } from "../model/groups";
import { onboardNotice } from "../model/onboard";
import { overviewRows } from "../model/overview";
import { setupArgv } from "../model/setup";
import { activateTab, activeTab, closeTab, EMPTY_TABS, moveTab, openTab, setReview, showOverview, tabKey, type Tab, type TabRef, type TabsState } from "../model/tabs";
import { isMac } from "../platform";
import ArchiveView from "./ArchiveView";
import CandidatesView, { isCandidate } from "./CandidatesView";
import CandidateView from "./CandidateView";
import ChangeView from "./ChangeView";
import DiscussionPane from "./DiscussionPane";
import DraftView from "./DraftView";
import HistoryView from "./HistoryView";
import ItemView from "./ItemView";
import LeftColumn from "./LeftColumn";
import NewDraftDialog, { type NewDraft } from "./NewDraftDialog";
import NoticeBar from "./NoticeBar";
import OnboardBar from "./OnboardBar";
import OverviewView from "./OverviewView";
import { AsideContext } from "./PageHead";
import RightColumn, { type Pane } from "./RightColumn";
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
  // 窗口窄的时候右栏盖在页面上，默认收着，开关不记
  const narrow = useMediaQuery("(max-width: 1139px)");
  const [narrowOpen, setNarrowOpen] = useState(false);
  const [pane, setPane] = useState<Pane>("chat");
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
    setNarrowOpen(true);
    setPane("chat");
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
    if (r.kind === "archive") return "已上线、暂缓和废弃";
    if (r.kind === "history") return `历史：${data.changes.find((c) => c.change_id === r.id)?.title ?? r.id}`;
    if (r.kind === "settings") return "设置";
    return items.find((i) => i.key === r.key)?.title ?? "事项";
  }

  /** 标签上的状态点：和左栏同一条的一样；已上线的绿点 */
  function tone(t: Tab): EntryTone | "ok" | null {
    const r = t.ref;
    if (r.kind === "settings" || r.kind === "archive" || r.kind === "history") return null;
    const mine = [...groups.waiting, ...groups.working, ...groups.drafts].filter((e) => tabKey(e.ref) === t.key);
    if (mine.length) return mine.some((e) => e.tone === "bad") ? "bad" : mine[0].tone;
    const c = r.kind === "change" ? data.changes.find((x) => x.change_id === r.id) : undefined;
    return c && c.state !== "cancelled" && !c.suspended && isLive(c) ? "ok" : "none";
  }

  function open(ref: TabRef, item?: string) {
    setTabs((t) => openTab(t, ref));
    if (item) setFocusItem((f) => ({ item, n: (f?.n ?? 0) + 1 }));
  }

  function body(t: Tab | null) {
    if (!t) return <OverviewView engine={engine} project={project} version={data.version} rows={overviewRows(groups, data.changes, data.drafts, items)} onOpen={open} />;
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
          onHistory={() => open({ kind: "history", id: r.id })}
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
    if (r.kind === "history")
      return (
        <HistoryView
          key={t.key}
          engine={engine}
          project={project}
          id={r.id}
          title={data.changes.find((c) => c.change_id === r.id)?.title ?? r.id}
          version={data.version}
          onBack={() => open({ kind: "change", id: r.id })}
        />
      );
    if (r.kind === "archive") return <ArchiveView groups={groups} group={r.group} actions={actions} onGroup={(group) => open({ kind: "archive", group })} onOpen={open} />;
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

  const asideAvailable = data.loaded && (activeChange != null || !!draftId || !!candidateId);
  const asideOpen = narrow ? narrowOpen : !collapsed;
  const toggleAside = () => (narrow ? setNarrowOpen(!narrowOpen) : setCollapsed(!collapsed));

  // 快捷键：新建需求、设置、右栏。有确认框或者表单开着时不响应；批准这样要签名的没有快捷键，只能点按钮
  const shortcuts = useRef<(e: KeyboardEvent) => void>(() => undefined);
  shortcuts.current = (e) => {
    if (!(isMac ? e.metaKey : e.ctrlKey) || e.shiftKey || document.querySelector('[role="dialog"]')) return;
    const run = e.altKey ? (e.code === "Digit0" && asideAvailable ? toggleAside : null) : e.key === "n" ? () => setNewDraft(true) : e.key === "," ? openSettings : null;
    if (!run) return;
    e.preventDefault();
    run();
  };
  useEffect(() => {
    const on = (e: KeyboardEvent) => shortcuts.current(e);
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, []);

  const schedulerOff = task.value != null && !task.value.active && task.value.state !== "unsupported" && tab?.ref.kind !== "settings";

  return (
    <AsideContext.Provider value={{ available: asideAvailable, open: asideOpen, toggle: toggleAside }}>
      <div className="workbench">
        <LeftColumn
          projectName={projectName(project)}
          groups={groups}
          activeKey={tabs.active}
          archive={tab?.ref.kind === "archive" ? tab.ref.group : null}
          dispatcher={dispatcher}
          onOpen={open}
          onOverview={() => setTabs(showOverview)}
          onSwitchProject={onSwitchProject}
          onNew={() => setNewDraft(true)}
        />
        <div className="main-col">
          <TabBar
            tabs={tabs.tabs}
            active={tabs.active}
            title={title}
            tone={tone}
            onActivate={(k) => setTabs((t) => activateTab(t, k))}
            onClose={(k) => setTabs((t) => closeTab(t, k))}
            onMove={(k, to) => setTabs((t) => moveTab(t, k, to))}
          >
            {engine.mode === "mock" && (
              <span className="tag plain" title="浏览器预览（mock 模式）：数据来自 src/mock/fixtures，是示例项目上真实引擎的输出。按钮和确认框都能点开，但写操作不会执行。">
                浏览器预览
              </span>
            )}
          </TabBar>
          <div className="strips">
            {errors.length > 0 && <NoticeBar label="读取出错" tone="danger" title="读取引擎状态出错，显示的是上一次读到的" lines={[...errors, ...(engineCmd ? [`引擎命令：${engineCmd}`] : [])]} />}
            {dispatcher.tone !== "ok" && data.loaded && !notice?.coversDispatcher && (
              <NoticeBar label="调度器" tone="warn" title={dispatcher.text} lines={dispatcher.detail ? [dispatcher.detail] : []}>
                {schedulerOff && (
                  <button className="btn" onClick={openSettings}>
                    去设置
                  </button>
                )}
              </NoticeBar>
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
          </div>
          <div className="page-row">
            <main className="page">{data.loaded ? body(tab) : <div className="placeholder">正在读取项目……</div>}</main>
            {asideAvailable && (
              <RightColumn
                open={asideOpen}
                pane={pane}
                onPane={setPane}
                change={activeChange}
                items={items}
                events={history.value}
                onHistory={() => changeId && open({ kind: "history", id: changeId })}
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
            )}
          </div>
        </div>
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
    </AsideContext.Provider>
  );
}
