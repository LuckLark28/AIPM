import { describe, expect, it } from "vitest";
import type { HealthReport, Metrics, Stats } from "../engine/types";
import reportJson from "../mock/fixtures/health-report.json";
import metricsJson from "../mock/fixtures/metrics.json";
import statsJson from "../mock/fixtures/stats.json";
import { costs, processRows, serviceRows, usd, usdNote } from "./health";

const report = reportJson as unknown as HealthReport;
const metrics = metricsJson as unknown as Metrics;
const stats = statsJson as unknown as Stats;

describe("系统健康（真实引擎输出）", () => {
  it("算不出来的写 — 和引擎给的原因，不补 0", () => {
    expect(serviceRows(report, metrics, stats).map((r) => [r.label, r.value])).toEqual([
      ["服务可用率", "—"],
      ["成功标准达成", "1/1"],
      ["费用", "$0.02"],
      ["人工介入", "3 次"],
    ]);
    const rows = processRows(metrics);
    expect(rows.find((r) => r.label === "测试争议")).toMatchObject({ value: "—", note: metrics.missing.test_disputes });
    expect(rows.find((r) => r.label === "方案被要求修改")?.value).toBe("0%");
  });

  it("读不到的那一部分不列", () => {
    expect(serviceRows(null, null, null)).toEqual([]);
    expect(processRows(null)).toEqual([]);
  });

  it("有事故、没达标的可用率", () => {
    const r = { ...report, probes: 10, availability_percent: 99.1, met: { availability: false, recovery: true }, incidents: [{ signal: "SIG-1", detected_at: "", kind: "change", recovered_at: "x", seconds_to_recover: 180 }] };
    expect(serviceRows(r, null, null)[0]).toMatchObject({ value: "99.1%", tone: "warn", note: "目标 99.5%。事故 1 次，最长 3 分钟恢复" });
  });
});

describe("每个需求的花费", () => {
  it("后台会话加讨论；草稿按草稿号；没有记录的没有", () => {
    const c = costs(stats);
    expect(usd(c.get("CHG-0002"))).toBe("$0.01");
    expect(usd(c.get("D-0001"))).toBe("$0.01");
    expect(usd(c.get("CHG-0005"))).toBe("—");
  });

  it("读不出用量的标出来", () => {
    const x = { usd: 1.2, unreadable: 2, assumed: 4 };
    expect(usd(x)).toBe("$1.20+");
    expect(usdNote(x)).toBe("另有 2 次读不出用量，引擎估算 $4.00");
  });
});
