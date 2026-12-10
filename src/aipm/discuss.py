"""讨论会话：人和这个阶段的角色来回说话（03-workbench.md 9.3，规则见 docs/design/02-engine.md 第 30 节）。

- 三种对象：变更（当前阶段的角色：plan 的 planner、design 的 designer、architect 的 architect；暂停着（交给人处理）时
  develop 用 architect、deploy 用 releaser，这两种只读）、草稿（planner，只写草稿目录）、
  需求候选（planner，写候选的起草目录，用 aipm candidate draft 存下）。
- 讨论不带来任何新权限：会话用这个角色的身份、引擎给后台会话生成的同一套守卫（写入、Bash、读取）、环境变量和隔离。
  会话里不能批准、驳回、签名、恢复、退回、取消、改变更的状态；人在讨论里说的话不是签名。唯一放开的一处：plan、design、architect
  等审批或暂停着（不是暂缓）的文档，讨论里这个阶段的角色可以改（后台会话不行）。改了被独立审查过的内容，审查照常作废，
  之后走“先签名后重新审查”（16.1），不开口子。develop、deploy 暂停时的讨论只读：除了临时目录，什么都写不了。
- 和调度器互斥：讨论开着时调度器不动这个变更（或候选）；有后台会话在跑时不能开讨论。标记在本机的 .aipm/discuss/ 下，
  带时限、自己过期，正常结束时清掉。
- 机器可读的协议（PROTOCOL）：标准输入一行一个 JSON（人发的消息、打断、结束），标准输出一行一个 JSON（收到、输出、
  一轮结束、关闭……）。字段名写在 02-engine.md 30.3，只增不改。
- 每一轮启动一次配置的命令：第一轮 --session-id，之后 --resume，经 $AIPM_SESSION_ARGS 交给命令；输出边到边转发。

这个模块只在顶层导入引擎里不依赖别的模块的部分（repo），守卫（permissions、guard、cli 的 hook）要用 active、live。
"""
from __future__ import annotations

import fcntl
import json
import os
import queue
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .repo import AipmError, Project, now, resource_root

PROTOCOL = "aipm-discuss/1"
MARKERS = ".aipm/discuss"                    # 互斥的标记，相对主检出。本机的
TRANSCRIPTS = ".aipm/agents/discussions"     # 讨论的记录（来回的每一行），相对主检出。本机的
STAGE_ROLE = {"plan": "planner", "design": "designer", "architect": "architect"}
# 暂停着（交给人处理，不是人主动暂缓）时讨论用的角色：各阶段都可以。develop 用 architect（方案的作者，看得懂实现和方案的关系），
# deploy 用 releaser。这两个阶段的讨论只读（READ_ONLY_STAGES）：会话能读、能运行只读的命令，写不了任何东西（临时目录除外）
PAUSED_ROLE = {**STAGE_ROLE, "develop": "architect", "deploy": "releaser"}
READ_ONLY_STAGES = ("develop", "deploy")
TTL_VALUES = ("5m", "1h")
DEFAULTS = {"cache_ttl": "1h", "turn_minutes": 15, "idle_minutes": 60}
TURN_MARGIN = 60          # 一轮进行中时标记的时限：一轮的时限再加这么多秒
IDLE_POLL = 1.0           # 空闲时多久看一次标记有没有过期
_DRAFT = re.compile(r"^D-\d{4,}$")
_CAND = re.compile(r"^CAND-\d{4,}$")
_CHANGE = re.compile(r"^CHG-\d{4,}$")


# ---------- 标记：讨论开着 ----------

def _dir(project: Project) -> Path:
    return project.root / MARKERS


def _read_info(project: Project, target: str) -> dict | None:
    try:
        data = json.loads((_dir(project) / f"{target}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def public(info: dict) -> dict:
    """给 aipm status、inbox、draft list 看的：不含会话用来证明身份的口令（token）。"""
    return {k: info.get(k) for k in ("id", "kind", "target", "role", "stage", "change_id", "pid", "started_at", "last_active_at",
                                     "expires_at", "in_turn")}


def active(project: Project, target: str | None, with_token: bool = False) -> dict | None:
    """target（变更、候选、草稿的编号）现在有没有讨论开着。开着时返回标记的内容，否则 None。

    开着 = 讨论的进程拿着锁（.aipm/discuss/<目标>.lock，随进程结束释放），而且标记没有过期（expires_at）。
    拿着锁却还没写下标记的内容（刚拿到锁的那一瞬间）也算开着：调度器宁可这一轮不动它。只读：不建文件、不删文件。"""
    if not target:
        return None
    lock = _dir(project) / f"{target}.lock"
    if not lock.is_file():
        return None
    try:
        with lock.open("r", encoding="utf-8") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                fcntl.flock(f, fcntl.LOCK_UN)
                return None
    except OSError:
        return None
    info = _read_info(project, target)
    if info is None or info.get("target") != target:
        return {"id": None, "kind": None, "target": target, "role": None, "stage": None, "change_id": None, "pid": None,
                "started_at": None, "last_active_at": None, "expires_at": None, "in_turn": None, "starting": True}
    if not isinstance(info.get("expires"), (int, float)) or time.time() > info["expires"]:
        return None  # 过期了：进程还在也不算（它自己发现过期后会停下）
    return info if with_token else public(info)


def live(project: Project, target: str | None, token: str | None) -> bool:
    """会话环境变量里的 AIPM_DISCUSSION 是不是这个目标现在开着的那次讨论的口令。"""
    if not token or not target:
        return False
    info = active(project, target, with_token=True)
    return bool(info and info.get("token") and info["token"] == token)


def all_active(project: Project) -> list[dict]:
    folder = _dir(project)
    if not folder.is_dir():
        return []
    out = []
    for path in sorted(folder.glob("*.lock")):
        found = active(project, path.stem)
        if found:
            out.append(found)
    return out


def refuse_if_open(project: Project, target: str, what: str) -> None:
    """人的命令（审批、驳回、回答待定问题、批准候选）：讨论开着时不做，先结束讨论。讨论的会话可能正在改这些文档。"""
    found = active(project, target)
    if found:
        raise AipmError(f"{target} 的讨论开着（{found.get('role') or '角色'}，{found.get('started_at') or '刚开始'} 开始，"
                        f"{found.get('expires_at') or '马上'} 之前不动就过期）：讨论的会话可能正在改文档，现在不能{what}。"
                        "先结束讨论（在讨论里发 {\"type\": \"end\"}，或关掉讨论的窗口），再做")


def refuse_if_in_turn(project: Project, target: str, what: str) -> None:
    """人回答草稿的待定问题：只在 AI 正在做一轮时不做，讨论开着、没有在跑就可以（草稿是人和 AI 边聊边改的，不用为每个问题结束讨论）。"""
    found = active(project, target)
    if found and found.get("in_turn") is not False:
        raise AipmError(f"{target} 的讨论里 AI 正在处理，可能正在改文档，现在不能{what}。等它这一轮做完再做")


class Marker:
    """拿着的标记。拿锁之后马上写下内容；refresh 改时限；release 删掉内容、放开锁。"""

    def __init__(self, project: Project, target: str, info: dict, handle):
        self.project, self.target, self.info, self._handle = project, target, info, handle

    @classmethod
    def acquire(cls, project: Project, target: str, info: dict) -> "Marker | None":
        folder = _dir(project)
        folder.mkdir(parents=True, exist_ok=True)
        handle = (folder / f"{target}.lock").open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return None
        m = cls(project, target, dict(info), handle)
        m._write()
        return m

    def _write(self) -> None:
        path = _dir(self.project) / f"{self.target}.json"
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(self.info, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def refresh(self, seconds: float, in_turn: bool) -> None:
        self.info.update(last_active_at=now(), expires=time.time() + seconds, in_turn=in_turn)
        self.info["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.info["expires"]))
        self._write()

    def update(self, **fields) -> None:
        self.info.update(fields)
        self._write()

    def expired(self) -> bool:
        return time.time() > float(self.info.get("expires") or 0)

    def release(self) -> None:
        try:
            (_dir(self.project) / f"{self.target}.json").unlink(missing_ok=True)
        finally:
            try:
                fcntl.flock(self._handle, fcntl.LOCK_UN)
            finally:
                self._handle.close()


# ---------- 配置 ----------

def settings(project: Project) -> dict:
    """agents.discussion：command（不写时从 agents.command 推出来）、cache_ttl（5m 或 1h，默认 1h）、
    turn_minutes（一轮的时限，默认 15）、idle_minutes（多久没有新消息就关掉，默认 60）。写错的数用默认值；cache_ttl 写错拒绝。"""
    from . import agents  # 避免循环导入
    conf = agents.settings(project).get("discussion") or {}
    if not isinstance(conf, dict):
        raise AipmError("aipm.yaml 的 agents.discussion 要是一个映射（command、cache_ttl、turn_minutes、idle_minutes）。")
    ttl = str(conf.get("cache_ttl") or DEFAULTS["cache_ttl"])
    if ttl not in TTL_VALUES:
        raise AipmError(f"agents.discussion.cache_ttl 是 {ttl}，只能是 {' 或 '.join(TTL_VALUES)}。")

    def minutes(key: str) -> float:
        v = conf.get(key, DEFAULTS[key])
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 24 * 60 else float(DEFAULTS[key])

    return {"command": str(conf.get("command") or "").strip(), "cache_ttl": ttl, "turn_minutes": minutes("turn_minutes"),
            "idle_minutes": minutes("idle_minutes")}


def command_for(project: Project, conf: dict) -> str:
    """讨论用的启动命令。没有单独配置时用 agents.command，把命令里的 CLAUDE_CODE_PROMPT_CACHE_TTL=… 换成讨论的保留时长
    （后台会话的命令不变，仍是配置里的 5m）；命令里没写的，由环境变量 CLAUDE_CODE_PROMPT_CACHE_TTL 给（turn 里设置）。"""
    from . import agents  # 避免循环导入
    if conf["command"]:
        return conf["command"]
    base = str(agents.settings(project).get("command") or "").strip()
    if not base:
        raise AipmError("aipm.yaml 没有配置 agents.command（也没有 agents.discussion.command）：不知道怎么启动讨论的会话。")
    return re.sub(r"(^|\s)CLAUDE_CODE_PROMPT_CACHE_TTL=[^\s;&|]+", lambda m: f"{m.group(1)}CLAUDE_CODE_PROMPT_CACHE_TTL={conf['cache_ttl']}", base)


def hooked(project: Project, command: str) -> tuple[bool, str]:
    """讨论的命令有没有把引擎的 hook 交给会话。和后台会话同一个判定（agents.protections），只是看讨论用的命令。"""
    from . import agents  # 避免循环导入
    kind = str(agents.settings(project).get("guard") or "claude-code")
    if kind != "claude-code":
        return False, f"agents.guard 是 {kind}：讨论只用带引擎 hook 的启动命令（claude-code）"
    if "AIPM_CLAUDE_SETTINGS" not in command:
        return False, "讨论用的启动命令没有用 --settings \"$AIPM_CLAUDE_SETTINGS\"：会话不受引擎的写入、Bash、读文件守卫约束"
    return True, ""


# ---------- 对象和能不能开 ----------

@dataclass
class Target:
    kind: str                 # change | draft | candidate
    id: str
    role: str
    cwd: Path
    change_id: str | None = None
    candidate: str | None = None
    draft: str | None = None
    stage: str | None = None
    title: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def job_key(self) -> str:
        return f"discuss:{self.id}"

    @property
    def read_only(self) -> bool:
        """develop、deploy 暂停时的讨论只读（02-engine.md 30.5）。"""
        return self.kind == "change" and self.stage in READ_ONLY_STAGES


def resolve(project: Project, target: str) -> Target:
    """按编号的样子分：CHG-、D-、CAND-。不存在时报错（退出码 2）。"""
    from . import maintain, reqdoc  # 避免循环导入
    target = (target or "").strip()
    if _CHANGE.match(target):
        if target not in project.change_ids():
            raise AipmError(f"没有变更 {target}。")
        change = project.change(target)
        s = change.status
        role = STAGE_ROLE.get(s["stage"]) or (PAUSED_ROLE.get(s["stage"], "") if s["state"] == "blocked" else "")
        return Target("change", target, role, change.workspace, change_id=target, stage=s["stage"], title=s.get("title") or "")
    if _CAND.match(target):
        c = maintain.candidate(project, target)
        return Target("candidate", target, "planner", reqdoc.work_dir(project, target), candidate=target, title=c.get("title") or "")
    if _DRAFT.match(target):
        loaded = reqdoc.load_draft(project, target)
        return Target("draft", target, "planner", Path(loaded["dir"]), draft=target, title=loaded["meta"].get("title") or "",
                      extra={"meta": loaded["meta"]})
    raise AipmError(f"认不出讨论的对象 {target}：写变更（CHG-0001）、草稿（D-0001）或需求候选（CAND-0001）的编号。")


def draft_key(meta: dict) -> str:
    """草稿的费用在调度状态里的键。草稿的编号只在一台机器上唯一，调度状态是共享的，所以带上建立的时间。"""
    return f"{meta.get('id')}@{meta.get('created_at') or '?'}"


def spent(project: Project, t: Target) -> float:
    """这个对象计入费用上限的金额：变更的（agents.charged），候选、草稿各自那一笔（报告的加估算的）。"""
    from . import agents  # 避免循环导入
    if t.kind == "change":
        return agents.charged(project, t.change_id)
    state = agents.load_state(project)
    own = (state.get("_candidate_cost") or {}).get(t.candidate) if t.kind == "candidate" \
        else (state.get("_draft_cost") or {}).get(draft_key(t.extra.get("meta") or {}))
    own = own or {}
    return round(float(own.get("usd") or 0.0) + float(own.get("unmetered_usd") or 0.0), 4)


def refusal(project: Project, t: Target, act: bool = True) -> str | None:
    """现在能不能讨论。不能时返回原因（给人看的话）。互斥的标记由调用方先拿到，这里再看有没有后台会话在跑。
    02-engine.md 30.2 的表：设计文档没写明的状态取更严的一边。
    act：变更的费用到了上限时，像调度器一样暂停它（--check 只看不做，传 False）。"""
    from . import agents, handoff, maintain, reqdoc, rereview  # 避免循环导入
    limit = agents.settings(project).get("max_cost_usd_per_change")
    if t.kind == "change":
        change = project.change(t.change_id)
        s = change.status
        stage, state = s["stage"], s["state"]
        if state in ("done", "cancelled"):
            return f"{t.id} 已经{'完成' if state == 'done' else '取消'}，不能再讨论"
        if handoff.suspended(s):
            return handoff.suspended_hint(t.id, s)
        if state == "blocked":
            # 交给人的暂停正是要人决定的时候：各阶段都能讨论（develop、deploy 只读）。因为费用到了上限暂停的不行：讨论还要花钱
            over = agents.over_budget(project, t.id)
            if handoff.paused_by(s, handoff.COST) or over is not None:
                return (f"{t.id} 因为 agent 费用到了上限（{limit} 美元）暂停着：讨论也要花钱，不能开。"
                        f"先决定要不要继续：aipm resume --change {t.id} --reason \"<为什么值得继续>\"（费用清零），再讨论")
            if stage not in PAUSED_ROLE:
                return f"{t.id} 在 {stage} 阶段暂停着：这个阶段没有可以讨论的角色。按 aipm status --change {t.id} 里的命令处理"
        elif stage not in STAGE_ROLE:
            return (f"{t.id} 在 {stage} 阶段 {state}：讨论只在 plan、design、architect 阶段（有要人看的文档），"
                    "或者变更暂停着、等人决定的时候可以开")
        if rereview.waiting(s):
            r = rereview.waiting(s)
            return (f"{t.id} 的 {stage} 已经由 {r.get('by')} 签名批准，正在等重新审查：这时不能讨论（改了文档那次签名就作废了）。"
                    f"要改就先撤回签名：aipm approve --withdraw --change {t.id} --reason \"<理由>\"")
        if state == "in_progress" and not (stage == "plan" and (s.get("origin") or {}).get("type") == "human"):
            return (f"{t.id} 的 {stage} 阶段进行中，由调度器启动 {STAGE_ROLE[stage]} 推进：现在不能讨论。"
                    "等它交审批（awaiting_approval）之后再讨论，或者先暂缓（aipm suspend）")
        if state not in ("in_progress", "awaiting_approval", "blocked"):
            return f"{t.id} 现在是 {stage} / {state}：不能讨论"
        running = agents.running_sessions(project, t.id)
        if running:
            return (f"{t.id} 还有 {len(running)} 个会话或引擎的动作在本机运行（"
                    + "、".join(r.get("role") or r.get("key") or "?" for r in running) + "）：等它们结束再讨论")
        over = agents.over_budget(project, t.id)
        if over is not None:
            if act:
                agents.cost_pause(project, t.id)
            return (f"{t.id} 的 agent 费用 {over:.2f} 美元，已到上限 {limit} 美元：" + ("已暂停，" if act else "")
                    + "等人决定（aipm resume 会把费用清零后继续）")
        return None
    if t.kind == "candidate":
        c = maintain.candidate(project, t.candidate)
        if c.get("status") != "pending":
            return f"{t.id} 的状态是 {c.get('status')}，不能再讨论它的需求文档"
        meta = reqdoc.doc_meta(c)
        if meta["state"] != "drafted":
            return f"{reqdoc.not_drafted_text(t.id, meta)}。讨论在需求文档起草好（drafted）之后才能开"
        problem = reqdoc.stored_problem(project, c)
        if problem:
            return f"{problem}，不能讨论。aipm dispatch --retry project:planner:{t.id} 让 AI 重新起草"
        lock = project.root / agents.LOCAL_DIR / "locks" / f"project_planner_{t.id}.lock"
        if _held(lock):
            return f"调度器启动的 planner 正在起草 {t.id} 的需求文档：等它结束再讨论"
    if t.kind == "draft":
        meta = t.extra.get("meta") or {}
        if meta.get("handed_in"):
            h = meta["handed_in"]
            return f"草稿 {t.id} 已经交给引擎，成了 {h.get('change_id')}：在那个变更上讨论（aipm discuss {h.get('change_id')}）"
    total = spent(project, t)
    if limit and total >= limit:
        return (f"{t.id} 的讨论和起草已经花了 {total:.2f} 美元，到了上限 {limit} 美元（agents.max_cost_usd_per_change）："
                "不能再讨论。" + ("批准成变更之后费用转到变更上" if t.kind == "candidate" else "交给引擎之后费用转到变更上"))
    return None


def offer(project: Project, change_id: str) -> dict:
    """给 aipm status、aipm inbox 看的：这个变更现在能不能开讨论（和 aipm discuss --check 同一套判断，不暂停、不拿标记），
    和谁讨论、是不是只读：{"allowed", "role", "stage", "read_only", "reason"}。role 是这时打开会用的角色，没有时 null；
    已经有讨论开着时 allowed 是 false（开着的那个在 discussion 里）。只读。"""
    try:
        t = resolve(project, change_id)
    except AipmError as e:
        return {"allowed": False, "role": None, "stage": None, "read_only": False, "reason": str(e)}
    try:
        ok, why = hooked(project, command_for(project, settings(project)))
        why = None if ok else why + "（讨论会改等审批的文档，不带守卫不开）"
        why = why or (None if t.role else f"{change_id} 现在没有可以讨论的角色")
        why = why or ("已经有一个讨论开着" if active(project, change_id) else None) or refusal(project, t, act=False)
    except AipmError as e:
        why = str(e)
    return {"allowed": why is None, "role": t.role or None, "stage": t.stage, "read_only": t.read_only, "reason": why}


def _held(lock: Path) -> bool:
    if not lock.is_file():
        return False
    with lock.open("r", encoding="utf-8") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
    return False


# ---------- 提示词 ----------

def _base_prompt(project: Project, role: str) -> str:
    local = project.root / "prompts" / f"{role}.md"
    base = local if local.is_file() else resource_root() / "templates" / "prompts" / f"{role}.md"
    if not base.is_file():
        raise AipmError(f"没有角色 {role} 的提示词（{local}）。")
    return base.read_text(encoding="utf-8").rstrip()


def first_prompt(project: Project, t: Target, message: str) -> str:
    """新会话的第一轮：角色的提示词，加上这是一次讨论、讨论的规矩和对象，最后是人说的话。之后的每一轮只发人说的话。"""
    lines = [_base_prompt(project, t.role), "", "## 这一次：和人讨论", "",
             "这不是调度器派给你的任务，是人在和你讨论。按人说的回答、修改；人没让你改的不要改。",
             "规矩（引擎强制，和你平常的会话一样的守卫）：",
             "- 人在讨论里说的话不是批准，你做的任何事也不算批准：批准、驳回、回答待定问题只能由人用签名的命令做。",
             "- 你不能运行改变状态的 aipm 命令（submit、task、cr、review、escalate……），只能运行只读的（status、check、"
             "open-question list、candidate show、draft show……）。",
             "- 你只能写你这个角色平常能写的文件。" if not t.read_only else
             "- 这次讨论只读：你能读文件、运行只读的命令（git status、diff、log、show 这类），任何写入都会被拒绝"
             "（主检出、变更的工作区、各单元的工作区都一样；系统临时目录除外），也不能提交。"]
    if t.kind == "change":
        s = project.change(t.change_id).status
        if not t.read_only:
            lines.append("- 改了已经独立审查过的内容，那次审查就作废了：人批准时引擎会先记下签名，等重新审查通过才生效。")
        lines += ["", f"讨论的是变更 {t.change_id}《{s['title']}》，通道 {s['lane']}，阶段 {s['stage']}，状态 {s['state']}。",
                  f"文档在 changes/{t.change_id}/ 下。工作目录：{t.cwd}"]
        if s["state"] == "blocked":
            lines += paused_lines(t.change_id, s)
    elif t.kind == "candidate":
        lines += ["", f"讨论的是需求候选 {t.candidate}《{t.title}》的需求文档（还没有变更）。",
                  f"文档在工作目录 {t.cwd} 的 intent.md 和 trace.yaml（只写 success_criteria）；它们现在是存下的那一版。",
                  f"改好后运行 aipm candidate draft {t.candidate} --lane <minor|feature|critical> --reason \"<理由>\" 存下："
                  "引擎核对通过才存，人看到的是存下的那一版。主检出的代码和文档只读。"]
    else:
        meta = t.extra.get("meta") or {}
        lines += ["", f"讨论的是人的草稿 {t.draft}《{t.title}》（建议的通道 {meta.get('lane')}）。还没有变更。",
                  f"文档在工作目录 {t.cwd} 的 intent.md 和 trace.yaml（只写 success_criteria）。draft.yaml 由人改，"
                  "你对通道的建议直接告诉人。主检出的代码和文档只读。",
                  "待定问题由人在草稿页的“待定问题”里点选或写答案（命令是 aipm open-question resolve <编号> --draft "
                  f"{t.draft}，不用签名），讨论开着也能答。人在讨论里说了答案，就请他到那里点一下，不要自己勾问题、写答案。"
                  "人答完之后 intent.md 会变：再改之前重新读一遍；人让你把正文改得和答案一致时照改。"]
    lines += ["", "## 人说", "", message]
    return "\n".join(lines) + "\n"


def paused_lines(change_id: str, s: dict) -> list[str]:
    """变更暂停着（交给人处理）时第一轮提示词里的暂停记录（status.paused，02-engine.md 19.1）和这次讨论的分工。"""
    p = s.get("paused") or {}
    lines = ["", "## 这个变更暂停着，等人决定", "",
             f"- 暂停的原因：{s.get('blocked_reason') or '（没有写明）'}",
             f"- 哪个闸门或事由：{p.get('gate') or '（没有写明）'}" + (f"（暂停之前是 {p['from']}）" if p.get("from") else "")]
    if p.get("quote"):
        lines += ["- 原话：", "", "```", str(p["quote"]), "```"]
    if p.get("commands"):
        lines += ["- 人接下来能运行的命令："] + [f"  - {c}" for c in p["commands"]]
    asked = [q for q in s.get("questions") or [] if q.get("answer") is None]
    if asked:
        lines += ["- 还没回答的上报问题："] + [f"  - {q['id']}（{q.get('role')}，{q.get('stage')} 阶段）：{q.get('text')}" for q in asked]
    lines += ["", "这次讨论是帮人弄清楚情况、做决定：你可以解释发生了什么、为什么停下、给建议，指出每条命令会带来什么后果"
              "（例如恢复之后谁接着做、退回会作废什么、取消会丢掉什么）。",
              f"恢复（aipm resume）、退回（aipm regress）、取消（aipm cancel）、回答上报的问题（aipm answer）、裁决变更请求"
              f"（aipm cr resolve）只能由人在讨论之外用签名的命令做：你不能运行它们，也不要说已经替人做了。"
              f"人要做的话，先结束这次讨论（讨论开着时引擎拒绝这些命令，暂缓和取消除外），再运行命令（变更 {change_id}）。"]
    return lines


# ---------- 输出 ----------

def describe(line: str) -> tuple[str, str | None, object]:
    """会话的一行输出 → （种类，给人看的文字，原样的数据）。种类：text、tool、tool_result、system、delta、result、raw。"""
    text = line.rstrip("\n")
    if not text.strip().startswith("{"):
        return "raw", text, None
    try:
        d = json.loads(text)
    except ValueError:
        return "raw", text, None
    if not isinstance(d, dict):
        return "raw", text, d
    kind = d.get("type")
    if kind == "assistant":
        blocks = ((d.get("message") or {}).get("content") or []) if isinstance(d.get("message"), dict) else []
        words = [b.get("text") for b in blocks if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
        tools = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
        if words:
            return "text", "\n".join(words), d
        if tools:
            return "tool", "、".join(str(b.get("name")) for b in tools), d
        return "text", None, d
    if kind == "user":
        return "tool_result", None, d
    if kind == "stream_event":
        delta = ((d.get("event") or {}).get("delta") or {}) if isinstance(d.get("event"), dict) else {}
        return "delta", delta.get("text") if isinstance(delta, dict) else None, d
    if kind == "result" or "total_cost_usd" in d:
        return "result", d.get("result") if isinstance(d.get("result"), str) else None, d
    if kind == "system":
        return "system", d.get("subtype"), d
    return "raw", None, d


# ---------- 进行讨论 ----------

class Channel:
    """标准输入、标准输出和讨论的记录（本机文件）。写标准输出加锁：读标准输入的线程也会写（收到、拒绝）。"""

    def __init__(self, out, transcript: Path, discussion_id: str):
        self.out, self.transcript, self.id = out, transcript, discussion_id
        self.lock = threading.Lock()
        transcript.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, type_: str, **fields) -> dict:
        from .cachecost import stamp  # 避免循环导入
        event = {"type": type_, "at": stamp(time.time()), "discussion": self.id, **fields}
        line = json.dumps(event, ensure_ascii=False)
        with self.lock:
            try:
                self.out.write(line + "\n")
                self.out.flush()
            except (OSError, ValueError):
                pass  # 读的一方走了：讨论照常收尾
            try:
                with self.transcript.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"dir": "out", **event}, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return event

    def received(self, raw: str) -> None:
        from .cachecost import stamp  # 避免循环导入
        with self.lock:
            try:
                with self.transcript.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"dir": "in", "at": stamp(time.time()), "line": raw[:20000]}, ensure_ascii=False) + "\n")
            except OSError:
                pass


class Session:
    """一次讨论（一个进程）。"""

    def __init__(self, project: Project, t: Target, conf: dict, command: str, channel: Channel, marker: Marker, run_queued,
                 fresh: bool):
        self.project, self.t, self.conf, self.command, self.ch, self.marker = project, t, conf, command, channel, marker
        self.run_queued, self.fresh = run_queued, fresh
        self.inbox: queue.Queue = queue.Queue()
        self.stop_turn = threading.Event()
        self.ending: str | None = None
        self.in_turn = False
        self.turns = 0
        self.cost = 0.0
        self.counter = 0
        self.conversation = self._conversation()

    # ---- 会话编号：同一个讨论进程里一直接着；换了进程，在缓存保留时长之内、角色和阶段没变时接着上一次的 ----
    def _conversation(self) -> dict:
        from . import agents  # 避免循环导入
        from .cachecost import TTL_SECONDS
        state = agents.load_state(self.project)
        last = (state.get("_discussion") or {}).get(self.t.id) or {}
        fresh_mark = (state.get("_fresh") or {}).get(self.t.change_id) if self.t.change_id else None
        why = None
        if self.fresh:
            why = "asked"
        elif not last.get("session"):
            why = "first"
        elif last.get("role") != self.t.role or last.get("stage") != self.t.stage:
            why = "stage"
        elif fresh_mark and (last.get("ended_at") or "") <= fresh_mark["at"]:
            why = fresh_mark.get("why") or "regress"
        else:
            gap = agents._seconds_between(last.get("ended_at") or "", now())
            if gap is None or gap > TTL_SECONDS[self.conf["cache_ttl"]]:
                why = "expired"
        if why:
            return {"session": str(uuid.uuid4()), "started": False, "resumed": False, "fresh_reason": why, "billed": None}
        return {"session": last["session"], "started": True, "resumed": True, "fresh_reason": None,
                "billed": last.get("session_cost_usd")}

    def _save_conversation(self, ended_at: str) -> None:
        from . import agents, maintain  # 避免循环导入
        with maintain.project_lock(self.project):
            state = agents.load_state(self.project)
            entry = state.setdefault("_discussion", {}).setdefault(self.t.id, {})
            entry.update(kind=self.t.kind, role=self.t.role, stage=self.t.stage, session=self.conversation["session"] if
                         self.conversation["started"] else None, ended_at=ended_at,
                         session_cost_usd=self.conversation.get("billed"), turns=int(entry.get("turns") or 0) + 1)
            agents.save_state(self.project, state)

    # ---- 读标准输入 ----
    def reader(self, inp) -> None:
        for raw in iter(inp.readline, ""):
            self.ch.received(raw)
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                self.ch.emit("error", error="这一行不是 JSON，没有处理", line=raw[:200])
                continue
            if not isinstance(msg, dict) or msg.get("type") not in ("message", "interrupt", "end", "ping"):
                self.ch.emit("error", error="认不出的消息：type 只能是 message、interrupt、end、ping", line=raw[:200])
                continue
            if msg["type"] == "interrupt" and self.in_turn:  # 打断这一轮：结果在 turn_done 的 interrupted 里，不另回话
                self.stop_turn.set()
                continue
            if msg["type"] == "end":
                self.ending = self.ending or "end"
                if self.in_turn:
                    self.stop_turn.set()
            self.inbox.put(msg)  # 一轮进行中发来的消息排队，这一轮结束后按顺序发出
        self.ending = self.ending or "eof"
        if self.in_turn:
            self.stop_turn.set()
        self.inbox.put({"type": "eof"})

    # ---- 主循环 ----
    def loop(self) -> str:
        idle = self.conf["idle_minutes"] * 60
        self.marker.refresh(idle, False)
        while True:
            if self.marker.expired():
                return "idle"
            try:
                msg = self.inbox.get(timeout=IDLE_POLL)
            except queue.Empty:
                continue
            kind = msg.get("type")
            if kind == "eof":
                return "eof"
            if kind == "end":
                return "end"
            if kind == "ping":
                self.ch.emit("pong")  # 不算活动：客户端自动发的 ping 不该让一次忘了关的讨论一直挡着调度器
                continue
            if kind == "interrupt":
                self.ch.emit("error", error="现在没有进行中的一轮，没有可以打断的")
                continue
            text = msg.get("text")
            if not isinstance(text, str) or not text.strip():
                self.ch.emit("error", error="message 要有 text（人说的话）", message_id=msg.get("id"))
                continue
            why = self.recheck()
            if why:
                self.ch.emit("error", error=why, message_id=msg.get("id"))
                return self.ending or self.stopped_reason
            self.counter += 1
            mid = str(msg.get("id") or f"m{self.counter}")
            self.turn(mid, text)
            if self.ending:
                return self.ending
            why = self.recheck()
            if why:
                self.ch.emit("error", error=why)
                return self.stopped_reason
            self.marker.refresh(idle, False)

    stopped_reason = "no_longer_allowed"

    def recheck(self) -> str | None:
        """每一轮之前和之后：还能不能接着讨论（变更被暂停、审批了、到了费用上限……）。不能时记下关闭的原因。"""
        if self.marker.expired():
            self.stopped_reason = "expired"
            return "讨论的标记过期了"
        try:
            t = resolve(self.project, self.t.id)
        except AipmError as e:
            self.stopped_reason = "no_longer_allowed"
            return str(e)
        if t.kind == "change" and (t.role != self.t.role or t.stage != self.t.stage):
            self.stopped_reason = "no_longer_allowed"
            if t.stage == self.t.stage:  # develop、deploy 离开了暂停：这个阶段不再有可以讨论的角色
                return f"{t.id} 已经不再暂停着，这次讨论（{self.t.stage} 的 {self.t.role}，只在暂停时可以）结束"
            return f"{t.id} 已经到了 {t.stage} 阶段，这次讨论（{self.t.stage} 的 {self.t.role}）结束"
        self.t.extra = t.extra or self.t.extra
        why = refusal(self.project, self.t)
        if why:
            self.stopped_reason = "over_budget" if "上限" in why else "no_longer_allowed"
        return why

    # ---- 一轮 ----
    def turn(self, mid: str, text: str) -> None:
        from . import agents, isolation, proc  # 避免循环导入
        from .cachecost import configured_ttl, session_cache, stamp
        project, t = self.project, self.t
        sent = time.time()
        self.stop_turn.clear()
        self.in_turn = True
        minutes = self.conf["turn_minutes"]
        self.marker.refresh(minutes * 60 + TURN_MARGIN, True)
        self.ch.emit("accepted", message_id=mid, sent_at=stamp(sent))
        conv = self.conversation
        resumed = conv["started"]
        prompt = text + "\n" if resumed else first_prompt(project, t, text)
        base = project.root / agents.LOCAL_DIR
        (base / "prompts").mkdir(parents=True, exist_ok=True)
        prompt_file = base / "prompts" / f"discuss-{t.id}.md"
        prompt_file.write_text(prompt, encoding="utf-8")
        conf = agents.settings(project)
        job = agents.Job(t.job_key, "agent", t.role, t.change_id, t.cwd, "和人讨论", candidate=t.candidate)
        env = agents.session_env(project)
        env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = self.conf["cache_ttl"]
        plan = isolation.plan(project, "session")
        replace = plan.isolated and bool(plan.conf.get("session_replace_sandbox"))
        env.update(AIPM_ROLE=t.role, AIPM_STATE_ROOT=str(project.root), AIPM_PROMPT_FILE=str(prompt_file), AIPM_PROMPT=prompt,
                   AIPM_WORK_ROOT=str(t.cwd), AIPM_CLAUDE_SETTINGS=str(agents.claude_settings(project, replace)),
                   AIPM_DISCUSSION=self.marker.info["token"],
                   AIPM_SESSION_ARGS=f"--resume {conv['session']}" if resumed else f"--session-id {conv['session']}")
        model, effort = agents.model_for(project, job), str(agents.unit_setting(conf, "efforts", job, ""))
        env.update(AIPM_MODEL=model, AIPM_EFFORT=effort)
        for key, value in (("AIPM_CHANGE", t.change_id), ("AIPM_CANDIDATE", t.candidate), ("AIPM_DRAFT", t.draft)):
            if value:
                env[key] = value
        command = self.command
        box = None
        if plan.status == "refused":  # 打开时核对过；中途变成用不上（自检过期）：这一轮不启动
            self.in_turn = False
            self.ch.emit("turn_done", message_id=mid, ok=False, exit=None, error=plan.label(), cost_usd=0.0)
            self.ending = self.ending or "no_longer_allowed"
            return
        if plan.isolated:
            box = agents._isolate(project, job, plan, env, prompt_file, command=command)
            command = box["command"]
        outbox = t.cwd / agents.OUTBOX
        arrivals: list[tuple[str, str]] = []
        seq = {"n": 0, "first": None, "last": None}

        def on_line(line: str) -> None:
            at = stamp(time.time())
            arrivals.append((at, line))
            seq["n"] += 1
            seq["first"] = seq["first"] or at
            seq["last"] = at
            kind, words, data = describe(line)
            fields = {"message_id": mid, "seq": seq["n"], "arrived_at": at, "kind": kind, "text": words}
            if data is not None:
                fields["data"] = data
            self.ch.emit("output", **fields)

        clock = time.time()
        try:
            r = proc.stream(command, cwd=t.cwd, env=env, timeout=minutes * 60, on_line=on_line,
                            should_stop=lambda: self.stop_turn.is_set() or self.marker.expired())
        finally:
            if box is not None:
                box["broker"].stop()
                shutil.rmtree(box["control"], ignore_errors=True)
                shutil.rmtree(box["scratch"], ignore_errors=True)
        ended = time.time()
        self.in_turn = False
        output = r["stdout"] + r["stderr"]
        usage = agents.read_usage(project, output)
        reported = usage.get("cost_usd")
        cost = agents.own_cost(reported, conv.get("billed"))
        unread = usage.get("unreadable")
        if conv["started"] or r["exit"] == 0 or f'"session_id": "{conv["session"]}"' in output or \
                f'"session_id":"{conv["session"]}"' in output:
            conv["started"] = True  # 会话已经存在：下一轮接着它（--resume）
        if reported is not None:
            conv["billed"] = reported if conv.get("billed") is None or reported >= (conv.get("billed") or 0) else \
                round((conv.get("billed") or 0) + reported, 6)
        cache = session_cache(arrivals, configured_ttl(command, env))
        seconds = round(ended - clock)
        charged = agents.charge_discussion(project, t.kind, t.change_id or t.candidate or draft_key(t.extra.get("meta") or {}),
                                           cost, usage.get("assumed_usd") if unread else None, seconds)
        self.cost = round(self.cost + (cost or 0.0) + (usage.get("assumed_usd") or 0.0 if unread else 0.0), 6)
        self.turns += 1
        settled = self._settle_outbox(outbox)
        ended_at = stamp(ended)
        self._save_conversation(now())
        interrupted = r["stopped"] and not self.marker.expired()
        result = {"message_id": mid, "ok": r["exit"] == 0 and not usage.get("is_error"), "exit": r["exit"],
                  "timed_out": r["timed_out"], "interrupted": interrupted, "sent_at": stamp(sent),
                  "first_output_at": seq["first"], "last_output_at": seq["last"], "ended_at": ended_at, "seconds": seconds,
                  "cost_usd": cost, "usage": "unreadable" if unread else "read", "usage_problem": unread,
                  "cost_assumed_usd": usage.get("assumed_usd") if unread else None, "tokens": usage.get("tokens"),
                  "turns": usage.get("turns"), "model": usage.get("model"), "model_configured": model,
                  "cache": cache, "session": conv["session"], "resumed": resumed, "charged_usd": charged,
                  "outbox": settled}
        self.ch.emit("turn_done", **result)
        self._log("turn", **{k: v for k, v in result.items() if k not in ("outbox",)},
                  outbox=[{"argv": o.get("argv"), "ok": o.get("ok")} for o in settled] or None)
        from . import state as store  # 避免循环导入
        store.checkpoint(f"讨论 {t.id} 的一轮")

    def _settle_outbox(self, outbox: Path) -> list[dict]:
        """这一轮里会话留进待办箱的命令（会话写不了主检出时）：讨论开着时调度器不代执行它们，由这里处理。
        候选的讨论只代执行 aipm candidate draft <这条候选>（和调度器一样的核对）；别的一律不执行（讨论不能改状态），说明原因。"""
        from . import agents  # 避免循环导入
        if not outbox.is_file():
            return []
        if self.t.kind == "candidate":
            return agents.drain_one(self.project, outbox, self.run_queued)
        entries = []
        for line in outbox.read_text(encoding="utf-8").splitlines():
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
        outbox.unlink()
        return [{"argv": e.get("argv"), "role": e.get("role"), "ok": False,
                 "output": "讨论里不能改变引擎的状态：待办箱里的这条命令没有执行"} for e in entries if isinstance(e, dict)]

    def _log(self, event: str, **fields) -> None:
        from . import history  # 避免循环导入
        t = self.t
        history.log(self.project, {"type": "discussion", "event": event, "discussion": self.ch.id, "kind": t.kind, "target": t.id,
                                   "change": t.change_id, "subject": None if t.change_id else t.id, "role": t.role,
                                   "stage": t.stage, **{k: v for k, v in fields.items() if v is not None}})


def run(project: Project, target: str, *, fresh: bool = False, check_only: bool = False, inp=None, out=None,
        run_queued=None) -> int:
    """aipm discuss 的主体。返回退出码：拒绝 2；人结束、断开、空闲过期 0；引擎叫停（到了费用上限、不能再讨论、标记过期）1。"""
    import sys

    from . import agents, isolation  # 避免循环导入
    inp = inp or sys.stdin
    out = out or sys.stdout
    t = resolve(project, target)
    conf = settings(project)
    discussion_id = uuid.uuid4().hex[:12]
    ch = Channel(out, project.root / TRANSCRIPTS / f"{t.id}.jsonl", discussion_id)

    def refused(why: str) -> int:
        ch.emit("refused", target=t.id, kind=t.kind, reason=why, protocol=PROTOCOL)
        return 2

    try:
        command = command_for(project, conf)
    except AipmError as e:
        return refused(str(e))
    ok, why = hooked(project, command)
    if not ok:
        return refused(why + "（讨论会改等审批的文档，不带守卫不开）")
    if not t.role:
        return refused(f"{t.id} 现在没有可以讨论的角色")
    plan = isolation.plan(project, "session")
    if plan.status == "refused":
        return refused(plan.label())
    token = uuid.uuid4().hex
    info = {"id": discussion_id, "token": token, "kind": t.kind, "target": t.id, "role": t.role, "stage": t.stage,
            "change_id": t.change_id, "pid": os.getpid(), "started_at": now(), "last_active_at": now(),
            "expires": time.time() + 60, "expires_at": None, "in_turn": False}
    marker = Marker.acquire(project, t.id, info)
    if marker is None:
        found = active(project, t.id) or {}
        return refused(f"{t.id} 已经有一个讨论开着（进程 {found.get('pid') or '不详'}，{found.get('started_at') or '刚开始'} 开始）")
    try:
        why = refusal(project, t, act=not check_only)  # 先拿标记再看有没有后台会话：调度器先拿会话的锁再看标记，两边总有一边看得到另一边
        if why:
            return refused(why)
        if check_only:
            ch.emit("allowed", target=t.id, kind=t.kind, role=t.role, protocol=PROTOCOL, stage=t.stage, read_only=t.read_only)
            return 0
        if t.kind == "candidate":
            from . import reqdoc  # 避免循环导入
            reqdoc.sync_work_dir(project, t.candidate)
        session = Session(project, t, conf, command, ch, marker, run_queued, fresh)
        marker.refresh(conf["idle_minutes"] * 60, False)
        conv = session.conversation
        opened = {"target": t.id, "kind": t.kind, "role": t.role, "stage": t.stage, "change_id": t.change_id,
                  "candidate": t.candidate, "draft": t.draft, "cwd": str(t.cwd), "protocol": PROTOCOL,
                  "session": conv["session"], "resumed": conv["resumed"], "fresh_reason": conv["fresh_reason"],
                  "cache_ttl": conf["cache_ttl"], "turn_minutes": conf["turn_minutes"], "idle_minutes": conf["idle_minutes"],
                  "expires_at": marker.info.get("expires_at"), "guarded": True, "isolation": plan.status,
                  "spent_usd": spent(project, t), "limit_usd": agents.settings(project).get("max_cost_usd_per_change"),
                  "read_only": t.read_only, "paused": t.kind == "change" and project.change(t.change_id).status["state"] == "blocked"}
        ch.emit("opened", **opened)
        session._log("opened", session=conv["session"], resumed=conv["resumed"], fresh_reason=conv["fresh_reason"],
                     cache_ttl=conf["cache_ttl"], isolation=plan.status)
        reader = threading.Thread(target=session.reader, args=(inp,), daemon=True)
        reader.start()
        try:
            reason = session.loop()
        except Exception as e:  # noqa: BLE001  讨论自己出错：照样关闭、清掉标记，原因给客户端
            ch.emit("error", error=f"{type(e).__name__}：{e}")
            reason = "error"
        ch.emit("closed", reason=reason, turns=session.turns, cost_usd=round(session.cost, 6))
        session._log("closed", reason=reason, turns=session.turns, cost_usd=round(session.cost, 6))
        return 0 if reason in ("end", "eof", "idle") else 2 if reason == "error" else 1
    finally:
        marker.release()
