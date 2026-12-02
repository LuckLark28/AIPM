"""develop 阶段的工作单元（审查报告 G1）：开发的活按方案分成若干个单元，每个单元一个工作区、一个分支、一组任务。

数量、名字、每个单元做哪些任务、范围是什么，都来自追溯链（architect 写、reviewer 审、闸门 A1、A3 核对），引擎不写死。
每个单元有一个角色，角色决定它属于哪一类，没有第三种、也没有“两边都看得到”的单元：

- 实现类（角色 dev）：写实现，看得到测试；同步时合并整个变更分支。
- 验证类（角色 test、e2e）：只照 spec 和契约写测试，看不到实现：工作区从进入 develop 时的提交检出，同步时只拿上游文档和契约，
  git 只能读自己分支的历史，代码审查和别的单元的返工原因不转给它们。

追溯链的两种写法：
- 旧写法（没有 units）：每个有任务的角色就是一个单元，名字就是角色名（dev、test、e2e），任务用 role 指明。
- 新写法：units 列出每个单元的 id 和 role（按列出的顺序合并），任务用 unit 指明属于哪个单元（可以同时写 role，要和单元的一致）。

规则见 docs/design/02-engine.md 第 23 节。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# 角色 → 类。只有这三种角色能做 develop 的任务；类由角色决定，写在引擎里，不由项目配置
CLASS = {"dev": "impl", "test": "verify", "e2e": "verify"}
TASK_ROLES = tuple(CLASS)
UNIT_ID = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
# 变更自己的工作区（<变更>/change）和发布用的临时工作区（<变更>/release）占用的名字
RESERVED = ("change", "release")
CLASS_TEXT = {"impl": "实现类", "verify": "验证类"}


@dataclass(frozen=True)
class Unit:
    id: str
    role: str

    @property
    def cls(self) -> str:
        return CLASS[self.role]

    @property
    def verifies(self) -> bool:
        """验证类：看不到实现。"""
        return self.cls == "verify"

    @property
    def label(self) -> str:
        return self.id if self.id == self.role else f"{self.id}（{self.role}）"


def declared(trace: dict | None) -> bool:
    """追溯链用的是新写法（列出了 units）。"""
    return isinstance((trace or {}).get("units"), list)


def all_units(trace: dict | None) -> list[Unit]:
    """追溯链里的全部单元，按合并的顺序。新写法：units 里列出的顺序（写错的项跳过，由 G0、A1 报告）；
    旧写法：有任务的角色，按 dev、test、e2e。"""
    trace = trace or {}
    if declared(trace):
        out, seen = [], set()
        for u in trace["units"]:
            if not isinstance(u, dict):
                continue
            uid, role = u.get("id"), u.get("role")
            if isinstance(uid, str) and UNIT_ID.match(uid) and uid not in RESERVED and role in CLASS and uid not in seen:
                seen.add(uid)
                out.append(Unit(uid, role))
        return out
    roles = {t.get("role") for t in trace.get("tasks") or [] if isinstance(t, dict)}
    return [Unit(r, r) for r in TASK_ROLES if r in roles]


def task_unit_id(trace: dict | None, task: dict) -> str | None:
    """任务属于哪个单元。新写法看 unit，旧写法看 role（单元的名字就是角色）。"""
    return task.get("unit") if declared(trace) else task.get("role")


def unit(trace: dict | None, uid: str | None) -> Unit | None:
    return next((u for u in all_units(trace) if u.id == uid), None) if uid else None


def of_task(trace: dict | None, task_id: str) -> Unit | None:
    task = next((t for t in (trace or {}).get("tasks") or [] if isinstance(t, dict) and t.get("id") == task_id), None)
    return unit(trace, task_unit_id(trace, task)) if task else None


def tasks(trace: dict | None, uid: str) -> list[dict]:
    """这个单元的任务。任务写了 role 而和单元的不一致时不算它的（A1 报告），宁可没人能做，也不放宽范围。"""
    u = unit(trace, uid)
    if u is None:
        return []
    return [t for t in (trace or {}).get("tasks") or [] if isinstance(t, dict) and task_unit_id(trace, t) == uid
            and t.get("role", u.role) == u.role]


def with_tasks(trace: dict | None) -> list[Unit]:
    """有任务的单元，按合并的顺序。develop 为它们各建一个工作区。"""
    return [u for u in all_units(trace) if tasks(trace, u.id)]


def resolve(trace: dict | None, name: str | None) -> list[Unit]:
    """一个归属的名字落到哪些单元上：单元的名字就是它；角色名（dev、test、e2e，例如审查者写的归属、可配置检查的 role:dev）
    是这个角色的全部单元。都不是时为空（交给人）。"""
    if not name:
        return []
    found = unit(trace, name)
    if found:
        return [found]
    return [u for u in with_tasks(trace) if u.role == name] if name in CLASS else []


def session_unit(trace: dict | None, role: str | None, given: str | None) -> Unit | None:
    """一个会话（AIPM_ROLE、AIPM_UNIT）是哪个单元。没写单元时按旧写法：单元的名字就是角色。角色和单元对不上时是 None（什么都不放行）。"""
    if role not in CLASS:
        return None
    found = unit(trace, given or role)
    return found if found and found.role == role else None


def sees_implementation(trace: dict | None, name: str | None) -> bool:
    """这个名字（单元或角色）能不能看到实现的内容。只有确定是实现类的才能；认不出的按看不到处理。"""
    found = resolve(trace, name)
    return bool(found) and all(u.cls == "impl" for u in found)


def ordered(trace: dict | None, uid: str, open_ids: list[str]) -> list[str]:
    """单元里没做完的任务按依赖排好：同一个单元里依赖的任务没做完的排在后面，其余按编号。跨单元的依赖不影响（单元之间只在合并时相遇）。"""
    mine = {t["id"]: t for t in tasks(trace, uid)}
    pending = [t for t in sorted(open_ids) if t in mine]
    out: list[str] = []
    left = list(pending)
    while left:
        ready = [t for t in left if not any(d in left for d in mine[t].get("depends_on") or [])]
        if not ready:  # 成环（A1 报告）：剩下的按编号
            ready = left
        out.append(ready[0])
        left.remove(ready[0])
    return out


def problems(trace: dict | None) -> list[str]:
    """单元的写法上的问题（A1）。不写 units 的旧写法只核对任务写了角色。"""
    trace = trace or {}
    task_list = [t for t in trace.get("tasks") or [] if isinstance(t, dict)]
    errs: list[str] = []
    if not declared(trace):
        for t in task_list:
            if t.get("unit") is not None:
                errs.append(f"{t.get('id')} 写了 unit: {t['unit']}，但追溯链没有列出 units：要按单元分，先在 units 里列出每个单元的 id 和 role")
            if t.get("role") not in CLASS:
                errs.append(f"{t.get('id')} 没有写执行的角色（role: dev、test 或 e2e），也没有用 unit 指明单元")
        return errs
    ids = [u.get("id") for u in trace["units"] if isinstance(u, dict)]
    for u in trace["units"]:
        if not isinstance(u, dict):
            errs.append("units 里的每一项要写 id 和 role")
            continue
        uid, role = u.get("id"), u.get("role")
        if not isinstance(uid, str) or not UNIT_ID.match(uid):
            errs.append(f"单元的名字 {uid!r} 不合规：小写字母开头，只用小写字母、数字和连字符，最长 40 个字符")
        elif uid in RESERVED:
            errs.append(f"单元的名字不能是 {uid}：{'、'.join(RESERVED)} 是引擎自己的工作区的名字")
        elif uid in CLASS and role != uid:
            errs.append(f"单元 {uid} 的名字是一个角色名，它的 role 就只能是 {uid}（现在是 {role}）：换一个名字，免得把它当成另一类")
        if role not in CLASS:
            errs.append(f"单元 {uid} 的 role 写的是 {role!r}：只能是 dev（实现类）、test 或 e2e（验证类），决定它看不看得到实现")
        if ids.count(uid) > 1:
            errs.append(f"单元 {uid} 列出了不止一次")
    known = {u.id: u for u in all_units(trace)}
    for t in task_list:
        uid = t.get("unit")
        if uid is None:
            errs.append(f"{t.get('id')} 没有写 unit：列出了 units 的追溯链里，每个任务都要指明属于哪个单元")
        elif uid not in known:
            errs.append(f"{t.get('id')} 属于不存在（或写错了）的单元 {uid}")
        elif t.get("role") is not None and t["role"] != known[uid].role:
            errs.append(f"{t.get('id')} 写的 role 是 {t['role']}，它的单元 {uid} 是 {known[uid].role}：两者要一致，或者去掉任务的 role")
    used = {t.get("unit") for t in task_list}
    errs += [f"单元 {u.id} 没有任何任务：去掉它，或给它分任务" for u in known.values() if u.id not in used]
    unit_of = {t.get("id"): t.get("unit") for t in task_list}
    for t in task_list:
        crossing = sorted(d for d in t.get("depends_on") or [] if d in unit_of and unit_of[d] != t.get("unit"))
        if crossing:
            errs.append(f"{t.get('id')}（单元 {t.get('unit')}）依赖了别的单元的任务 {'、'.join(crossing)}：单元之间看不到彼此的产出，"
                        "只在合并时相遇，跨单元的依赖做不到。把要共用的约定写进契约，或把这几个任务放进同一个单元")
    return errs
