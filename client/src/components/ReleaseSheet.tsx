// 发布审核单（docs/design/03-workbench.md 3.6；画布 Release）：要发布的提交、发布方案的三条命令、发布前检查、发布之后会怎样。
// 内容是 aipm deploy show（只读）；发布前检查用流转记录里最近一次的，重新运行要人点（会跑全部测试和回滚演练）。
import type { ChangeStatus, HistoryEvent, ReleaseSheet as Sheet } from "../engine/types";
import { checksLine, lastChecks, releaseGates } from "../model/card";
import { clock } from "../model/time";

const STEPS = ["确认发布", "执行发布", "发布后检查", "完成"];

/** 现在在第几步（从 0 数）：只按引擎的状态说。 */
export function releaseStep(c: ChangeStatus, sheet: Sheet | null): number {
  if (sheet?.live) return 3;
  return c.state === "awaiting_release" || c.release_run?.action === "deploy" ? 1 : 0;
}

export default function ReleaseSheet({ change, sheet, error, events }: { change: ChangeStatus; sheet: Sheet | null | undefined; error: string | null; events: HistoryEvent[] | null }) {
  if (error) return <p className="small check-bad">读不了发布审核单：{error}</p>;
  if (!sheet) return <p className="small muted">正在读取发布审核单……</p>;
  const at = releaseStep(change, sheet);
  const checks = lastChecks(events, "deploy");
  const plan = sheet.plan;
  const loss = plan?.rollback?.data_loss;
  const gates = releaseGates(events, plan?.rollback?.rehearsal_command);
  const commands: { label: string; command: string | undefined; steps?: string[]; when: string }[] = [
    { label: "发布", command: plan?.deploy?.command, steps: plan?.deploy?.steps, when: "你点“执行发布”、再确认一次之后运行" },
    { label: "发布后检查", command: plan?.verify?.command, when: "发布之后马上运行；没通过就自动回滚，再来找你" },
    { label: "回滚", command: plan?.rollback?.command, steps: plan?.rollback?.steps, when: "发布或检查失败时自动运行；上线后也能在“更多操作”里手动回滚" },
  ];
  return (
    <div className="release-sheet">
      <ol className="release-steps" aria-label="发布的步骤">
        {STEPS.map((s, i) => (
          <li key={s} className={i < at ? "done" : i === at ? "now" : undefined} aria-current={i === at ? "step" : undefined}>
            {i < at ? "✓" : i + 1} {s}
          </li>
        ))}
      </ol>
      {sheet.problem && <p className="small check-bad">{sheet.problem}</p>}
      <section className="block">
        <h3>要发布的内容</h3>
        <table className="table">
          <colgroup>
            <col style={{ width: 116 }} />
            <col />
          </colgroup>
          <tbody>
            <tr>
              <th scope="row">提交</th>
              <td>
                {sheet.commit ? <code>{sheet.commit}</code> : "—"}
                {sheet.size && <span className="muted"> · 改了 {sheet.size.files} 个文件，加 {sheet.size.insertions} 行，删 {sheet.size.deletions} 行</span>}
              </td>
            </tr>
            <tr>
              <th scope="row">确认</th>
              <td>
                {sheet.confirmation?.at
                  ? `${sheet.confirmation.via === "policy" ? "引擎按策略" : sheet.confirmation.by ?? "—"} 在 ${clock(sheet.confirmation.at)} 确认，只对这个提交有效`
                  : "批准时确认的就是这个提交；分支再有新提交，要重新确认"}
              </td>
            </tr>
            {sheet.live && (
              <tr>
                <th scope="row">线上</th>
                <td>{sheet.live.at ? clock(String(sheet.live.at)) : "已经"} 发布的，在线上</td>
              </tr>
            )}
          </tbody>
        </table>
      </section>
      {plan && (
        <section className="block">
          <h3>发布方案</h3>
          {plan.summary && <p className="small muted">{plan.summary}</p>}
          <table className="table">
            <colgroup>
              <col style={{ width: 116 }} />
              <col />
              <col style={{ width: "40%" }} />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">步骤</th>
                <th scope="col">命令</th>
                <th scope="col">什么时候运行</th>
              </tr>
            </thead>
            <tbody>
              {commands.map((c) =>
                c.command ? (
                  <tr key={c.label}>
                    <th scope="row">{c.label}</th>
                    <td>
                      <code>{c.command}</code>
                      {c.steps?.map((x) => (
                        <p key={x} className="small muted">
                          {x}
                        </p>
                      ))}
                    </td>
                    <td className="muted">{c.when}</td>
                  </tr>
                ) : null,
              )}
              {loss && (
                <tr>
                  <th scope="row">回滚会丢</th>
                  <td colSpan={2} className="tone-warn">
                    {String(loss)}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </section>
      )}
      <section className="block">
        <h3>
          发布前检查 <span className={`tiny ${checks ? (checks.passed ? "tone-ok" : "tone-danger") : "muted"}`}>{checks ? checksLine(checks) : "还没有记录"}</span>
        </h3>
        {gates.length > 0 && (
          <table className="table">
            <colgroup>
              <col style={{ width: 48 }} />
              <col style={{ width: "34%" }} />
              <col style={{ width: 84 }} />
              <col />
            </colgroup>
            <tbody>
              {gates.map((g) => (
                <tr key={g.id}>
                  <th scope="row">{g.id}</th>
                  <td>{g.name}</td>
                  <td className={g.ok ? "tone-ok" : "tone-danger"}>{g.ok ? "✓ 通过" : "✗ 没通过"}</td>
                  <td className="muted">{g.note}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  );
}
