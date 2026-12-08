"""提示缓存的埋点和两种保留时长的对比（03-workbench.md 9.7，规则见 docs/design/02-engine.md 30.8）。

- session_cache()：从一次会话（后台会话，或讨论的一轮）逐行到达的 stream-json 输出里，取第一次请求的缓存读写、
  写入里 5 分钟档和 1 小时档各多少、每次请求的到达时间、实际用的保留时长。只读输出，不改任何东西。
- compare()：把埋点里的会话按“和上一次的间隔”分成三段（5 分钟以内、5 到 60 分钟、60 分钟以上，加上没有上一次的），
  每段按两种保留时长各算一遍和缓存有关的花费，看哪种更省。
- 价格倍数不写死在代码里：都是配置项（agents.cache_pricing），默认值取自公开的价目表，出处写在 DEFAULT_SOURCE。

单位：不配单价时是“基础输入 token 当量”（1 个按基础价计费的输入 token 记 1），配了 agents.cache_pricing.input_usd_per_mtok
时另给美元。只算和缓存有关的部分（缓存读、缓存写），不带缓存的输入和输出在两种保留时长下一样，不算进来。
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone

# 默认的价格倍数（相对基础输入单价）。出处：https://platform.claude.com/docs/en/about-claude/pricing 和
# https://platform.claude.com/docs/en/build-with-claude/prompt-caching（2026-12-08 查询）。
# 缓存读的倍数按模型不同：键是模型名里的一段（小写，按包含匹配），没有匹配的用 read。
# 会话输出里的模型名是不是这样写（例如 claude-opus-5-5）待核实：匹配不上时用 read，结果偏贵，不会偏省
DEFAULT_PRICING = {
    "write_5m": 1.25,
    "write_1h": 2.0,
    "read": 0.1,
    "read_by_model": {"fable-5-2": 0.025, "mythos-5-2": 0.025, "fable-5-1": 0.025, "mythos-5-1": 0.025,
                      "opus-5-5": 0.05, "sonnet-5-5": 0.05},
    "input_usd_per_mtok": {},
}
DEFAULT_SOURCE = ("https://platform.claude.com/docs/en/about-claude/pricing；"
                  "https://platform.claude.com/docs/en/build-with-claude/prompt-caching（2026-12-08 查询）")
TTL_SECONDS = {"5m": 300, "1h": 3600}
BUCKETS = ("under_5m", "5_to_60m", "over_60m", "no_previous")
REQUEST_TIMES_MAX = 20  # 每个会话最多记多少个请求的到达时间（流转记录里的列表最多 20 项）
_TTL_IN_COMMAND = re.compile(r"(?:^|\s)CLAUDE_CODE_PROMPT_CACHE_TTL=([^\s;&|]+)")


def stamp(ts: float) -> str:
    """毫秒精度的时间（UTC）：消息发出、输出到达的时间都用它。"""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ts * 1000) % 1000:03d}Z"


def parse_stamp(text) -> float | None:
    """stamp() 写的时间，或引擎平常写的到秒的时间。读不懂时 None。"""
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(str(text), fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return None


def configured_ttl(command: str, env: dict | None = None) -> str | None:
    """这条启动命令会用的保留时长：命令里写在前面的 CLAUDE_CODE_PROMPT_CACHE_TTL=…，其次环境变量。
    FORCE_PROMPT_CACHING_5M=1 优先于两者（Claude Code 文档里的优先顺序）。都没有时 None（Claude Code 按账号类型取默认值）。
    只是“配置的”：实际用的看会话报告的写入分档（session_cache 的 ttl_observed）。"""
    env = env or {}
    if re.search(r"(?:^|\s)FORCE_PROMPT_CACHING_5M=1\b", command or "") or env.get("FORCE_PROMPT_CACHING_5M") == "1":
        return "5m"
    found = _TTL_IN_COMMAND.search(command or "")
    if found:
        return found.group(1).strip("\"'")
    return env.get("CLAUDE_CODE_PROMPT_CACHE_TTL") or None


def _num(value) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _split(usage: dict) -> dict:
    """一次请求（或整个会话）的用量里和缓存有关的几项。写入的分档没有报告时是 None，不当成 0。"""
    cc = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    return {"read": _num(usage.get("cache_read_input_tokens")) or 0, "write": _num(usage.get("cache_creation_input_tokens")) or 0,
            "write_5m": _num(cc.get("ephemeral_5m_input_tokens")), "write_1h": _num(cc.get("ephemeral_1h_input_tokens")),
            "input": _num(usage.get("input_tokens")) or 0}


def session_cache(arrivals: list[tuple[str, str]], ttl: str | None) -> dict | None:
    """arrivals：（到达时间，输出的一行）。stream-json 的每条 assistant 消息带这次请求的用量；并行的工具调用共用一个消息编号，
    按编号只算一次。最后的 result 带整个会话的合计。输出里什么都没有（不是 stream-json、会话没启动起来）时 None。"""
    requests, seen, total = [], set(), None
    for at, line in arrivals:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "assistant" and isinstance(d.get("message"), dict):
            m = d["message"]
            usage = m.get("usage")
            mid = m.get("id") or f"#{len(requests)}"
            if not isinstance(usage, dict) or mid in seen:
                continue
            seen.add(mid)
            requests.append({"at": at, **_split(usage)})
        elif "total_cost_usd" in d and isinstance(d.get("usage"), dict):
            total = _split(d["usage"])
    if not requests and total is None:
        return None
    summed = {"read": sum(r["read"] for r in requests), "write": sum(r["write"] for r in requests),
              "write_5m": None if any(r["write_5m"] is None for r in requests) or not requests else sum(r["write_5m"] for r in requests),
              "write_1h": None if any(r["write_1h"] is None for r in requests) or not requests else sum(r["write_1h"] for r in requests)}
    use = total if total is not None else summed
    if total is not None and total["write_5m"] is None and total["write_1h"] is None:  # 合计里没有分档：用逐次请求的和
        use = {**total, "write_5m": summed["write_5m"], "write_1h": summed["write_1h"]}
    w5, w1 = use.get("write_5m"), use.get("write_1h")
    observed = None
    if w5 is not None and w1 is not None:
        observed = "1h" if w1 and not w5 else "5m" if w5 and not w1 else "mixed" if w5 and w1 else None
    first = requests[0] if requests else None
    return {"ttl": ttl, "ttl_observed": observed,
            "first": ({k: first[k] for k in ("read", "write", "write_5m", "write_1h", "input")} if first else None),
            "read": use["read"], "write": use["write"], "write_5m": w5, "write_1h": w1,
            "requests": len(requests), "first_request_at": first["at"] if first else None,
            "last_request_at": requests[-1]["at"] if requests else None,
            "request_at": [r["at"] for r in requests[:REQUEST_TIMES_MAX]]}


# ---------- 配置 ----------

def pricing(conf: dict | None) -> tuple[dict, list[str]]:
    """agents.cache_pricing 和默认值合在一起。写错的项（不是正数）用默认值，并说明。"""
    conf = conf if isinstance(conf, dict) else {}
    out, problems = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_PRICING.items()}, []
    for key in ("write_5m", "write_1h", "read"):
        if key in conf:
            v = conf[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
                problems.append(f"agents.cache_pricing.{key} 是 {v!r}，要是大于 0 的数，按默认 {DEFAULT_PRICING[key]:g} 算")
            else:
                out[key] = float(v)
    for key in ("read_by_model", "input_usd_per_mtok"):
        if key in conf:
            table = conf[key]
            if not isinstance(table, dict):
                problems.append(f"agents.cache_pricing.{key} 要是一个映射（模型名的一段 → 数），按默认算")
                continue
            merged = dict(DEFAULT_PRICING[key])
            for name, v in table.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
                    problems.append(f"agents.cache_pricing.{key}.{name} 是 {v!r}，要是大于 0 的数，没有用它")
                else:
                    merged[str(name).lower()] = float(v)
            out[key] = merged
    return out, problems


def _by_model(table: dict, model: str | None):
    low = (model or "").lower()
    found = [k for k in table if k and k in low]
    return table[max(found, key=len)] if found else None  # 最长的那个匹配最具体


def read_rate(p: dict, model: str | None) -> float:
    return _by_model(p["read_by_model"], model) or p["read"]


# ---------- 对比 ----------

def bucket(gap: float | None) -> str:
    if gap is None:
        return "no_previous"
    if gap <= TTL_SECONDS["5m"]:
        return "under_5m"
    if gap <= TTL_SECONDS["1h"]:
        return "5_to_60m"
    return "over_60m"


def cost(cache: dict, gap: float | None, ttl: str, p: dict, model: str | None) -> float | None:
    """这次会话（或这一轮）和缓存有关的花费，按保留时长 ttl 算，单位是基础输入 token 当量。

    第一次请求：上一次留下的前缀在 ttl 之内就按读算，否则按写算（间隔不知道时按没命中）。实际命中了（第一次请求有缓存读）时，
    前缀就是读到的那部分，这次另写的照样是写；实际没命中时，把第一次写下的全部当成本可以读到的前缀——这是上限，
    真实能读到的可能少一些（新内容本来就要写）。之后的请求一个接一个，间隔很短，两种保留时长下都按命中算。"""
    first = cache.get("first")
    if not first:
        return None
    write = p["write_1h"] if ttl == "1h" else p["write_5m"]
    read = read_rate(p, model)
    r1, w1 = first.get("read") or 0, first.get("write") or 0
    prefix, fresh = (r1, w1) if r1 > 0 else (w1, 0)
    hit = gap is not None and gap <= TTL_SECONDS[ttl]
    rest_write = max(0, (cache.get("write") or 0) - w1)
    rest_read = max(0, (cache.get("read") or 0) - r1)
    return (prefix * read if hit else prefix * write) + fresh * write + rest_write * write + rest_read * read


def _gap(row: dict, previous: dict | None) -> float | None:
    """这次开始和上一次结束之间的秒数。重叠（并行的会话）按 0。"""
    if previous is None:
        return None
    start = parse_stamp((row.get("cache") or {}).get("first_request_at")) or parse_stamp(row.get("sent_at")) or parse_stamp(row.get("started_at"))
    end = parse_stamp((previous.get("cache") or {}).get("last_request_at")) or parse_stamp(previous.get("ended_at")) \
        or parse_stamp(previous.get("at"))
    if start is None or end is None:
        return None
    return max(0.0, start - end)


def _empty() -> dict:
    return {"count": 0, "read": 0, "write": 0, "write_5m": 0, "write_1h": 0, "cost_5m": 0.0, "cost_1h": 0.0,
            "usd_5m": None, "usd_1h": None, "cheaper": None}


def compare(rows: list[dict], conf: dict | None) -> dict:
    """rows：流转记录里的后台会话（type session）和讨论的每一轮（type discussion，event turn）。
    后台会话按模型排成一串（同一种模型的会话之间才可能共用缓存），讨论按会话编号排成一串，各自算和上一次的间隔。"""
    p, problems = pricing(conf)
    background = [r for r in rows if r.get("type") == "session"]
    turns = [r for r in rows if r.get("type") == "discussion" and r.get("event") == "turn"]

    def chains(group: list[dict], key) -> dict:
        out = {b: _empty() for b in BUCKETS}
        missing = 0
        by: dict = {}
        for r in sorted(group, key=lambda r: (r.get("sent_at") or r.get("started_at") or r.get("at") or "")):
            by.setdefault(key(r), []).append(r)
        for chain in by.values():
            previous = None
            for r in chain:
                cache = r.get("cache")
                if not isinstance(cache, dict) or not cache.get("first"):
                    missing += 1
                    previous = r if isinstance(cache, dict) else previous
                    continue
                gap = _gap(r, previous)
                model = r.get("model") or r.get("model_configured")
                b = out[bucket(gap)]
                b["count"] += 1
                for k in ("read", "write"):
                    b[k] += cache.get(k) or 0
                for k in ("write_5m", "write_1h"):
                    b[k] += cache.get(k) or 0
                c5, c1 = cost(cache, gap, "5m", p, model), cost(cache, gap, "1h", p, model)
                b["cost_5m"] = round(b["cost_5m"] + (c5 or 0.0), 1)
                b["cost_1h"] = round(b["cost_1h"] + (c1 or 0.0), 1)
                price = _by_model(p["input_usd_per_mtok"], model)
                if price is not None:
                    b["usd_5m"] = round((b["usd_5m"] or 0.0) + (c5 or 0.0) * price / 1e6, 4)
                    b["usd_1h"] = round((b["usd_1h"] or 0.0) + (c1 or 0.0) * price / 1e6, 4)
                previous = r
        for b in out.values():
            if b["count"]:
                b["cheaper"] = "same" if b["cost_5m"] == b["cost_1h"] else "5m" if b["cost_5m"] < b["cost_1h"] else "1h"
        return {"buckets": out, "counted": sum(b["count"] for b in out.values()), "without_cache_data": missing}

    return {"unit": "基础输入 token 当量（配了 agents.cache_pricing.input_usd_per_mtok 的模型另给美元）",
            "pricing": {k: p[k] for k in ("write_5m", "write_1h", "read", "read_by_model", "input_usd_per_mtok")},
            "source": DEFAULT_SOURCE, "problems": problems,
            "background": chains(background, lambda r: r.get("model") or r.get("model_configured") or "未知"),
            "discussion": chains(turns, lambda r: r.get("session") or r.get("discussion") or "未知")}
