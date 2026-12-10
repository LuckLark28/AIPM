export function parseTime(s: string | null | undefined): number | null {
  if (!s) return null;
  const t = Date.parse(s);
  return Number.isNaN(t) ? null : t;
}

/** 等了多久：“12 秒”“3 分钟”“2 小时”“4 天”。 */
export function duration(seconds: number | null | undefined): string {
  if (seconds == null || seconds < 0) return "";
  if (seconds < 60) return `${Math.floor(seconds)} 秒`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时`;
  return `${Math.floor(seconds / 86400)} 天`;
}

/** 左栏一行里的短写法：“12秒”“40分”“2时”“4天”。 */
export function shortDuration(seconds: number | null | undefined): string {
  return duration(seconds).replace(" ", "").replace("分钟", "分").replace("小时", "时");
}

/** 从 since 到 now 过了多久（秒）；读不出来时 null。 */
export function secondsSince(since: string | null | undefined, now: string): number | null {
  const a = parseTime(since);
  const b = parseTime(now);
  return a == null || b == null ? null : Math.max(0, (b - a) / 1000);
}

/** 本地时间，精确到分钟：“12 月 9 日 18:31”。 */
export function clock(s: string | null | undefined): string {
  const t = parseTime(s);
  if (t == null) return "";
  const d = new Date(t);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1} 月 ${d.getDate()} 日 ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
