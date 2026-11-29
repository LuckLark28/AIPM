"""按条件触发的人工审批。

通道可以为某个阶段声明一组条件（lanes.yaml 的 conditional_gates）。阶段出口的机器闸门通过后，
引擎逐条判定：命中任何一条就要求人工审批，并记录命中的原因；一条都没命中则自动放行。
判定全部是确定性的。判定不了的情况一律按命中处理。
"""
from __future__ import annotations

from . import md, permissions
from .repo import Change, git

DEPENDENCY_FIELD = "新增外部依赖或服务"
NO_DEPENDENCY = {"无", "没有", "none", "None", "无。"}


def plan_sections(change: Change) -> list[tuple[str, str]]:
    text = change.read("tech-plan.md") or ""
    return md.sections(md.split_front_matter(text)[1])


def declared_breaking(change: Change) -> list[str]:
    """tech-plan“契约改动”表里声明为不向后兼容的文件。"""
    rows = md.table_rows(md.find_section(plan_sections(change), "契约改动") or "")
    return [r[0] for r in rows if len(r) >= 3 and r[2].startswith("否")]


def declared_dependencies(change: Change) -> str | None:
    """tech-plan 里声明的新增外部依赖。没填返回 None，声明没有返回空字符串。"""
    value = md.fields(md.find_section(plan_sections(change), "契约改动") or "").get(DEPENDENCY_FIELD)
    if md.is_blank_value(value):
        return None
    return "" if value.strip() in NO_DEPENDENCY else value.strip()


def changed_since_base(change: Change) -> list[str] | None:
    """相对主干分叉点，本变更改动的全部文件（含未提交和未跟踪的）。判定不了返回 None。"""
    root = change.project.root
    base = change.project.config.get("base_branch", "main")
    fork = git(root, "merge-base", base, "HEAD")
    if fork is None:
        return None
    tracked = git(root, "diff", "--name-only", "-z", fork)
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if tracked is None or untracked is None:
        return None
    return sorted({f for f in (tracked + "\0" + untracked).split("\0") if f})


def _evaluate(change: Change, key: str, value) -> str | None:
    """判定一个条件。命中时返回说明，未命中返回 None。"""
    config = change.project.config
    if key == "paths_changed":
        changed = changed_since_base(change)
        if changed is None:
            return "不在 git 仓库里或找不到主干分支，无法判断改动了哪些文件"
        globs = permissions.expand(value, config.get("paths") or {})
        hit = [f for f in changed if permissions.matches(f, globs)]
        return "改动了 " + "、".join(hit[:5]) + (f" 等 {len(hit)} 个文件" if len(hit) > 5 else "") if hit else None
    if key == "declared_breaking":
        hit = declared_breaking(change)
        return f"tech-plan 声明了不向后兼容的改动：{'、'.join(hit)}" if value and hit else None
    if key == "declared_new_dependency":
        deps = declared_dependencies(change)
        if not value:
            return None
        if deps is None:
            return f"tech-plan 没有填写“{DEPENDENCY_FIELD}”"
        return f"新增外部依赖或服务：{deps}" if deps else None
    if key == "tasks_over":
        count = len((change.trace or {}).get("tasks") or [])
        return f"任务数 {count} 超过 {value}" if isinstance(value, int) and count > value else None
    return f"无法识别的条件 {key}"


def triggered(change: Change, stage: str) -> list[str]:
    """该阶段命中的条件审批原因。空列表表示可以自动放行。"""
    rules = (change.lane.get("conditional_gates") or {}).get(stage) or []
    reasons = []
    for rule in rules:
        when = rule.get("when") or {}
        if not when:
            reasons.append(f"规则 {rule.get('id', '?')} 没有条件")
            continue
        # 一条规则里的多个条件要同时命中
        hits = [_evaluate(change, k, v) for k, v in when.items()]
        if all(hits):
            label = rule.get("reason") or rule.get("id") or "条件审批"
            reasons.append(f"{label}（{'；'.join(hits)}）")
    return reasons
