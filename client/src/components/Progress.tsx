// 开发和上线之后的进展（画布 Develop、Observe）：在跑的会话、任务、测试，成功标准的结论，引擎执行过的发布。全部来自 aipm status，没有的不显示。
import type { ReactNode } from "react";
import type { ChangeStatus } from "../engine/types";
import { roleName } from "../model/discussion";
import { clock } from "../model/time";

const TASK: Record<string, [string, string]> = { pending: ["没开始", "muted"], in_progress: ["进行中", ""], blocked: ["卡住了", "tone-warn"], done: ["✓ 完成", "tone-ok"] };
const TEST: Record<string, [string, string]> = {
  pending: ["还没写", "muted"],
  written: ["写好了", ""],
  passing: ["✓ 通过", "tone-ok"],
  failing: ["没通过", "tone-danger"],
  disputed: ["有争议", "tone-warn"],
};
const OUTCOME: Record<string, [string, string]> = { met: ["✓ 达成", "tone-ok"], not_met: ["✗ 没达成", "tone-danger"], not_evaluated: ["还没评估", "muted"] };
const RELEASE: Record<string, string> = { deploy: "发布", verify: "发布后检查", rollback: "回滚" };

function Block({ title, note, heads, widths, children }: { title: string; note?: string; heads: string[]; widths: (number | undefined)[]; children: ReactNode }) {
  return (
    <section className="block">
      <h2>
        {title} {note && <span className="tiny muted">{note}</span>}
      </h2>
      <table className="table hover">
        <colgroup>
          {widths.map((w, i) => (
            <col key={i} style={w ? { width: w } : undefined} />
          ))}
        </colgroup>
        <thead>
          <tr>
            {heads.map((h) => (
              <th key={h} scope="col">
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </section>
  );
}

const State = ({ map, value }: { map: Record<string, [string, string]>; value: string }) => <td className={map[value]?.[1]}>{map[value]?.[0] ?? value}</td>;

export default function Progress({ change, stage }: { change: ChangeStatus; stage: string }) {
  const tasks = Object.entries(change.tasks ?? {});
  const tests = Object.entries(change.tests ?? {});
  const sessions = change.running_sessions ?? [];
  const outcome = Object.entries(change.outcome?.criteria ?? {});
  const releases = [...(change.releases ?? [])].reverse();
  if (stage === "develop")
    return (
      <>
        {change.stage === "develop" && sessions.length > 0 && (
          <Block title="正在运行" note={`${sessions.length} 个会话`} heads={["角色", "哪件事", "开始"]} widths={[210, undefined, 148]}>
            {sessions.map((s) => (
              <tr key={s.key}>
                <th scope="row">{roleName(s.role)}</th>
                <td>{s.key.split(":").slice(1).join(" · ")}</td>
                <td className="muted">{clock(s.started_at) || "—"}</td>
              </tr>
            ))}
          </Block>
        )}
        {tasks.length > 0 && (
          <Block title="任务" note={`完成 ${tasks.filter(([, t]) => t.status === "done").length}/${tasks.length}`} heads={["编号", "状态", "说明"]} widths={[100, 130, undefined]}>
            {tasks.map(([id, t]) => (
              <tr key={id}>
                <th scope="row">{id}</th>
                <State map={TASK} value={t.status} />
                <td>{t.blocked_by ? `等 ${String(t.blocked_by)} 有结论` : ""}</td>
              </tr>
            ))}
          </Block>
        )}
        {tests.length > 0 && (
          <Block title="测试" note={`通过 ${tests.filter(([, t]) => t.status === "passing").length}/${tests.length}`} heads={["编号", "状态", "说明"]} widths={[100, 130, undefined]}>
            {tests.map(([id, t]) => (
              <tr key={id}>
                <th scope="row">{id}</th>
                <State map={TEST} value={t.status} />
                <td>{[t.fix_attempts ? `修过 ${t.fix_attempts} 次` : "", t.disputes ? `争议 ${t.disputes} 次` : ""].filter(Boolean).join("，")}</td>
              </tr>
            ))}
          </Block>
        )}
        {!tasks.length && !tests.length && <p className="placeholder">还没有登记任务。</p>}
        {tasks.length > 0 && <p className="small muted">每个任务和测试做什么，写在技术方案里，点上面的“技术方案”回看。</p>}
      </>
    );
  return (
    <>
      {stage === "maintain" && outcome.length > 0 && (
        <Block title="成功标准" heads={["编号", "结论", "依据"]} widths={[100, 130, undefined]}>
          {outcome.map(([id, v]) => {
            const e = change.outcome?.evaluations?.[id];
            return (
              <tr key={id}>
                <th scope="row">{id}</th>
                <State map={OUTCOME} value={v} />
                <td>{e ? `${e.note}（${e.by}，${clock(e.at)}）` : ""}</td>
              </tr>
            );
          })}
        </Block>
      )}
      {releases.length > 0 && (
        <Block title="发布记录" note="新的在上面" heads={["时间", "做了什么", "结果", "说明"]} widths={[148, 100, 80, undefined]}>
          {releases.map((r, i) => (
            <tr key={i}>
              <td className="muted nowrap">{clock(r.at)}</td>
              <th scope="row">{RELEASE[r.action] ?? r.action}</th>
              <td className={r.ok ? "tone-ok" : "tone-danger"}>{r.ok ? "✓ 成功" : "✗ 失败"}</td>
              <td style={{ whiteSpace: "pre-wrap" }}>
                {r.reason ? `${r.reason}。` : ""}
                {r.detail}
                <span className="muted">
                  {" "}
                  · <code>{r.commit.slice(0, 8)}</code> · {r.by}
                </span>
              </td>
            </tr>
          ))}
        </Block>
      )}
    </>
  );
}
