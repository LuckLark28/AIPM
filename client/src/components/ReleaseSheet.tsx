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
  const rows: [string, string | undefined, string[] | undefined][] = [
    ["发布命令", plan?.deploy?.command, plan?.deploy?.steps],
    ["发布后检查", plan?.verify?.command, undefined],
    ["回滚命令", plan?.rollback?.command, plan?.rollback?.steps],
  ];
  return (
    <div className="release-sheet">
      <ol className="release-steps" aria-label="发布的步骤">
        {STEPS.map((s, i) => (
          <li key={s} className={i < at ? "done" : i === at ? "now" : undefined} aria-current={i === at ? "step" : undefined}>
            {i + 1} {s}
          </li>
        ))}
      </ol>
      <dl className="release-facts">
        <div>
          <dt>要发布的内容</dt>
          <dd>
            {sheet.commit ? <code>{sheet.commit}</code> : "—"}
            {sheet.size && <p className="small muted">改了 {sheet.size.files} 个文件，加 {sheet.size.insertions} 行，删 {sheet.size.deletions} 行。</p>}
            {sheet.confirmation?.at ? (
              <p className="small muted">
                {sheet.confirmation.via === "policy" ? "引擎按策略" : sheet.confirmation.by ?? "—"} 在 {clock(sheet.confirmation.at)} 确认，只对这个提交有效。
              </p>
            ) : (
              <p className="small muted">批准时确认的就是这个提交；分支再有新提交，要重新确认。</p>
            )}
          </dd>
        </div>
        {plan?.summary && (
          <div>
            <dt>发布方案</dt>
            <dd>{plan.summary}</dd>
          </div>
        )}
        {rows.map(([label, command, steps]) =>
          command ? (
            <div key={label}>
              <dt>{label}</dt>
              <dd>
                <code>{command}</code>
                {steps?.map((x) => (
                  <p key={x} className="small muted">
                    {x}
                  </p>
                ))}
              </dd>
            </div>
          ) : null,
        )}
        {loss && (
          <div>
            <dt>回滚会丢的数据</dt>
            <dd>{String(loss)}</dd>
          </div>
        )}
        <div>
          <dt>发布前检查</dt>
          <dd>{checks ? <span className={checks.passed ? "check-ok" : "check-bad"}>{checksLine(checks)}</span> : "还没有记录"}
            {releaseGates(events, plan?.rollback?.rehearsal_command).map((g) => (
              <p key={g.id} className="small">
                <span className={g.ok ? "check-ok" : "check-bad"}>{g.ok ? "✓" : "✗"}</span> {g.id} {g.name}
                {g.note && <span className="muted">：{g.note}</span>}
              </p>
            ))}
          </dd>
        </div>
        <div>
          <dt>发布之后</dt>
          <dd>{sheet.live ? `${sheet.live.at ? clock(String(sheet.live.at)) : "已经"} 发布的，在线上。` : "引擎马上运行发布后检查；没通过就自动回滚，再来找你。通过了进入上线观察。"}</dd>
        </div>
      </dl>
      {sheet.problem && <p className="small check-bad">{sheet.problem}</p>}
    </div>
  );
}
