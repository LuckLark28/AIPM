"""可配置的检查（审查报告 C7）：构建、静态检查、类型检查、依赖和安全扫描……每项是一个闸门。

aipm.yaml 的 quality_gates 里每项写明：编号（Q 加数字，和引擎自己的闸门分开）、名字、命令、在哪个阶段的出口运行、
失败归谁（role:<角色> 或 human，没有默认值）、超时。引擎按阶段把它们加进那个阶段的闸门，和别的闸门一样：
出现在 aipm check 的输出、流转记录的 gates、.aipm/timings.jsonl、合并请求的描述里，失败按归属路由（退回角色、交给人）。
命令是检查命令：只经过 checks.run（唯一入口、白名单环境变量、项目指定的执行环境），超时算失败，不算通过。
配置写错了（编号、阶段、归属、命令缺了或不对）的项在每个阶段都是一个失败的闸门，归人：判定不了不能当成通过。
规则见 docs/design/02-engine.md 第 22 节。
"""
from __future__ import annotations

import re

from .repo import Change, Project

ID = re.compile(r"^Q\d+$")
STAGES = ("plan", "design", "architect", "develop", "deploy")
DEFAULT_TIMEOUT = 600
KEY = "quality_gates"


def _owner_problem(owner, stage: str) -> str | None:
    from . import owners  # 避免循环导入

    if owner == "human":
        return None
    if not isinstance(owner, str) or not owner.startswith("role:"):
        return f"owner 只能是 role:<角色> 或 human（写的是 {owner!r}）。没有默认值，必须写"
    role = owner.split(":", 1)[1]
    if role not in owners.STAGE_ROLES.get(stage, ()):
        return f"{stage} 阶段没有角色 {role} 能修（这个阶段的角色：{'、'.join(owners.STAGE_ROLES.get(stage, ())) or '无'}），归它等于没人能修；写 human"
    return None


def items(project: Project) -> list[dict]:
    """配置的每一项，核对过：{id, title, command, stage, owner, timeout, problem}。problem 不是 None 的项配置写错了。"""
    raw = project.config.get(KEY) or []
    out, seen = [], set()
    if not isinstance(raw, list):
        return [{"id": "Q0", "title": "可配置的检查", "command": "", "stage": None, "owner": "human", "timeout": DEFAULT_TIMEOUT,
                 "problem": f"aipm.yaml 的 {KEY} 应当是一个列表"}]
    for n, item in enumerate(raw, 1):
        item = item if isinstance(item, dict) else {}
        gid, stage, owner = str(item.get("id") or ""), item.get("stage"), item.get("owner")
        problem = None
        if not ID.match(gid):
            problem, gid = f"编号要写成 Q 加数字（例如 Q1），写的是 {gid or '（空）'}", f"Q0{n}"
        elif gid in seen:
            problem = f"编号 {gid} 重复了"
        elif not str(item.get("command") or "").strip():
            problem = "没有写命令（command）"
        elif stage not in STAGES:
            problem = f"stage 只能是 {'、'.join(STAGES)} 之一（写的是 {stage!r}）：在这个阶段的出口运行"
        else:
            problem = _owner_problem(owner, stage)
        timeout = item.get("timeout_seconds", DEFAULT_TIMEOUT)
        if problem is None and (not isinstance(timeout, (int, float)) or timeout <= 0):
            problem = f"timeout_seconds 要是正数（写的是 {timeout!r}）"
        seen.add(gid)
        out.append({"id": gid, "title": str(item.get("title") or gid), "command": str(item.get("command") or ""), "stage": stage,
                    "owner": owner if problem is None else "human", "timeout": timeout if problem is None else DEFAULT_TIMEOUT,
                    "problem": None if problem is None else f"aipm.yaml 的 {KEY} 第 {n} 项：{problem}"})
    return out


def checks_for(project: Project, stage: str) -> list:
    """这个阶段的出口要运行的检查（gates.run 用）：配置写对了、stage 是这个阶段的；写错了的项在每个阶段都有。"""
    return [_check(item) for item in items(project) if item["problem"] or item["stage"] == stage]


def _check(item: dict):
    def check(c) -> "object":
        from . import checks, gates  # 避免循环导入

        title = f"{item['title']}（可配置的检查）"
        if item["problem"]:
            return gates.Result(item["id"], title, "fail", [item["problem"]], owned={"human": [item["problem"]]})
        change: Change = c.change
        ran = checks.run(change.project, "quality", item["command"], cwd=change.workspace, change=change, timeout=item["timeout"],
                         where=item["id"])
        if ran.timed_out:
            msg = f"超过 {item['timeout']} 秒没有结束，按失败处理（超时不算通过）：{ran.command}"
        elif ran.ok:
            return gates.Result(item["id"], title, "pass", [f"{ran.command}：通过"])
        else:
            msg = f"{ran.command} 失败（退出码 {ran.returncode}）：{ran.tail(12)}"
        return gates.Result(item["id"], title, "fail", [msg], owned={item["owner"]: [msg]})

    check.gate_id = item["id"]
    check.title = f"{item['title']}（可配置的检查）"
    check.__name__ = item["id"].lower() + "_quality"
    return check
