// 总览的系统健康和每个需求的花费（docs/design/03-workbench.md 第 6 节）：aipm metrics、stats、health report 的数字，原样显示。
// 引擎算不出来的写“—”和它给的原因，不补 0。
import type { HealthReport, Metrics, Stats } from "../engine/types";
import { stageName } from "./labels";
import { duration } from "./time";

export interface HealthRow {
  label: string;
  value: string;
  note: string;
  tone?: "ok" | "warn";
}

const pct = (r: number | null | undefined) => (r == null ? "—" : `${Math.round(r * 100)}%`);

export interface Cost {
  usd: number;
  /** 读不出用量的会话、讨论轮数；引擎给它们记的估算不算进 usd */
  unreadable: number;
  assumed: number;
}

const ZERO: Cost = { usd: 0, unreadable: 0, assumed: 0 };
const add = (a: Cost, x: { cost_usd: number; usage_unreadable: number; cost_assumed_usd: number }): Cost => ({
  usd: a.usd + x.cost_usd,
  unreadable: a.unreadable + x.usage_unreadable,
  assumed: a.assumed + x.cost_assumed_usd,
});

/** 需求或草稿花了多少：后台会话加讨论。没有记录的不在里面。 */
export function costs(stats: Stats | null): Map<string, Cost> {
  const out = new Map<string, Cost>();
  const put = (id: string, x: Parameters<typeof add>[1]) => out.set(id, add(out.get(id) ?? ZERO, x));
  for (const r of stats?.by_change ?? []) put(r.change, r);
  for (const t of stats?.discussions ?? []) put(t.change ?? t.target, t);
  return out;
}

export const usd = (c: Cost | undefined) => (c ? `$${c.usd.toFixed(2)}${c.unreadable ? "+" : ""}` : "—");
export const usdNote = (c: Cost | undefined) => (c?.unreadable ? `另有 ${c.unreadable} 次读不出用量，引擎估算 $${c.assumed.toFixed(2)}` : undefined);

export function serviceRows(report: HealthReport | null, m: Metrics | null, stats: Stats | null): HealthRow[] {
  const rows: HealthRow[] = [];
  if (report) {
    const n = report.incidents.length;
    const open = report.incidents.filter((i) => !i.recovered_at).length;
    const longest = Math.max(0, ...report.incidents.map((i) => i.seconds_to_recover ?? 0));
    const incidents = n ? `事故 ${n} 次${open ? `，${open} 次还没恢复` : `，最长 ${duration(longest)}恢复`}` : "没有事故";
    rows.push(
      report.availability_percent == null
        ? { label: "服务可用率", value: "—", note: "探测少于两次，算不出来" }
        : { label: "服务可用率", value: `${report.availability_percent}%`, note: `目标 ${report.targets.availability_percent}%。${incidents}`, tone: report.met.availability == null ? undefined : report.met.availability ? "ok" : "warn" },
    );
  }
  if (m) {
    const o = m.outcomes;
    rows.push(
      o
        ? { label: "成功标准达成", value: `${o.criteria.met}/${o.criteria.met + o.criteria.not_met}`, note: [o.criteria.not_evaluated ? `${o.criteria.not_evaluated} 条等你评估` : "", o.observing ? `${o.observing} 个需求在观察期` : ""].filter(Boolean).join("，") || `${o.changes} 个需求` }
        : { label: "成功标准达成", value: "—", note: m.missing.outcomes ?? "" },
    );
  }
  if (stats) {
    const all = [...stats.by_change, ...stats.discussions].reduce(add, ZERO);
    const sessions = stats.by_change.reduce((n, r) => n + r.sessions, 0);
    const turns = stats.discussions.reduce((n, t) => n + t.turns, 0);
    rows.push({ label: "费用", value: usd(all), note: [`从头到现在，${sessions} 次会话，${turns} 轮讨论`, usdNote(all)].filter(Boolean).join("。") });
    const i = stats.interventions;
    rows.push({ label: "人工介入", value: `${i.escalations + i.handoffs} 次`, note: `AI 提问 ${i.escalations} 次，引擎暂停 ${i.handoffs} 次` });
  }
  return rows;
}

export function processRows(m: Metrics | null): HealthRow[] {
  if (!m) return [];
  const b = m.cr_bounce;
  const d = m.test_disputes;
  const l = m.lane_changes;
  const e = m.ai_config_evals;
  const stages = Object.entries(b?.by_stage ?? {}).filter(([, r]) => r.rate != null);
  return [
    b
      ? { label: "方案被要求修改", value: stages.length ? pct(Math.max(...stages.map(([, r]) => r.rate!))) : "—", note: `${stages.map(([s, r]) => `${stageName(s)} ${r.bounced}/${r.changes}`).join("，")}（左边是最高的一项）` }
      : { label: "方案被要求修改", value: "—", note: m.missing.cr_bounce ?? "" },
    d
      ? { label: "测试争议", value: `${d.disputes} 次`, note: `代码错 ${d.verdicts.code_wrong ?? 0}，测试错 ${d.verdicts.test_wrong ?? 0}，方案没写清 ${d.verdicts.spec_ambiguous ?? 0}，没有结论 ${(d.verdicts.undecided ?? 0) + (d.verdicts.pending ?? 0)}` }
      : { label: "测试争议", value: "—", note: m.missing.test_disputes ?? "" },
    l ? { label: "通道升级", value: `${l.upgrades} 次`, note: `降级 ${l.downgrades} 次，共 ${l.changes_seen} 个需求` } : { label: "通道升级", value: "—", note: m.missing.lane_changes ?? "" },
    e?.length
      ? { label: "AI 配置回归", value: `${e.slice(-5).filter((r) => r.passed).length}/${Math.min(5, e.length)}`, note: `最近 ${Math.min(5, e.length)} 次里达标的` }
      : { label: "AI 配置回归", value: "—", note: m.missing.ai_config_evals ?? "" },
  ];
}
