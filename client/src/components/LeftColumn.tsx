// 左栏：总览和需求列表（docs/design/03-workbench.md 第 2 节；画布 Sidebar）。一条一行：状态点、标题、几个字的状态，全文在鼠标提示里。
import type { DispatcherView } from "../model/dispatcher";
import type { Groups, ListEntry } from "../model/groups";
import { tabKey, type ArchiveGroup, type TabRef } from "../model/tabs";
import { key } from "../platform";

interface Props {
  projectName: string;
  groups: Groups;
  /** null 是在看总览 */
  activeKey: string | null;
  /** 在看已上线、暂缓、废弃的哪一组 */
  archive: ArchiveGroup | null;
  dispatcher: DispatcherView;
  /** item：等你处理的哪一件事（打开需求之后滚到它的内容） */
  onOpen: (ref: TabRef, item?: string) => void;
  onOverview: () => void;
  onSwitchProject: () => void;
  onNew: () => void;
}

const SETTINGS: TabRef = { kind: "settings" };

function Entry({ e, active, onOpen }: { e: ListEntry; active: boolean; onOpen: Props["onOpen"] }) {
  return (
    <button className="entry" aria-current={active ? "page" : undefined} title={`${e.title}：${e.subtitle}`} onClick={() => onOpen(e.ref, e.item)}>
      <span aria-hidden="true" className={`dot ${e.tone}`} />
      <span className="grow ellipsis">{e.title}</span>
      <span className="s">{e.short}</span>
    </button>
  );
}

function Group({ label, n, list, activeKey, onOpen, empty }: { label: string; n: number; list: ListEntry[]; activeKey: string | null; onOpen: Props["onOpen"]; empty?: string }) {
  if (!list.length && !empty) return null;
  return (
    <section aria-label={label}>
      <h2 className="group-title">
        <span>{label}</span>
        <span>{n}</span>
      </h2>
      {list.map((e) => (
        <Entry key={e.id} e={e} active={activeKey === tabKey(e.ref)} onOpen={onOpen} />
      ))}
      {!list.length && <p className="empty-line">{empty}</p>}
    </section>
  );
}

const ARCHIVE: [ArchiveGroup, string][] = [
  ["live", "已上线"],
  ["suspended", "暂缓"],
  ["cancelled", "废弃"],
];

export default function LeftColumn({ projectName, groups, activeKey, archive, dispatcher, onOpen, onOverview, onSwitchProject, onNew }: Props) {
  return (
    <nav className="left" aria-label="需求">
      <div className="left-head" data-tauri-drag-region>
        <button className="btn icon project" onClick={onSwitchProject} aria-label={`${projectName}，切换项目`} title="切换项目">
          <span className="ellipsis">{projectName}</span>
          <svg aria-hidden="true" width="8" height="10" viewBox="0 0 8 10" fill="none" stroke="currentColor" strokeWidth="1.4">
            <path d="M1.5 3.5 4 1l2.5 2.5M1.5 6.5 4 9l2.5-2.5" />
          </svg>
        </button>
        <span className="grow" data-tauri-drag-region style={{ alignSelf: "stretch" }} />
        <button className="btn icon" onClick={onNew} aria-label="新建需求" title={`新建需求 ${key("N")}`}>
          <svg aria-hidden="true" width="15" height="15" viewBox="0 0 15 15" fill="none" stroke="currentColor" strokeWidth="1.4">
            <path d="M7 2H3a1 1 0 0 0-1 1v9a1 1 0 0 0 1 1h9a1 1 0 0 0 1-1V8M6 9l.5-2.2L12 1.3 13.7 3 8.2 8.5z" />
          </svg>
        </button>
      </div>

      <div className="left-list">
        <button className="entry" aria-current={activeKey === null ? "page" : undefined} onClick={onOverview}>
          <svg aria-hidden="true" width="13" height="13" viewBox="0 0 13 13" fill="none" stroke="currentColor" strokeWidth="1.3">
            <path d="M1 2.5h11M1 6.5h11M1 10.5h11M4.5 2.5v8" />
          </svg>
          <span className="grow ellipsis">总览</span>
        </button>
        <Group label="等你处理" n={groups.waitingCount} list={groups.waiting} activeKey={activeKey} onOpen={onOpen} empty="现在没有事等你。" />
        <Group label="AI 在做" n={groups.working.length} list={groups.working} activeKey={activeKey} onOpen={onOpen} />
        <Group label="草稿" n={groups.drafts.length} list={groups.drafts} activeKey={activeKey} onOpen={onOpen} />
        <div style={{ height: 12 }} />
        {ARCHIVE.map(([group, label]) => (
          <button
            key={group}
            className="entry quiet"
            aria-current={archive === group ? "page" : undefined}
            disabled={!groups[group].length}
            onClick={() => onOpen({ kind: "archive", group })}
          >
            <span className="grow ellipsis">{label}</span>
            <span className="s">{groups[group].length}</span>
          </button>
        ))}
      </div>

      <div className="left-foot">
        <span aria-hidden="true" className={`dot ${dispatcher.tone}`} />
        <span className="grow ellipsis" title={[dispatcher.text, dispatcher.detail].filter(Boolean).join("。")}>
          {dispatcher.text}
        </span>
        <button className="btn icon" aria-label="设置" title={`设置 ${key(",")}`} aria-current={activeKey === tabKey(SETTINGS) ? "page" : undefined} onClick={() => onOpen(SETTINGS)}>
          <svg aria-hidden="true" width="14" height="14" viewBox="0 0 14 14" fill="none" stroke="currentColor" strokeWidth="1.3">
            <path d="M1 4h7M11 4h2M1 10h2M6 10h7" />
            <circle cx="9.5" cy="4" r="1.5" />
            <circle cx="4.5" cy="10" r="1.5" />
          </svg>
        </button>
      </div>
    </nav>
  );
}
