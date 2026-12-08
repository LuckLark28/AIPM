"""流转记录：一个需求从来源信号到上线、事故、回滚和修复的全部状态变化，写进状态分支上同一份只追加的记录。

文件就是原来的埋点 agents/events.jsonl：会话、引擎动作、事故的埋点照旧写在这里，状态的变化也写在这里。
规则见 docs/design/02-engine.md 第 18 节。要点：

- 不靠记性。状态只有几个保存的地方（Change.save_status、变更请求、信号和候选、审查记录、事故的后续记录），
  记录在保存的那一刻产生：比较保存前后的内容，阶段和状态变了记一条 transition，新的审批记一条 approval，其余字段的变化记一条 update。
  新增的代码路径只要用这些函数保存状态，就不会漏记。
- 先写状态的临时文件，再追加记录，最后改名：追加失败时状态不变、命令失败；记录和状态在同一把锁里写，随同一次状态提交进 git。
- 只追加。追加时对文件加锁、一次写入，并发的进程不会丢行、不会交错。aipm verify 对照状态分支的 git 历史核对已有的行没有被改、删、截断，
  并从记录重放每个变更的流转，和 status.yaml 对照。
- 谁：引擎在启动会话时设定的角色（AIPM_ROLE，命令行参数改不了）；人的动作是签名对应的审批人；调度器、健康探测、监控做的是 engine；
  没有角色、没有签名的命令（人或 CI 运行的 aipm submit、aipm new 等）记为 unsigned，认不出是谁。不存签名本身，只存它的摘要，
  用来对照 audit/human.jsonl。
- 不是第二个事实来源：引擎做决定只看 status.yaml 等状态文件，记录是写状态时顺带产生的。

每条记录（第 2 版）至少有 at、type、actor、op（同一条命令的记录相同）、v；涉及变更的有 change；
信号、候选、变更请求、事故的后续记录的变化用 subject 写明是哪一个；涉及别的对象的写在 refs 里（signals、candidates、changes、crs、commits）。
旧版本写的行没有 v，原样保留、照常能读，不补造。
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import repo
from .repo import AipmError, Project, count_write, git_run, now, read_jsonl

VERSION = 2
FILE = "agents/events.jsonl"
CLIP = 300            # 说明、理由、闸门的输出：每段最多这么多字
CLIP_ITEMS = 20       # 列表最多留这么多项
ENGINE_COMMANDS = {("dispatch",), ("health", "check"), ("monitor", "run"), ("forge", "sync"), ("archive",)}  # 引擎自己做事的命令：定时任务和 CI 调用
REF_KINDS = ("signals", "candidates", "changes", "crs", "commits")
_SIG, _CAND, _CHG = re.compile(r"^SIG-\d+$"), re.compile(r"^CAND-\d+$"), re.compile(r"^CHG-\d+$")


def path(project: Project) -> Path:
    return project.state_root / FILE


# ---------- 谁、为什么：一条命令的上下文 ----------

@dataclass
class _Command:
    op: str
    cmd: str
    actor: dict
    reasons: list = field(default_factory=list)
    engine: int = 0           # 大于 0：引擎在别人的命令里自己做的决定（作废确认、建立紧急修复、暂停……）
    purposes: list = field(default_factory=list)
    project: Project | None = None
    wrote: bool = False


_stack: list[_Command] = []
_local = threading.local()
touched: set[Path] = set()  # 这个进程写过记录的项目（测试夹具用它在每个测试之后核对）


def _words(argv: list[str]) -> list[str]:
    """命令的名字（最多两个词，例如 cr resolve），不含参数：参数里可能有理由、密钥的路径。"""
    out = []
    for a in argv:
        if a.startswith("-") or len(out) == 2 or not re.match(r"^[a-z][a-z-]*$", a):
            break
        out.append(a)
    return out


def _initial_actor(words: list[str]) -> dict:
    role = os.environ.get("AIPM_ROLE")
    if role:
        return {"kind": "role", "name": role}
    if tuple(words[:2]) in ENGINE_COMMANDS or tuple(words[:1]) in ENGINE_COMMANDS:
        return {"kind": "engine"}
    return {"kind": "unsigned"}


@contextmanager
def command(argv: list[str]):
    """一条 aipm 命令。调度器代 agent 执行待办箱里的命令时会嵌套，嵌套的那一条有自己的上下文（角色）。"""
    words = _words(argv)
    c = _Command(op=secrets.token_hex(4), cmd="aipm " + " ".join(words), actor=_initial_actor(words))
    _stack.append(c)
    try:
        yield c
    finally:
        _stack.remove(c)


def actor() -> dict:
    c = _stack[-1] if _stack else None
    if (c.engine if c else getattr(_local, "engine", 0)):
        return {"kind": "engine"}
    if c:
        return dict(c.actor)
    role = os.environ.get("AIPM_ROLE")
    return {"kind": "role", "name": role} if role else {"kind": "unsigned"}


def _reason() -> str | None:
    c = _stack[-1] if _stack else None
    stack = c.reasons if c else getattr(_local, "reasons", [])
    return stack[-1] if stack else None


@contextmanager
def because(reason: str | None):
    """接下来保存的状态变化的原因（没有更具体的原因时用它）。"""
    c = _stack[-1] if _stack else None
    stack = c.reasons if c else _local.__dict__.setdefault("reasons", [])
    if reason:
        stack.append(clip(reason))
    try:
        yield
    finally:
        if reason:
            stack.pop()


@contextmanager
def engine(reason: str | None = None):
    """引擎在别人的命令里自己做的决定：作废发布确认、回滚失败后建立紧急修复、修复上线后把原变更收尾、暂停变更……记为 engine。"""
    c = _stack[-1] if _stack else None
    if c:
        c.engine += 1
    else:  # 不在命令里（库被直接调用，例如测试）
        _local.engine = getattr(_local, "engine", 0) + 1
    try:
        with because(reason):
            yield
    finally:
        if c:
            c.engine -= 1
        else:
            _local.engine -= 1


@contextmanager
def gate_purpose(purpose: str):
    """引擎要据以行动的闸门运行（出阶段、批准、发布前的重新判定、落实变更请求、跟上主干）：结果记进记录。
    只是看一眼的（aipm check、调度器决定启动谁、aipm deploy ready）不记。"""
    c = _stack[-1] if _stack else None
    stack = c.purposes if c else _local.__dict__.setdefault("purposes", [])
    stack.append(purpose)
    try:
        yield
    finally:
        stack.pop()


def _purpose() -> str | None:
    c = _stack[-1] if _stack else None
    stack = c.purposes if c else getattr(_local, "purposes", [])
    return stack[-1] if stack else None


def recording_gates() -> bool:
    """现在的闸门运行是不是引擎要据以行动的（有 gate_purpose）。只是看一眼的运行不写任何状态。"""
    return _purpose() is not None


# ---------- 写 ----------

def clip(value, limit: int = CLIP):
    """截断：字符串最多 limit 个字，列表最多 CLIP_ITEMS 项，嵌套的同样处理。不存超长的输出。"""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"…（截断，原长 {len(value)} 字）"
    if isinstance(value, dict):
        return {str(k): clip(v, limit) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [clip(v, limit) for v in list(value)[:CLIP_ITEMS]]
        return items + ([f"…（另有 {len(value) - CLIP_ITEMS} 项）"] if len(value) > CLIP_ITEMS else [])
    return value


def _refs(**kinds) -> dict:
    out = {}
    for kind in REF_KINDS:
        values = kinds.get(kind) or []
        values = sorted({str(v) for v in (values if isinstance(values, (list, tuple, set)) else [values]) if v})
        if values:
            out[kind] = values
    return out


def entry(type: str, *, change: str | None = None, subject: str | None = None, why: str | None = None,
          refs: dict | None = None, who: dict | None = None, at: str | None = None, **fields) -> dict:
    """一条记录。who 不给时是当前命令的执行者；at 不给时是现在（事故的埋点用判定时的时间）。"""
    c = _stack[-1] if _stack else None
    e = {"at": at or now(), "type": type}
    if change:
        e["change"] = change
    if subject:
        e["subject"] = subject
    e["actor"] = who or actor()
    reason = why or _reason()
    if reason:
        e["why"] = clip(reason)
    e.update({k: clip(v) for k, v in fields.items() if v is not None})  # 不存超长的输出
    if refs:
        e["refs"] = refs
    if c:
        e["cmd"] = c.cmd
    e["op"] = c.op if c else "-"
    e["v"] = VERSION
    return e


def append(project: Project, entries: list[dict]) -> None:
    """追加若干行。对文件加排他锁、一次写入：并发的进程和线程不会丢行，也不会交错。写不了就让命令失败。"""
    if not entries:
        return
    data = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries).encode("utf-8")
    target = path(project)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        while True:
            fd = os.open(target, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:  # 归档（archive.py）在锁里把文件换成去掉了开头的新文件：拿到锁之后核对还是不是同一个文件，不是就重新打开
                same = os.fstat(fd).st_ino == os.stat(target).st_ino
            except FileNotFoundError:
                same = False
            if same:
                break
            os.close(fd)
        try:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                data = b"\n" + data  # 上一行没写完（进程在写到一半时被杀了）：另起一行，不接在它后面
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
        finally:
            os.close(fd)  # 关闭时释放锁
    except OSError as e:
        if e.errno in (errno.EPERM, errno.EACCES, errno.EROFS) and os.environ.get("AIPM_STATE_ROOT"):
            raise  # 会话的沙箱写不了状态目录：命令会被记进待办箱，由调度器代为执行
        raise AipmError(f"写不了流转记录 {target}（{e}）：这次的状态改动没有写下，命令失败") from e
    count_write()
    touched.add(project.root)
    c = _stack[-1] if _stack else None
    if c:
        c.wrote, c.project = True, project


def record(project: Project, type: str, **kw) -> dict:
    e = entry(type, **kw)
    append(project, [e])
    return e


def log(project: Project, fields: dict) -> None:
    """agents.log_event 的写法（会话、引擎动作、事故的埋点）：原有的字段照旧，加上谁、哪条命令、版本。"""
    fields = dict(fields)
    append(project, [entry(fields.pop("type"), **fields)])


def save(project: Project, target: Path, text: str, events: list[dict]) -> None:
    """保存一份状态文件，同时追加它产生的记录：先写临时文件，再追加记录，最后改名。
    追加失败时状态文件不变；改名是原子的，并发读的一方只看到完整的旧版本或新版本。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        append(project, events)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    count_write()


def human_acted(project: Project, who: str, action: str, payload: dict, signed: dict | None) -> None:
    """人做了一件只能由人做的事（签名核对过）。之后这条命令里的状态变化都记在他名下。"""
    c = _stack[-1] if _stack else None
    a = {"kind": "human", "name": who}
    if signed is None:
        a["verified"] = False  # 未启用签名：名字是自己报的，核对不了
    if c:
        c.actor = a
    reason = next((payload[k] for k in ("reason", "comment", "note") if payload.get(k)), None)
    if c and reason:
        c.reasons.insert(0, clip(str(reason)))  # 这条命令里状态变化的默认原因：人写的理由
    change = payload.get("change")
    subject = (f"{change}/{payload['cr']}" if change and payload.get("cr") else payload.get("candidate") or payload.get("signal"))
    fields = {k: clip(payload[k]) for k in ("stage", "decision", "task", "status", "criterion", "verdict", "lane",
                                             "accept", "commit") if payload.get(k) is not None}
    if payload.get("op"):
        fields["operation"] = payload["op"]  # 审查、变更请求的哪一步（op 留给命令的编号）
    if payload.get("to"):
        fields["to_stage"] = payload["to"]  # 退回到哪个阶段（to 留给流转的去向）
    audit = hashlib.sha256(signed["signature"].encode()).hexdigest()[:16] if signed else None
    append(project, [entry("human", change=change, subject=subject, who=a, why=str(reason) if reason else None, action=action,
                           audit=audit, refs=_refs(commits=payload.get("commit")), **fields)])


def bridged(project: Project, on_behalf: str, bridge: str, action: str, payload: dict, evidence: dict, signed: dict) -> None:
    """平台上的人做了决定，桥接密钥代他签了名（第 21 节）。记在那个人名下，写明经平台、哪把桥接密钥、平台上的依据。
    这次决定引起的状态变化由调用方（act_for、keep_actor）记在他名下，之后恢复：aipm forge sync 一次处理几个变更。"""
    a = {"kind": "human", "name": on_behalf}
    change = payload.get("change")
    fields = {k: clip(payload[k]) for k in ("stage", "decision", "commit") if payload.get(k) is not None}
    reason = payload.get("comment")
    append(project, [entry("human", change=change, who=a, why=str(reason) if reason else None, action=action, via="forge",
                           bridge=bridge, forge=clip(evidence), audit=hashlib.sha256(signed["signature"].encode()).hexdigest()[:16],
                           refs=_refs(commits=evidence.get("commit")), **fields)])


@contextmanager
def keep_actor():
    """这一段里执行者可能被换成平台上的某个人（act_for），结束时恢复：aipm forge sync 一次处理几个变更，只有那一个决定是他的。"""
    c = _stack[-1] if _stack else None
    before = c.actor if c else None
    try:
        yield
    finally:
        if c:
            c.actor = before


def act_for(name: str) -> None:
    """桥接密钥代平台上的这个人签了名之后：接下来保存的状态变化记在他名下（在 keep_actor 里用）。签名之前的（例如据以拒绝的闸门运行）不算他的。"""
    c = _stack[-1] if _stack else None
    if c:
        c.actor = {"kind": "human", "name": name}


def failed(c: _Command, code: int, error: str | None) -> None:
    """命令失败了，而它已经写下了一些记录：再记一条，读的人知道这些记录属于一条没有做完的命令。已经写下的状态照样是事实。

    没有错误、退出码是 1：命令做完了，结果是否定的（闸门没有通过这类，cli.EXIT_NO），不是出错。照样记一条（同一个 op 的记录
    属于一条结果是否定的命令），原因如实写。"""
    if c.wrote and code and c.project is not None:
        why = error or ("命令做完了，结果是否定的（例如闸门没有通过）" if code == 1 else "意料之外的错误")
        append(c.project, [entry("command_failed", who=dict(c.actor), why=why, code=code)])


# ---------- 状态文件产生的记录 ----------

_MISSING = object()


def _diff(a, b, depth: int = 0):
    """两份内容的差别，紧凑地写：字典逐个键比较（两层），列表只在末尾追加时写追加的项，其余写 from/to。没有差别返回 _MISSING。"""
    if a == b:
        return _MISSING
    if isinstance(a, dict) and isinstance(b, dict) and depth < 2:
        out = {}
        for k in list(b) + [k for k in a if k not in b]:
            d = _diff(a[k], b[k], depth + 1) if (k in a and k in b) else {"from": clip(a.get(k)), "to": clip(b.get(k))}
            if d is not _MISSING:
                out[str(k)] = d
        return out or _MISSING
    if isinstance(a, list) and isinstance(b, list) and len(b) > len(a) and b[:len(a)] == a:
        return {"added": clip(b[len(a):])}
    return {"from": clip(a), "to": clip(b)}


def _place(s: dict) -> dict:
    return {"lane": s.get("lane"), "stage": s.get("stage"), "state": s.get("state")}


def _fmt(p: dict | None) -> str:
    return f"{p.get('lane')} {p.get('stage')}/{p.get('state')}" if p else "—"


def _transition_why(before: dict, after: dict, approvals: list[dict]) -> str | None:
    """阶段或状态变化的原因：能从状态本身看出来的用它（暂停的原因、要审批的原因、审批、通道变化），否则用命令给的原因。"""
    state = after.get("state")
    if state in ("blocked", "cancelled") and after.get("blocked_reason"):
        return after["blocked_reason"]
    if state == "awaiting_approval":
        return "等人审批：" + ("；".join(after.get("approval_reasons") or []) or "通道固定的人工闸门")
    if approvals and _reason() and all(a.get("decision") == "superseded" for a in approvals):
        return _reason()  # 退回、改通道时顺带作废的审批：原因是人退回的理由
    if approvals:
        a = approvals[-1]
        word = {"approved": "批准", "rejected": "驳回", "superseded": "作废"}.get(a["decision"], a["decision"])
        via = {"policy": "引擎按 auto_release 策略", "engine": "引擎", "cr": "变更请求落实，引擎"}.get(a.get("via") or "", f"{a.get('by')} ")
        later = f"（{a['at']} 签名，经第 {a['after_review']['round']} 轮重新审查后生效）" if a.get("after_review") else ""
        return f"{via}{word} {a['stage']}{later}" + (f"：{a['comment']}" if a.get("comment") else "")
    if after.get("lane") != before.get("lane") and after.get("lane_history"):
        return f"通道 {before.get('lane')} → {after.get('lane')}：{after['lane_history'][-1].get('reason')}"
    reason = _reason()
    if reason:
        return reason
    if before.get("state") == "blocked":
        return f"解除暂停（暂停的原因是：{before.get('blocked_reason')}）"
    return None


def _approval_events(change_id: str, records: list[dict]) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for a in records:
        groups.setdefault((a.get("stage"), a.get("decision"), a.get("by"), a.get("via"), a.get("at")), []).append(a)
    out = []
    for (stage, decision, by, via, _), items in groups.items():
        if via in ("policy", "engine", "cr"):
            who = {"kind": "engine"}
        else:
            who = {"kind": "human", "name": by}
            if not any(a.get("signed") for a in items):
                who["verified"] = False
        signed = next((a["signed"] for a in items if a.get("signed")), None)
        commit = next((a.get("commit") for a in items if a.get("commit")), None)
        out.append(entry("approval", change=change_id, who=who, why=next((a.get("comment") for a in items if a.get("comment")), None),
                         stage=stage, decision=decision, by=by, via=via, artifacts=[a.get("artifact") for a in items], commit=commit,
                         audit=hashlib.sha256(signed["signature"].encode()).hexdigest()[:16] if signed else None,
                         policy=((items[0].get("policy") or {}).get("hash") if via == "policy" else None),
                         created_from=next((a["created_from"] for a in items if a.get("created_from")), None),  # 和建变更一起批准的（第 28 节）
                         # 先签名、重新审查通过后才生效的批准（03-workbench.md 9.4）：哪种审查、第几轮、什么时候生效
                         after_review=next(({k: a["after_review"][k] for k in ("review", "round", "effective_at")}
                                            for a in items if a.get("after_review")), None),
                         refs=_refs(commits=commit, candidates=next((a["created_from"]["id"] for a in items
                                                                     if (a.get("created_from") or {}).get("kind") == "candidate"), None))))
    return out


def _status_refs(after: dict, diff) -> dict:
    """update 记录涉及的别的对象：只看结构化的字段，不从说明文字里猜。"""
    commits, crs, signals, changes = [], [], [], []
    d = diff if isinstance(diff, dict) else {}
    for r in ((d.get("releases") or {}).get("added") or []):
        commits.append(r.get("commit") if isinstance(r, dict) else None)
    for v in (d.get("merged") or {}).values() if isinstance(d.get("merged"), dict) else []:
        commits.append(v.get("to") if isinstance(v, dict) else None)
    for key in ("baseline_commit", "origin_commit"):  # 这一轮开发的基准、改动之前的代码的起点（02-engine.md 第 6 节）
        if key in d:
            commits.append(after.get(key))
    if "change_requests" in d:
        crs += [f"{after.get('change_id')}/{c}" for c in ((after.get("change_requests") or {}).get("open") or [])]
    if "incident" in d and after.get("incident"):
        inc = after["incident"]
        signals.append(inc.get("signal"))
        changes.append((inc.get("responsible") or {}).get("change"))
    return _refs(commits=commits, crs=crs, signals=signals, changes=changes)


STATUS_SKIP = {"updated_at", "stage", "state", "lane", "lane_history", "approvals", "rereview"}


def _rereview_events(change_id: str, before: dict, after: dict, added: list[dict]) -> list[dict]:
    """已签名、等重新审查的批准（03-workbench.md 9.4）的变化：签名（signed）、作废（voided，带原因）、生效（effective）。
    被签的内容和签名不进这条记录（在 status.yaml 和 audit/human.jsonl 里），只记谁、什么时候签的、绑定了哪些文档。"""
    from . import rereview  # 避免循环导入

    old, new = before.get("rereview"), after.get("rereview")
    was = old if isinstance(old, dict) and old.get("state") == "waiting" else None
    now_ = new if isinstance(new, dict) and new.get("state") == "waiting" else None
    same = lambda a, b: a is not None and b is not None and a.get("signed_at") == b.get("signed_at") and a.get("by") == b.get("by")
    out = []
    if was and not same(was, now_):
        base = {"stage": was.get("stage"), "review": was.get("review"), "by": was.get("by"), "signed_at": was.get("signed_at")}
        if any(a.get("after_review") for a in added):
            out.append(entry("rereview", change=change_id, event="effective", why="签名之后经重新审查生效", **base,
                             effective_at=next(a["after_review"]["effective_at"] for a in added if a.get("after_review"))))
        else:
            if isinstance(new, dict) and new.get("state") == "voided" and same(was, new):
                reason, detail = new.get("void_reason"), new.get("void_detail")
            else:  # 记录随着离开这个阶段（或结束）一起去掉了：原因从状态本身看
                reason, detail = rereview.implied_void(after, was) or ("state_changed", None)
            out.append(entry("rereview", change=change_id, event="voided", reason=reason,
                             why=detail or rereview.VOID_REASONS.get(reason, reason), **base))
    if now_ and not same(was, now_):
        out.append(entry("rereview", change=change_id, event="signed", why="已签名，等重新审查", stage=now_.get("stage"),
                         review=now_.get("review"), by=now_.get("by"), signed_at=now_.get("signed_at"),
                         artifacts=sorted(now_.get("artifacts") or {}), audit=hashlib.sha256(now_["signed"]["signature"].encode()).hexdigest()[:16]
                         if now_.get("signed") else None))
    return out


def status_events(change_id: str, before: dict | None, after: dict) -> list[dict]:
    """保存 status.yaml 时产生的记录。"""
    if before is None:
        origin = after.get("origin") or {}
        inc = after.get("incident") or {}
        first = (after.get("lane_history") or [{}])[0]
        refs = origin.get("refs") or []
        return [entry("created", change=change_id, to=_place(after), title=clip(after.get("title")), origin=origin.get("type"),
                      why=first.get("reason") or _reason(),
                      refs=_refs(signals=[r for r in refs if _SIG.match(str(r))] + [inc.get("signal")],
                                 candidates=[r for r in refs if _CAND.match(str(r))],
                                 changes=[(inc.get("responsible") or {}).get("change")],
                                 commits=[(inc.get("responsible") or {}).get("commit"), inc.get("start_commit")]))]
    out = []
    old, new = before.get("approvals") or [], after.get("approvals") or []
    added = new[len(old):] if new[:len(old)] == old else []
    out += _approval_events(change_id, added)
    out += _rereview_events(change_id, before, after, added)
    moved = _place(before) != _place(after)
    if moved:
        fields = {"from": _place(before), "to": _place(after)}
        if before.get("state") == "awaiting_approval" and before.get("approval_reasons"):
            fields["settled"] = clip(before["approval_reasons"])  # 离开等审批时，当时要人看的原因（含要人回答的待定问题）
        out.append(entry("transition", change=change_id, why=_transition_why(before, after, added), **fields))
    skip = STATUS_SKIP | ({"blocked_reason", "approval_reasons"} if moved else set())
    diff = _diff({k: v for k, v in before.items() if k not in skip}, {k: v for k, v in after.items() if k not in skip})
    if new[:len(old)] != old:
        diff = {} if diff is _MISSING else diff
        diff["approvals"] = {"rewritten": True, "from": len(old), "to": len(new)}  # 审批记录不是在末尾追加的（不该发生）
    if diff is not _MISSING:
        out.append(entry("update", change=change_id, fields=diff, refs=_status_refs(after, diff)))
    return out


def object_events(kind: str, subject: str, before: dict | None, after: dict, *, change: str | None = None,
                  refs: dict | None = None) -> list[dict]:
    """保存变更请求、信号、候选、审查记录、事故的后续记录时产生的记录：新建时记下（截断的）内容，之后记变化。"""
    if before is None:
        return [entry(kind, change=change, subject=subject, created=True, fields=clip(after), refs=refs)]
    diff = _diff(before, after)
    if diff is _MISSING:
        return []
    return [entry(kind, change=change, subject=subject, fields=diff, refs=refs)]


def gates(change, stage: str, results) -> None:
    """一次引擎据以行动的闸门运行：每个闸门的编号、结果、说明（截断），当时变更工作区的提交。"""
    purpose = _purpose()
    if purpose is None:
        return
    from . import workspace  # 避免循环导入
    try:
        head = workspace.head(change) if change.project.uses_git else None
    except repo.GitFailure:  # 记不下提交不影响记下这次运行（失败的闸门里已经写明是哪条查询判定不了）
        head = None
    # seconds：这个闸门用了多久；reused：它运行的检查命令有结果是复用的（同一个进程、同一个提交、干净的工作区，checks.run）
    rows = [{"id": r.id, "status": r.status, **({"note": clip("；".join(" ".join(m.split()) for m in r.messages), 200)} if r.messages else {}),
             **({"seconds": r.seconds} if getattr(r, "seconds", None) is not None else {}),
             **({"reused": True} if getattr(r, "reused", False) else {})}
            for r in results]
    record(change.project, "gates", change=change.id, stage=stage, purpose=purpose,
           passed=all(r.status != "fail" for r in results), commit=head, results=rows, refs=_refs(commits=head))


# ---------- 读 ----------

def read(project: Project) -> list[dict]:
    """全部记录，包括归档了的（archive/events/ 的各分段在前，原文件在后，第 25.5 节）。"""
    from . import archive  # 避免循环导入
    return archive.read(project, "events")


def _mentions(e: dict) -> dict[str, set]:
    """一条记录提到的对象，按种类。旧格式的埋点用它们原有的字段（incident、responsible、fix、commit）。"""
    out = {k: set(v) for k, v in (e.get("refs") or {}).items() if k in REF_KINDS}
    for key in ("incident",):
        if e.get(key):
            out.setdefault("signals", set()).add(e[key])
    for key in ("responsible", "fix"):
        if isinstance(e.get(key), str):
            out.setdefault("changes", set()).add(e[key])
    return out


def chain(rows: list[dict], change_id: str) -> dict:
    """顺着引用串起一个变更的来龙去脉：来源信号 → 候选 → 变更 → … → 事故 → 修复变更（以及修复的修复）。只用记录本身。

    变更的集合：从它开始，一条记录同时提到两个变更（建立修复、修复收尾原变更）就把另一个加进来；
    一个变更的建立记录引用了已经串进来的事故信号（回滚失败后建立的紧急变更），也加进来。
    对象（信号、候选、变更请求）：这些变更的记录提到的，以及这些对象自己的记录提到的（候选的来源信号），不再由对象扩展到别的变更。"""
    changes, objects = {change_id}, set()
    incidents = {e.get("subject") for e in rows if e.get("type") == "signal" and e.get("created")
                 and (e.get("fields") or {}).get("type") == "incident"}
    incidents |= {e.get("incident") for e in rows if e.get("incident")}
    while True:
        size = (len(changes), len(objects))
        for e in rows:
            m = _mentions(e)
            own = {e["change"]} if e.get("change") else set()
            linked = own | m.get("changes", set())
            if len(linked) >= 2 and linked & changes:
                changes |= linked
            if e.get("type") == "created" and own and (m.get("signals", set()) & objects & incidents):
                changes |= own
            if own & changes or m.get("changes", set()) & changes or e.get("subject") in objects or e.get("incident") in objects:
                if e.get("subject"):
                    objects.add(e["subject"])
                for kind in ("signals", "candidates", "crs"):
                    objects |= m.get(kind, set())
        if (len(changes), len(objects)) == size:
            break
    picked = [e for e in rows if e.get("change") in changes or (_mentions(e).get("changes", set()) & changes)
              or e.get("subject") in objects or e.get("incident") in objects]
    unrecorded = {}
    for cid in sorted(changes):
        mine = [e for e in rows if e.get("change") == cid]
        if not any(e.get("type") == "created" and e.get("v") for e in mine):
            unrecorded[cid] = mine[0]["at"] if mine else None
    return {"change": change_id, "changes": sorted(changes), "objects": sorted(objects), "unrecorded_before": unrecorded,
            "events": picked}


# ---------- 核对 ----------

def replay(rows: list[dict], change_id: str) -> tuple[dict | None, list[str], bool]:
    """从记录重放一个变更的通道、阶段、状态。返回（重放到的位置，记录本身不连续的地方，有没有建立的记录）。
    没有建立的记录（引入流转记录之前的变更）从第一条流转的起点开始。"""
    cur, problems, created = None, [], False
    for e in rows:
        if e.get("change") != change_id or not e.get("v"):
            continue
        if e.get("type") == "created":
            if created:
                problems.append(f"{e['at']} 又记了一次建立")
            cur, created = e.get("to"), True
        elif e.get("type") == "transition":
            if cur is not None and e.get("from") != cur:
                problems.append(f"{e['at']} 的流转从 {_fmt(e.get('from'))} 开始，但记录里上一条到的是 {_fmt(cur)}：中间有没记下的变化")
            cur = e.get("to")
    return cur, problems, created


def replay_problems(project: Project, strict: bool = False) -> list[str]:
    """每个变更：从记录重放的位置等于 status.yaml 里的。strict（测试用）：每个变更都要有建立的记录。"""
    rows = read(project)
    out = []
    for cid in project.change_ids():
        try:
            status = project.change(cid).status
        except Exception as e:  # 读不了的状态文件
            out.append(f"{cid}：读不了 status.yaml（{e}）")
            continue
        cur, problems, created = replay(rows, cid)
        out += [f"{cid}：{p}" for p in problems]
        if cur is None:
            if strict:
                out.append(f"{cid}：记录里没有它的任何流转")
            continue  # 引入流转记录之前的变更，之后也没有变化过：没有可以核对的
        if strict and not created:
            out.append(f"{cid}：记录里没有它的建立")
        if cur != _place(status):
            out.append(f"{cid}：从记录重放到的是 {_fmt(cur)}，status.yaml 里是 {_fmt(_place(status))}：状态被绕过引擎改过，或记录缺了一条")
    return out


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def append_only_problems(project: Project) -> tuple[list[str], str]:
    """记录只追加：流转记录，以及健康探测和事故的记录（第 25.5 节起）。对照状态分支的 git 历史，每次提交都只在文件末尾加行，
    或者是一次归档：从开头去掉若干行，去掉的正是按顺序下一个（或几个）归档分段的内容；分段文件只能新增，不能改、不能删；
    工作区里的文件以最近一次提交的内容开头。返回（问题，说明核对了什么）。一次 git log 读完一个文件的全部历史，
    代价和追加的总量成正比。流转记录的问题照原来的写法，别的文件的问题前面写上文件名。"""
    from . import archive  # 避免循环导入

    found, notes = [], []
    for name, rel in archive.STATE_FILES.items():
        problems_, note = _append_only(project, name, rel)
        found += problems_ if rel == FILE else [f"{rel}：{p}" for p in problems_]
        if note and rel == FILE:
            notes.append(note)
    return found, "；".join(notes)


def _complete_lines(data: bytes, label: str = "") -> list[str]:
    out = []
    lines = data.split(b"\n")
    for n, line in enumerate(lines[:-1], 1):
        try:
            json.loads(line)
        except ValueError:
            out.append(f"{label}第 {n} 行不是一条完整的记录")
    return out


def _append_only(project: Project, name: str, rel: str) -> tuple[list[str], str]:
    from . import archive, state  # 避免循环导入

    target = project.state_root / rel
    segs = archive.segments(project, name)
    problems = []
    for seg in segs:
        problems += _complete_lines(seg.read_bytes(), f"归档分段 {seg.relative_to(project.state_root)} 的")
    problems += _complete_lines(target.read_bytes() if target.is_file() else b"")
    if not state.git_backed(project):
        return problems, "状态目录不在 git 里：只核对了每一行都是完整的记录，改没改过、有没有被截断核对不了"
    root = project.state_root
    arch = f"{archive.DIR}/{name}/"
    run = lambda *a: git_run(root, *a, binary=True, timeout=max(600.0, repo.GIT_TIMEOUT))
    log = run("log", "--first-parent", "--reverse", "-p", "-U0", "--no-color", "--no-ext-diff", "--no-renames", "--text",
              "--format=%x00%H", "--", rel, arch)
    if log.returncode != 0:
        return problems + [f"读不了状态分支的历史：{log.stderr.decode(errors='replace').strip()[:200]}"], ""
    count, sha, commits = 0, "", 0
    created: list[bytes] = []  # 历史里新增的归档分段的内容，按出现的顺序
    consumed = 0               # 其中已经被“从开头去掉”认领了的个数
    hunks: list[list] = []     # 这一次提交里的：[文件, 起点, 去掉几行, 加了几行, 去掉的行, 加的行]

    def removal_is_archive(minus: list[bytes]) -> bool:
        nonlocal consumed
        data, j, joined = b"".join(line + b"\n" for line in minus), consumed, b""
        while j < len(created) and len(joined) < len(data):
            joined += created[j]
            j += 1
        if joined == data and j > consumed:
            consumed = j
            return True
        return False

    def settle_commit():
        """一次提交的全部改动：先看新增的分段（git 按路径排序，分段可能排在原文件后面），再看原文件。"""
        nonlocal count
        adding: dict[str, list[bytes]] = {}
        for current, start, removed, added, minus, plus in hunks:
            if current == rel:
                continue
            if removed:
                problems.append(f"状态提交 {sha[:10]} 改动或删掉了已有的归档分段 {current}：归档了的记录不能再改")
            else:
                adding.setdefault(current, []).extend(plus)
        for path_ in sorted(adding):
            created.append(b"".join(line + b"\n" for line in adding[path_]))
        for current, start, removed, added, minus, plus in hunks:
            if current != rel:
                continue
            if removed == 0 and start == count:
                count += added
            elif removed == 1 and start == count and minus and plus and minus[0] == plus[0]:
                count += added - 1  # 上一行原来没有换行，这次补上换行再追加：内容没变
            elif start == 1 and removed and (added == 0 or removed == count) and removal_is_archive(minus):
                # 归档：从开头去掉的就是按顺序下一个（或几个）分段的内容。整个文件都归档了时，之后追加的行和它在同一段改动里
                count += added - removed
            else:
                problems.append(f"状态提交 {sha[:10]} 改动了已有的记录（原来第 {start} 行起的 {removed} 行），不是只在末尾追加"
                                + ("，也不是一次归档（去掉的和归档分段的内容对不上）" if start == 1 and removed else ""))
                count += added - removed
        hunks.clear()

    current = None
    for raw in log.stdout.split(b"\n"):
        if raw.startswith(b"\x00"):
            settle_commit()
            sha, commits, current = raw[1:].decode(), commits + 1, None
            continue
        if raw.startswith(b"diff --git "):
            current = raw.decode("utf-8", errors="replace").split(" b/", 1)[-1]
            continue
        m = _HUNK.match(raw.decode("utf-8", errors="replace"))
        if m and current is not None:
            hunks.append([current, int(m.group(1)), int(m.group(2) or 1), int(m.group(4) or 1), [], []])
        elif hunks and raw.startswith(b"-") and not raw.startswith(b"---"):
            hunks[-1][4].append(raw[1:])
        elif hunks and raw.startswith(b"+") and not raw.startswith(b"+++"):
            hunks[-1][5].append(raw[1:])
    settle_commit()
    # 工作区：提交过的分段没被改、没被删；原文件以最近一次提交的内容开头（还没提交的归档：新分段加上原文件，以提交的内容开头）
    status = run("status", "--porcelain", "--untracked-files=all", "--", arch)
    uncommitted = []
    for line in status.stdout.decode("utf-8", errors="replace").splitlines():
        code, path_ = line[:2], line[3:]
        if code == "??":
            uncommitted.append(path_)
        else:
            problems.append(f"归档分段 {path_} 在提交之后被改过或删了")
    committed = run("show", f"HEAD:{rel}")
    if committed.returncode == 0:
        data = target.read_bytes() if target.is_file() else b""
        pending = b"".join((root / p).read_bytes() for p in sorted(uncommitted))
        if not (pending + data).startswith(committed.stdout) and not data.startswith(committed.stdout):
            problems.append("工作区里的记录不是在最近一次状态提交的内容后面追加的：已提交的记录被改过、删过或截断了")
    return problems, f"对照状态分支的 {commits} 次提交核对了只追加"


def problems(project: Project) -> tuple[list[str], str]:
    """aipm verify 用：只追加的核对 + 从记录重放每个变更、和 status.yaml 对照。"""
    found, note = append_only_problems(project)
    return found + replay_problems(project), note


# ---------- 给人看的一行（aipm history）：原样列出，不汇总 ----------

def who_text(e: dict) -> str:
    a = e.get("actor")
    if not isinstance(a, dict):
        return "—（旧格式）"
    kind = a.get("kind")
    if kind == "role":
        return f"角色 {a.get('name')}"
    if kind == "human":
        return f"人 {a.get('name')}" + ("（未签名）" if a.get("verified") is False else "")
    return {"engine": "引擎", "unsigned": "没有签名的命令"}.get(kind, str(kind))


def _compact(value, limit: int = 200) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text if len(text) <= limit else text[:limit] + "…"


MARK = {"pass": "通过", "fail": "失败", "skip": "跳过"}


def describe(e: dict) -> str:
    t, why = e.get("type"), e.get("why")
    tail = f"。原因：{why}" if why else ""
    if t == "created":
        return f"建立，{_fmt(e.get('to'))}：{e.get('title')}（来源 {e.get('origin')}）" + tail
    if t == "transition":
        return f"{_fmt(e.get('from'))} → {_fmt(e.get('to'))}" + tail
    if t == "approval":
        made = e.get("created_from") or {}
        return (f"审批记录 {e.get('stage')} {e.get('decision')}（{'、'.join(e.get('artifacts') or [])}）"
                + (f"，提交 {e['commit'][:10]}" if e.get("commit") else "")
                + (f"，建变更时一起批准（{'草稿' if made.get('kind') == 'draft' else '候选'} {made.get('id')} 的需求文档）" if made else "")
                + (f"，签名之后经第 {e['after_review'].get('round')} 轮重新审查于 {e['after_review'].get('effective_at')} 生效"
                   if isinstance(e.get("after_review"), dict) else "") + tail)
    if t == "human":
        what = "，".join(f"{k} {e[k]}" for k in ("stage", "decision", "operation", "task", "criterion", "verdict", "lane", "to_stage") if e.get(k) is not None)
        return f"人的动作 {e.get('action')}" + (f"（{what}）" if what else "") + tail
    if t == "gates":
        marks = " ".join(f"{r['id']} {MARK.get(r['status'], r['status'])}" for r in e.get("results") or [])
        return (f"{e.get('stage')} 阶段闸门（{e.get('purpose')}）{'通过' if e.get('passed') else '没有通过'}："
                f"{marks}" + (f"，提交 {e['commit'][:10]}" if e.get("commit") else ""))
    if t in ("update", "cr", "signal", "candidate", "review", "followup"):
        return ("新建 " if e.get("created") else "变化 ") + _compact(e.get("fields"), 300)
    if t == "question":
        return f"上报问题 {e.get('question')}" + (f"（{e.get('stage')} 阶段）" if e.get("stage") else "") + f"：{e.get('text')}"
    if t == "answer":
        return f"回答 {e.get('question')}：{e.get('text')}"
    if t == "rereview":
        word = {"signed": "已签名，等重新审查", "voided": f"签名作废（{e.get('reason')}）",
                "effective": "签名经重新审查生效"}.get(e.get("event"), e.get("event"))
        return f"{e.get('stage')} 阶段 {e.get('by')} 在 {e.get('signed_at')} 的签名：{word}" + tail
    if t == "suspend":
        return f"人主动暂缓（暂缓之前是 {e.get('before')}）" + tail
    if t == "unsuspend":
        return f"从暂缓恢复，回到暂缓之前的状态 {e.get('before')}" + tail
    if t == "open_question":
        return f"回答待定问题 {e.get('question')}（{e.get('stage')} 阶段）：{e.get('text')} → {e.get('answer')}"
    if t == "flaky":
        word = {"let_through": "放过", "sent_back": "退回写它的角色", "handed_over": "交给人"}.get(e.get("verdict"), e.get("verdict"))
        return (f"{e.get('gate')} 偶发失败 {e.get('test')}：失败 {e.get('failed')} 次、通过 {e.get('passed')} 次"
                + (f"，提交 {e['commit'][:10]}" if e.get("commit") else "") + f"，{word}")
    rest = {k: v for k, v in e.items() if k not in ("at", "type", "change", "subject", "actor", "op", "cmd", "v", "why")}
    return f"{t} " + _compact(rest, 300) + tail
