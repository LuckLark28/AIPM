// 已上线、暂缓、废弃的需求（画布 Archive）：一个标签页，分三组。暂缓的可以直接恢复，确认框和命令跟需求页的一样。
import { useState } from "react";
import type { ChangeStatus } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import { dialogArgs, dialogFor } from "../model/actions";
import type { Groups } from "../model/groups";
import { stageName } from "../model/labels";
import type { ArchiveGroup, TabRef } from "../model/tabs";
import { clock } from "../model/time";
import Dialog from "./Dialog";
import PageHead, { Lane } from "./PageHead";
import { ResultBox } from "./setup/parts";

const GROUPS: [ArchiveGroup, string][] = [
  ["live", "已上线"],
  ["suspended", "暂缓"],
  ["cancelled", "废弃"],
];

function liveText(c: ChangeStatus): string {
  const all = Object.values(c.outcome?.criteria ?? {});
  const state = c.state === "done" ? "完成" : "上线观察中";
  return all.length ? `${state}，成功标准达成 ${all.filter((v) => v === "met").length}/${all.length}` : state;
}

interface Props {
  groups: Groups;
  group: ArchiveGroup;
  actions: Actions;
  onGroup: (g: ArchiveGroup) => void;
  onOpen: (ref: TabRef) => void;
}

export default function ArchiveView({ groups, group, actions, onGroup, onOpen }: Props) {
  const [resuming, setResuming] = useState<ChangeStatus | null>(null);
  const [last, setLast] = useState<string | null>(null);
  const list = groups[group];
  const spec = resuming && dialogFor("resume", resuming);
  return (
    <>
      <PageHead
        title="已上线、暂缓和废弃"
        ruled
        lead={
          <div className="seg" role="group" aria-label="分组">
            {GROUPS.map(([g, label]) => (
              <button key={g} aria-pressed={group === g} onClick={() => onGroup(g)}>
                {label} {groups[g].length}
              </button>
            ))}
          </div>
        }
      />
      <div className="page-body overview">
        {last && <ResultBox scope={actions.state(last)} onDismiss={() => (actions.dismiss(last), setLast(null))} />}
        {list.length > 0 && (
          <table className="table hover">
            <colgroup>
              <col style={{ width: "30%" }} />
              <col className="wide-only" style={{ width: 92 }} />
              <col style={{ width: 78 }} />
              {group !== "live" && <col style={{ width: 92 }} />}
              <col />
              {group === "suspended" ? <col style={{ width: 92 }} /> : <col className="wide-only" style={{ width: 148 }} />}
            </colgroup>
            <thead>
              <tr>
                <th scope="col">需求</th>
                <th scope="col" className="wide-only">变更号</th>
                <th scope="col">通道</th>
                {group !== "live" && <th scope="col">停在</th>}
                <th scope="col">{group === "live" ? "状态" : "原因"}</th>
                {group === "suspended" ? (
                  <th scope="col" aria-label="操作" />
                ) : (
                  <th scope="col" className="num wide-only">
                    最后更新
                  </th>
                )}
              </tr>
            </thead>
            <tbody>
              {list.map((c) => {
                const running = c.running_sessions?.length ?? 0;
                return (
                  <tr key={c.change_id} onClick={() => onOpen({ kind: "change", id: c.change_id })}>
                    <th scope="row">
                      <button className="title-link" title={`${c.title}（${c.change_id}）`}>
                        {c.title}
                      </button>
                    </th>
                    <td className="muted wide-only">{c.change_id}</td>
                    <td>
                      <Lane lane={c.lane} />
                    </td>
                    {group !== "live" && <td>{stageName(c.stage)}</td>}
                    <td>
                      {group === "live" ? liveText(c) : c.blocked_reason ?? ""}
                      {group === "suspended" && running > 0 && <p className="tiny muted">收尾中：还有 {running} 个会话在跑，跑完就停</p>}
                    </td>
                    {group === "suspended" ? (
                      <td className="num">
                        <button
                          className="btn"
                          disabled={actions.state(c.change_id).running != null}
                          onClick={(e) => {
                            e.stopPropagation();
                            setResuming(c);
                          }}
                        >
                          恢复…
                        </button>
                      </td>
                    ) : (
                      <td className="muted num nowrap wide-only">{clock(c.updated_at)}</td>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
        {!list.length && <p className="placeholder">这一组没有需求。</p>}
      </div>
      {resuming && spec && (
        <Dialog
          spec={spec}
          toArgs={(text, choice) => dialogArgs(spec, resuming, text, choice)}
          onCancel={() => setResuming(null)}
          onConfirm={(args) => {
            setLast(resuming.change_id);
            setResuming(null);
            void actions.run(resuming.change_id, "恢复", args);
          }}
        />
      )}
    </>
  );
}
