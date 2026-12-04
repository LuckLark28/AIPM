"""失败的归属（审查报告 C4）：每个闸门没通过时归谁处理，调度器按归属处理，不分阶段。

每个闸门在 gates.OWNERS 里声明归属，没有默认值。route() 把一次闸门运行的失败逐条分给：
- 某个角色：带着原话启动它（plan、design、architect、deploy 由调度器启动这个阶段的角色，develop 由引擎退回返工）。
  被退回的次数有上限（thresholds.max_rework_rounds，事故的修复用 monitoring.incident_fix 里的次数），用完交给人。
- 引擎：引擎自己做（升级通道、跟上主干）。
- 人：暂停、带着原话交给人（handoff.pause），不启动任何角色，不等“连续没有进展”。
- 审批：归人回答、走正常的审批（待定问题），由提交转给人。
- 审查：要请独立的 reviewer 审（D4、A4、V10：没审、在等、内容变了、审查者漏了条目），引擎请求审查、调度器启动 reviewer。
分不出归属的失败一律交给人。规则见 docs/design/02-engine.md 第 19 节。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import handoff, permissions, units
from .repo import Change, Project

# 每个阶段由调度器启动、能修这个阶段闸门的角色。“role:X” 的 X 不在这里时（例如 deploy 阶段的 dev），等于没有人能修，交给人
STAGE_ROLES = {"plan": ("planner",), "design": ("designer",), "architect": ("architect", "reviewer"),
               "develop": ("dev", "test", "e2e", "architect"), "deploy": ("releaser",)}
TRACE_WRITER = {"plan": "planner", "design": "designer", "architect": "architect"}
# 有自己的上限、不算返工的闸门：审查的来回由审查轮数限制（thresholds.max_review_rounds，用完交给人）
SELF_BOUNDED = {"A4", "D4"}


@dataclass
class Routed:
    """一次闸门运行的失败按归属分好：{归属: {闸门: [原话]}}。归属是 role:<角色>、unit:<工作单元>（develop）、engine、human、approval。"""
    owned: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)

    def add(self, owner: str, gate: str, messages: list[str]) -> None:
        if messages:
            self.owned.setdefault(owner, {}).setdefault(gate, []).extend(messages)

    def roles(self) -> dict[str, dict[str, list[str]]]:
        return {o.split(":", 1)[1]: g for o, g in self.owned.items() if o.startswith("role:")}

    def units(self) -> dict[str, dict[str, list[str]]]:
        """develop：落到各工作单元上的失败 {单元: {闸门: [原话]}}。"""
        return {o.split(":", 1)[1]: g for o, g in self.owned.items() if o.startswith("unit:")}

    @property
    def human(self) -> dict[str, list[str]]:
        return self.owned.get("human") or {}

    @property
    def engine(self) -> dict[str, list[str]]:
        return self.owned.get("engine") or {}

    @property
    def approval(self) -> dict[str, list[str]]:
        return self.owned.get("approval") or {}

    @property
    def review(self) -> dict[str, list[str]]:
        return self.owned.get("review") or {}

    def lines(self, owner: str) -> list[str]:
        """给角色看的原话：每条前面写上是哪个闸门。"""
        return [f"{g} {self.titles.get(g, '')}：{m}" for g, ms in (self.owned.get(owner) or {}).items() for m in ms]


# ---------- 逐条分的规则（gates.OWNERS 里的 split:<名字>） ----------

def _structure(change: Change, stage: str, messages: list[str]) -> dict[str, list[str]]:
    """G0：status.yaml 的问题角色写不了，归人；trace.yaml 的归这个阶段写它的角色，别的阶段归人。"""
    writer = TRACE_WRITER.get(stage)
    out: dict[str, list[str]] = {}
    for m in messages:
        out.setdefault(f"role:{writer}" if writer and m.startswith("trace.yaml") else "human", []).append(m)
    return out


def _lane(change: Change, stage: str, messages: list[str]) -> dict[str, list[str]]:
    """G2：命中升级规则的归引擎（调度器在启动任何角色之前就升级通道）；违反当前通道的硬限制归人。"""
    out: dict[str, list[str]] = {}
    for m in messages:
        engine = m.startswith("需要升级到") or m.startswith("运行 aipm lane verify")
        out.setdefault("engine" if engine else "human", []).append(m)
    return out


def _tasks(change: Change, stage: str, messages: list[str]) -> dict[str, list[str]]:
    """V1：没做完的任务归任务的工作单元。"""
    trace = change.trace or {}
    unit_of = {t["id"]: units.task_unit_id(trace, t) for t in trace.get("tasks") or []}
    out: dict[str, list[str]] = {}
    for m in messages:
        found = sorted({unit_of[t] for t in unit_of if t in m and unit_of[t]})
        for u in found or [None]:
            out.setdefault(f"unit:{u}" if u else "human", []).append(m)
    return out


def implementers(change: Change, acs: set[str] | None = None) -> list[str]:
    """实现类的工作单元。给了验收标准时，只要任务覆盖了其中某一条的那些；一个都对不上时是全部实现类的单元。"""
    trace = change.trace or {}
    impl = [u.id for u in units.with_tasks(trace) if u.cls == "impl"]
    if acs:
        hit = [uid for uid in impl if any(set(t.get("covers") or []) & acs for t in units.tasks(trace, uid))]
        return hit or impl
    return impl


def _suite(change: Change, stage: str, messages: list[str]) -> dict[str, list[str]]:
    """V2、R1 稳定失败（偶发的、能认出是哪些登记测试的，由检查自己写在 Result.owned 里）：develop 归实现类的工作单元
    （它认为测试有错可以提出争议），认不出是哪个测试时是全部实现类的单元；这个变更没有实现类的单元、或者在 deploy 阶段
    （两个各自通过了闸门的改动合在一起出的问题），归人。"""
    found = implementers(change) if stage == "develop" else []
    if found:
        return {f"unit:{u}": list(messages) for u in found}
    return {"human": list(messages)}


def test_owners(change: Change, messages: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    """说明以测试 ID 开头的（V7、V9）：按“测试 → 任务 → 工作单元”找到是谁写的。返回（{单元: 说明}，找不到归属的）。
    开头可以是这个变更的测试编号（TS-01），也可以是唯一编号（CHG-0003:TS-01）。"""
    trace = change.trace or {}
    task_of = {t["id"]: t["task"] for t in trace.get("tests") or []}
    out: dict[str, list[str]] = {}
    lost = []
    for message in messages:
        head = message.split("：", 1)[0]
        if head.startswith(f"{change.id}:"):
            head = head.split(":", 1)[1]
        found = units.of_task(trace, task_of.get(head)) if task_of.get(head) else None
        if found:
            out.setdefault(found.id, []).append(message)
        else:
            lost.append(message)
    return out, lost


def path_owners(change: Change, messages: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    """说明以测试文件的路径开头的（V8）：任务范围包含这个文件的工作单元负责，验证类的优先。返回（{单元: 说明}，找不到归属的）。"""
    trace = change.trace or {}
    out: dict[str, list[str]] = {}
    orphans = []
    for message in messages:
        path = message.split("：", 1)[0]
        found = [u for u in units.with_tasks(trace) if any(permissions.matches(path, t.get("scope") or []) for t in units.tasks(trace, u.id))]
        writers = [u.id for u in found if u.verifies] or [u.id for u in found]
        if not writers:
            orphans.append(message)
        for uid in writers:
            out.setdefault(uid, []).append(message)
    return out, orphans


def _by(found: tuple[dict[str, list[str]], list[str]]) -> dict[str, list[str]]:
    owned, lost = found
    out = {f"unit:{u}": ms for u, ms in owned.items()}
    if lost:
        out["human"] = lost
    return out


def _review(change: Change, stage: str, messages: list[str]) -> dict[str, list[str]]:
    """D4、A4、V10：审查记录总在 Result.owned 里分好（review.gate）。到这里说明没有分，分不出就交给人。"""
    return {"human": list(messages)}


SPLITS = {
    "review": _review,
    "structure": _structure,
    "lane": _lane,
    "tasks": _tasks,
    "suite": _suite,
    "test_id": lambda change, stage, messages: _by(test_owners(change, messages)),
    "test_path": lambda change, stage, messages: _by(path_owners(change, messages)),
}
KINDS = ("human", "engine", "approval", "review")


def valid(spec: str) -> bool:
    """一条归属声明写得对不对（tests/test_ownership.py 用）。config：可配置的检查（Q 加数字），每一项的归属写在 aipm.yaml 里（quality.py 核对）。"""
    if spec in KINDS or spec == "config":
        return True
    kind, _, name = spec.partition(":")
    if kind == "role":
        return any(name in roles for roles in STAGE_ROLES.values()) or name in ("arbiter", "triager")
    return kind == "split" and name in SPLITS


def route(change: Change, stage: str, results) -> Routed:
    """把一次闸门运行里没通过的项按归属分好。检查自己写了归属（Result.owned）的用它的；
    否则按 gates.OWNERS。归到这个阶段启动不了的角色的、分不出归属的，都归人。没有声明归属的闸门也归人（不会发生：有测试）。"""
    from . import gates  # 避免循环导入

    out = Routed()
    allowed = STAGE_ROLES.get(stage, ())
    trace = change.trace or {}
    for r in results:
        if r.status != "fail":
            continue
        out.titles[r.id] = r.title
        spec = gates.owner_spec(r.id) or "human"
        if r.owned:
            parts = r.owned
        elif spec.startswith("split:"):
            parts = SPLITS[spec.split(":", 1)[1]](change, stage, r.messages)
        else:
            parts = {spec: list(r.messages)}
        for owner, messages in parts.items():
            for target in _develop_owners(trace, stage, owner):
                if target.startswith("role:") and target.split(":", 1)[1] not in allowed:
                    target = "human"
                out.add(target, r.id, messages)
    return out


def _develop_owners(trace: dict, stage: str, owner: str) -> list[str]:
    """develop 的活由工作单元做（审查报告 G1）：归 dev、test、e2e 的（审查者写的归属、可配置检查的 role:dev）落到这个角色的全部单元上，
    归某个单元的（unit:<名字>，名字也可以是角色名）落到那个单元；落不到任何单元上的交给人。别的阶段没有单元，unit: 一律交给人。"""
    kind, _, name = owner.partition(":")
    if kind == "unit":
        found = units.resolve(trace, name) if stage == "develop" else []
        return [f"unit:{u.id}" for u in found] or ["human"]
    if kind == "role" and stage == "develop" and name in units.TASK_ROLES:
        return [f"unit:{u.id}" for u in units.resolve(trace, name)] or ["human"]
    return [owner]


# ---------- 退回角色：次数有上限 ----------

def verifier(change: Change, name: str) -> bool:
    """这个名字（工作单元或角色）是不是写测试的（验证类）。"""
    found = units.resolve(change.trace, name)
    return bool(found) and all(u.verifies for u in found) if found else name in ("test", "e2e")


def rework_limit(project: Project, change: Change, role: str) -> int:
    """一个角色（develop 是工作单元）最多被退回返工几次。事故的修复用 monitoring.incident_fix 里的次数：写复现测试的（验证类）
    reproduce_attempts，其余（修复的实现）fix_attempts。其余变更用 thresholds.max_rework_rounds。"""
    if change.status.get("incident"):
        from . import incident  # 避免循环导入
        conf = incident.settings(project)
        return int(conf["reproduce_attempts"] if verifier(change, role) else conf["fix_attempts"])
    return int((project.config.get("thresholds") or {}).get("max_rework_rounds", 3))


WHAT = {"merge": "提交仍不合规", "tests": "测试仍不通过", "evidence": "登记的测试仍然核对不上",
        "reproduce": "复现测试仍然没有在出问题的提交上复现故障", "flaky": "它写的测试仍然时过时不过",
        "gates": "它该修的闸门仍然没有通过", "review": "代码审查仍然不通过", "quality": "可配置的检查仍然不通过"}
KIND_GATE = {"merge": handoff.MERGE, "tests": "V2", "evidence": "V7", "reproduce": "V9", "flaky": "V2", "review": "V10"}
REVIEW_GATES = {"A4": "plan", "D4": "spec", "V10": "code"}


def _exhausted(change: Change, role: str, kind: str, reasons: list[str], limit: int, gate: str | None) -> str:
    """次数用完：交给人。事故的修复先记下结局（复现不了 / 修不好），再暂停。返回提醒信号。"""
    from . import incident  # 避免循环导入

    project = change.project
    why = f"{role} 已被退回返工 {limit} 次，{WHAT[kind]}"
    found = change.status.get("incident")
    if found:
        cause = "not_reproducible" if kind in ("reproduce", "evidence") and verifier(change, role) else "fix_failed"
        incident.hand_over(project, found["signal"], cause, f"修复变更 {change.id}：{why}。最后一次的原因：{'；'.join(reasons)[:600]}", change.id)
    return handoff.pause(project, change.id, why, "看 aipm status 里的原因和会话日志", gate=gate or KIND_GATE.get(kind, kind),
                         quote=reasons, commands=[f"aipm status --change {change.id}",
                                                  f"aipm resume --change {change.id} --reason \"<怎么处理的>\"（返工次数从头算）",
                                                  f"aipm regress --change {change.id} --to <plan|design|architect> --reason \"<理由>\"",
                                                  f"aipm cancel --change {change.id} --reason \"<理由>\""])


def send_back(change: Change, role: str, kind: str, reasons: list[str], gate: str | None = None) -> tuple[bool, str]:
    """develop：把一个工作单元（role 是单元的名字，旧写法就是角色）的任务重新打开，原因记在 status.yaml 里，下次启动它时带给它。
    返回（是否退回了，说明）。只重新打开这个单元自己的任务。次数有上限：到了上限不再退回，变更暂停，交给人。"""
    limit = rework_limit(change.project, change, role)
    owned = [t["id"] for t in units.tasks(change.trace, role)]
    with change.locked_status() as status:
        entry = status.setdefault("rework", {}).setdefault(role, {"attempts": 0, "kind": kind, "reasons": []})
        exhausted = entry["attempts"] >= limit
        if not exhausted:
            entry["attempts"] += 1
            entry["kind"], entry["reasons"] = kind, [r.strip()[:3000] for r in reasons]
            for task in owned:
                if status["tasks"].get(task, {}).get("status") == "done":
                    status["tasks"][task]["status"] = "pending"
            attempts = entry["attempts"]
    if exhausted:
        signal = _exhausted(change, role, kind, reasons, limit, gate)
        return False, f"{role} 已被退回返工 {limit} 次，{WHAT[kind]}：变更暂停，交给人处理（信号 {signal}）"
    return True, f"已退回 {role} 返工（第 {attempts} 次，最多 {limit} 次）"


def relaunch(change: Change, role: str, failures: dict[str, list[str]]) -> tuple[bool, str]:
    """plan、design、architect、deploy：调度器带着这个角色该修的闸门失败启动它之前调用。返回（启动不启动，说明）。

    第一次启动是起草，不算返工；之后每次带着它该修的失败再启动它，算一次返工，次数有上限，用完不再启动、交给人（审查报告 C4）。
    审查的来回（A4）由审查轮数限制，不算在这里。人解除暂停时次数清零（aipm resume）。"""
    counted = {g: ms for g, ms in failures.items() if g not in SELF_BOUNDED}
    reasons = [f"{g}：{m}"[:3000] for g, ms in counted.items() for m in ms]
    limit = rework_limit(change.project, change, role)
    with change.locked_status() as status:
        entry = (status.get("rework") or {}).get(role)
        if entry is None:
            status.setdefault("rework", {})[role] = {"attempts": 0, "kind": "gates", "reasons": reasons}
            return True, ""
        if not counted:
            return True, ""
        exhausted = entry["attempts"] >= limit
        if not exhausted:
            entry["attempts"] += 1
            entry["kind"], entry["reasons"] = "gates", reasons
            left = limit - entry["attempts"]
    if exhausted:
        signal = _exhausted(change, role, "gates", reasons, limit, next(iter(counted)))
        return False, f"{role} 已被退回 {limit} 次，它该修的闸门仍然没有通过：变更暂停，交给人处理（信号 {signal}）"
    return True, f"你上一次没有把这些闸门修到通过，这是第 {limit - left} 次退回，还可以再被退回 {left} 次，用完后变更暂停、交给人"


def undo_relaunch(change: Change, role: str, previous: dict | None) -> None:
    """会话没有启动起来（agents.never_ran）：relaunch 记下的这一次不算，返工的记录回到启动之前的样子（previous）。"""
    with change.locked_status() as status:
        table = status.setdefault("rework", {})
        if previous is None:
            table.pop(role, None)
        else:
            table[role] = previous


# ---------- 交给人 ----------

def hand_over(change: Change, what: str, failed: dict[str, list[str]], titles: dict[str, str], note: str = "") -> dict:
    """没有角色能修的失败：暂停变更，暂停原因里写明是哪一项、原话是什么，提醒里写明人能运行的命令。"""
    listed = "；".join(f"{k} {titles.get(k, '')}（{'；'.join(' '.join(m.split()) for m in v)[:300]}）" for k, v in failed.items())
    why = f"{what}：{listed}"[:900]
    kinds = [REVIEW_GATES[g] for g in failed if g in REVIEW_GATES]
    commands = None
    if kinds:  # 独立审查谈不拢、或记录核对不过：人看记录、签名裁决，解除暂停后轮数从头计
        commands = [*(f"aipm review show --kind {k} --change {change.id}" for k in kinds),
                    *(f"aipm review resolve <R-n> --kind {k} --change {change.id} --reason \"<裁决>\"（要签名）" for k in kinds),
                    *(f"aipm review request --kind {k} --change {change.id}，逐条 aipm review verdict <条目> pass|fail "
                      f"--kind {k} --change {change.id} --evidence \"<依据>\"，再 aipm review done --kind {k} --change {change.id}"
                      "（人推翻审查的结论，都要签名）" for k in kinds),
                    *handoff.default_commands(change.id)]
    signal = handoff.pause(change.project, change.id, why, f"看 aipm check --change {change.id} 的完整结果",
                           gate="、".join(failed) or "（未写明）", quote=[m for v in failed.values() for m in v], commands=commands)
    return {"ok": False, "handed_off": True, "paused": True, "note": (f"{note}\n" if note else "") + f"已暂停，交给人处理（信号 {signal}）：{why}"}
