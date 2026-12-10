// 左栏：需求列表（docs/design/03-workbench.md 第 2 节；画布 Main.dc.html 的 nav）。
import { useState } from "react";
import type { ChangeStatus } from "../engine/types";
import type { DispatcherView } from "../model/dispatcher";
import type { Groups, ListEntry } from "../model/groups";
import { NOT_YET, stageName } from "../model/labels";
import { tabKey, type TabRef } from "../model/tabs";

interface Props {
  projectName: string;
  groups: Groups;
  activeKey: string | null;
  dispatcher: DispatcherView;
  /** item：等你处理的哪一件事（打开需求之后滚到它的卡片） */
  onOpen: (ref: TabRef, item?: string) => void;
  onSwitchProject: () => void;
  onNew: () => void;
}

const SETTINGS: TabRef = { kind: "settings" };

function Entry({ e, active, tone, onOpen }: { e: ListEntry; active: boolean; tone?: string; onOpen: Props["onOpen"] }) {
  return (
    <button className="entry" aria-current={active ? "page" : undefined} onClick={() => onOpen(e.ref, e.item)}>
      <span className="t">{e.title}</span>
      <span className={`s ${e.urgent ? "urgent" : tone ?? ""}`}>{e.subtitle}</span>
    </button>
  );
}

function Archive({ label, list, activeKey, onOpen, sub }: { label: string; list: ChangeStatus[]; activeKey: string | null; onOpen: (r: TabRef) => void; sub: (c: ChangeStatus) => string }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button className="archive-link" aria-expanded={open} onClick={() => setOpen(!open)} disabled={!list.length}>
        <span>{label}</span>
        <span>{list.length}</span>
      </button>
      {open &&
        list.map((c) => {
          const ref: TabRef = { kind: "change", id: c.change_id };
          return <Entry key={c.change_id} e={{ id: c.change_id, ref, title: c.title, subtitle: sub(c) }} active={activeKey === tabKey(ref)} onOpen={onOpen} />;
        })}
    </>
  );
}

export default function LeftColumn({ projectName, groups, activeKey, dispatcher, onOpen, onSwitchProject, onNew }: Props) {
  const isActive = (e: ListEntry) => activeKey === tabKey(e.ref);
  return (
    <nav className="left" aria-label="需求列表">
      <button className="project" onClick={onSwitchProject} title="回到项目选择">
        {projectName} <span>切换项目</span>
      </button>
      <button className="btn primary" onClick={onNew} style={{ width: "100%" }}>
        ＋ 新建需求
      </button>

      <div className="group">
        <div className="group-title waiting">
          等你处理 <span className="count-pill">{groups.waitingCount}</span>
        </div>
        {groups.waiting.map((e) => (
          <Entry key={e.id} e={e} active={isActive(e)} tone="waiting" onOpen={onOpen} />
        ))}
        {!groups.waiting.length && <p className="empty-line">现在没有事等你。</p>}
      </div>

      <div className="group">
        <div className="group-title">AI 在做 · {groups.working.length}</div>
        {groups.working.map((e) => (
          <Entry key={e.id} e={e} active={isActive(e)} onOpen={onOpen} />
        ))}
      </div>

      <div className="group">
        <div className="group-title">草稿 · {groups.drafts.length}</div>
        {groups.drafts.map((e) => (
          <Entry key={e.id} e={e} active={isActive(e)} onOpen={onOpen} />
        ))}
      </div>

      <div className="group" style={{ gap: 2 }}>
        <Archive label="已上线" list={groups.live} activeKey={activeKey} onOpen={onOpen} sub={(c) => (c.state === "done" ? "已关闭" : `${stageName(c.stage)}中`)} />
        <Archive label="暂缓" list={groups.suspended} activeKey={activeKey} onOpen={onOpen} sub={(c) => `停在${stageName(c.stage)}`} />
        <Archive label="废弃" list={groups.cancelled} activeKey={activeKey} onOpen={onOpen} sub={(c) => `在${stageName(c.stage)}阶段废弃`} />
      </div>

      <div className="left-foot">
        <span style={{ display: "flex", alignItems: "center", gap: 8 }} title={dispatcher.detail ?? undefined}>
          <span aria-hidden="true" className={`dot ${dispatcher.tone}`} />
          {dispatcher.text}
        </span>
        {dispatcher.tone !== "ok" && dispatcher.detail && <span>{dispatcher.detail}</span>}
        <div className="foot-links">
          <button disabled title={NOT_YET}>
            系统健康
          </button>
          <button aria-current={activeKey === tabKey(SETTINGS) ? "page" : undefined} onClick={() => onOpen(SETTINGS)}>
            设置
          </button>
        </div>
      </div>
    </nav>
  );
}
