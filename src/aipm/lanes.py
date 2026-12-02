"""按条件触发的人工审批。

通道可以为某个阶段声明一组条件（lanes.yaml 的 conditional_gates）。阶段出口的机器闸门通过后，
引擎逐条判定：命中任何一条就要求人工审批，并记录命中的原因；一条都没命中则自动放行。
判定全部是确定性的。判定不了的情况一律按命中处理。
"""
from __future__ import annotations

from contextlib import contextmanager

from . import docs, md, permissions
from .repo import Change, git

DEPENDENCY_FIELD = "新增外部依赖或服务"  # 旧的中文字段名（说明里用）；引擎按字段的标识 @new-dependencies 认（docs.py）


def plan_doc(change: Change) -> "docs.Doc":
    return docs.of(change, "tech-plan.md")


def declared_breaking(change: Change) -> list[str]:
    """tech-plan @contract-changes 一节（“契约改动”）表里声明为不向后兼容的文件。“否”这类词从模板的词表里认。"""
    rows = md.table_rows(plan_doc(change).section("contract-changes") or "")
    no = docs.vocabulary(change.project)["no"]
    return [r[0] for r in rows if len(r) >= 3 and docs.says(r[2], no)]


def contract_findings(change: Change) -> list:
    """契约相对主干分叉点的不兼容改动（contracts.Finding），含判定不了的。找不到分叉点时为空（G2 另外按判定不了处理）。"""
    from . import contracts  # 避免循环导入

    fork = fork_point(change)
    return _once(change, "breaking", lambda: contracts.compare(change, fork)) if fork else []


def actual_breaking(change: Change) -> dict[str, list[str]]:
    """契约相对主干分叉点的不兼容改动，按文件（或种类）分组。核对判定不了的也在里面：按不兼容处理（审查报告 G2）。"""
    return {f.label: f.problems for f in contract_findings(change)}


def undetermined_contracts(change: Change) -> list[str]:
    """契约的兼容性核对本身失败了（超时、出错、输出读不懂、配置写错）：除了按不兼容处理，还要交给人看。"""
    return [f"契约 {f.label} 的兼容性判定不了：{p}。修好核对命令或配置之后 aipm resume" for f in contract_findings(change)
            if f.undetermined for p in f.problems]


def breaking_summary(change: Change) -> list[str]:
    """声明的和实际检测到的不兼容改动，合在一起。"""
    out = [f"方案声明 {f} 不向后兼容" for f in declared_breaking(change)]
    for rel, items in actual_breaking(change).items():
        out.append(f"{rel}：{items[0]}" + (f" 等 {len(items)} 处" if len(items) > 1 else ""))
    return out


def declared_dependencies(change: Change) -> str | None:
    """tech-plan 里声明的新增外部依赖（字段 @new-dependencies）。没填（或同一个字段写了两次）返回 None，声明没有返回空字符串。"""
    value = plan_doc(change).fields("contract-changes").get("new-dependencies")
    if md.is_blank_value(value):
        return None
    return "" if docs.is_none(value, change.project) else value.strip()


# 一次校验里会反复问同样的问题（分叉点、改了哪些文件），期间仓库不会变，所以只算一次。
# 按变更分开记：每个变更在自己的工作区里核对，结果不能串到别的变更上
_memo: dict | None = None


def _once(change: Change, key: str, fn):
    if _memo is None:
        return fn()
    key = (change.id, key)
    if key not in _memo:
        _memo[key] = fn()
    return _memo[key]


@contextmanager
def memoized():
    """在这段代码执行期间，对仓库的重复查询只算一次。可以嵌套。只用于期间不会改动仓库的只读检查。"""
    global _memo
    if _memo is not None:
        yield
        return
    _memo = {}
    try:
        yield
    finally:
        _memo = None


def fork_point(change: Change) -> str | None:
    """变更的工作区相对主干的分叉点。

    事故的修复从出问题的提交切出时（回滚把主干退回了发布之前），和主干的分叉点在出问题的发布之前，
    按它算会把被回滚的那个变更的全部改动都算成修复的改动（规模超限、被升级通道）。修复自己的改动从它的起点算起：
    起点比分叉点新时用起点。"""
    base, ws = change.project.base, change.workspace

    def compute() -> str | None:
        mb = git(ws, "merge-base", f"refs/heads/{base}", "HEAD")
        start = (change.status.get("incident") or {}).get("start_commit")
        if start and git(ws, "merge-base", "--is-ancestor", start, "HEAD") is not None:
            if mb is None or git(ws, "merge-base", "--is-ancestor", mb, start) is not None:
                return start
        return mb

    return _once(change, "fork", compute)


def changed_since_base(change: Change) -> list[str] | None:
    """相对主干分叉点，本变更改动的全部文件（含工作区里未提交和未跟踪的）。判定不了返回 None。"""
    return _once(change, "changed", lambda: _changed_since_base(change))


def _changed_since_base(change: Change) -> list[str] | None:
    root = change.workspace
    fork = fork_point(change)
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
        hit = breaking_summary(change)
        return "；".join(hit) if value and hit else None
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


# ====================================================================
# 通道校验：升级规则和硬限制（lanes.yaml 的 escalation_rules 和各通道的 limits）
# ====================================================================

ENGINE_PATHS = ["changes/**"]  # 引擎自己的文件不计入改动规模
LITE_LANES = ("hotfix", "minor")  # 这些通道的文档是简版，升到更重的通道要从 plan 重来


def lane_rank(change: Change, name: str) -> int:
    return change.project.lanes[name]["rank"]


def is_lite_intent(change: Change) -> bool:
    return change.lane.get("intent_template") == "intent-lite.md"


def unconfirmed_lite_conditions(change: Change) -> list[str]:
    """简版 intent 的“确认不触及”一节里没有勾上的项。

    这一节是起草的人对“这个变更够得上走简版通道”的逐条确认。有一项没勾，就是它自己说了不满足：
    不用等到技术方案里真的出现了越界的改动才发现。"""
    if not is_lite_intent(change):
        return []
    doc = docs.of(change, "intent.md")
    if not md.has_content(doc.section("problem")):
        return []  # 还是模板，没人写过：每一项都没勾不代表不满足
    return doc.unchecked("lite-confirm")


def new_acceptance_criteria(change: Change) -> list[str]:
    """既不引用已有验收标准、也不是“行为不变”约束的验收标准，即新增的产品行为。"""
    return [a["id"] for a in (change.trace or {}).get("acceptance_criteria") or []
            if not a.get("ref") and not a.get("invariant")]


def diff_size(change: Change) -> tuple[int, int] | None:
    """相对主干分叉点改动的文件数和行数，不含引擎自己的文件。判定不了返回 None。"""
    return _once(change, "size", lambda: _diff_size(change))


def _diff_size(change: Change) -> tuple[int, int] | None:
    root = change.workspace
    fork = fork_point(change)
    if fork is None:
        return None
    numstat = git(root, "diff", "--numstat", fork)
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if numstat is None or untracked is None:
        return None
    files = lines = 0
    for row in numstat.splitlines():
        added, removed, path = row.split("\t", 2)
        if permissions.matches(path, ENGINE_PATHS):
            continue
        files += 1
        lines += sum(int(n) for n in (added, removed) if n.isdigit())
    for path in (p for p in untracked.split("\0") if p and not permissions.matches(p, ENGINE_PATHS)):
        files += 1
        try:
            lines += len((root / path).read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            pass
    return files, lines


def size_violations(change: Change) -> list[str]:
    limits = change.lane.get("limits") or {}
    if "max_files_changed" not in limits and "max_lines_changed" not in limits:
        return []
    size = diff_size(change)
    if size is None:
        return ["无法统计改动规模（不在 git 仓库里或找不到主干分支）"]
    out = []
    if size[0] > limits.get("max_files_changed", size[0]):
        out.append(f"改动了 {size[0]} 个文件，超过上限 {limits['max_files_changed']}")
    if size[1] > limits.get("max_lines_changed", size[1]):
        out.append(f"改动了 {size[1]} 行，超过上限 {limits['max_lines_changed']}")
    return out


def _evaluate_escalation(change: Change, key: str, value) -> str | None:
    if key == "lane":
        return f"当前通道是 {value}" if change.status["lane"] == value else None
    if key == "limits_exceeded":
        hit = size_violations(change)
        return "；".join(hit) if value and hit else None
    if key == "trace_added":
        hit = new_acceptance_criteria(change) if "acceptance_criteria" in (value or []) else []
        return f"新增了验收标准 {'、'.join(hit)}" if hit else None
    if key == "contract_breaking":
        # 值是契约种类的名字（内置的 api、ui、schema，和 aipm.yaml 的 contracts.kinds 里的），“*” 是任何种类，
        # unchecked 是引擎判定不了的：没有配置兼容性核对的种类、不属于任何种类的契约文件、核对本身失败的（G2：判定不了按不兼容处理）
        from . import contracts  # 避免循环导入
        wanted = [str(v) for v in (value or [])]
        hit = [f for f in declared_breaking(change) if contracts.kind_matches(change.project, f, wanted)
               or ("schema" in wanted and "schema" in f)]  # 旧写法：声明的文件名里有 schema 就算
        for f in contract_findings(change):
            names = [f.kind] if f.kind != contracts.UNCLASSIFIED else []
            if ("*" in wanted or any(n in wanted for n in names) or ("unchecked" in wanted and f.undetermined)
                    or any(contracts.kind_matches(change.project, rel, wanted) for rel in f.files)):
                hit += [f"{f.label}：{x}" for x in f.problems]
        if not hit:
            return None
        return (f"数据模型有不向后兼容的改动：{'、'.join(hit[:3])}" if wanted == ["schema"] else
                f"契约（{'、'.join(wanted)}）有不向后兼容的改动：{'、'.join(hit[:3])}")
    if key == "lite_intent_unconfirmed":
        hit = unconfirmed_lite_conditions(change)
        return f"简版需求的“确认不触及”里有没有确认的项：{'；'.join(hit)}" if value and hit else None
    if key == "spec_security_answers_yes":
        section = docs.of(change, "spec.md").section("security") or ""
        yes = docs.vocabulary(change.project)["yes"]
        hit = [r[0] for r in md.table_rows(section) if len(r) >= 2 and docs.says(r[1], yes)]
        return f"spec 的安全与合规一节回答为“是”：{'、'.join(hit)}" if value and hit else None
    return _evaluate(change, key, value)


def limit_violations(change: Change) -> list[str]:
    """当前通道的硬限制里被违反的项。"""
    config = change.project.config
    limits = change.lane.get("limits") or {}
    out = list(size_violations(change))
    forbidden = permissions.expand(limits.get("forbid_paths"), config.get("paths") or {})
    if forbidden:
        changed = changed_since_base(change) or []
        hit = [f for f in changed if permissions.matches(f, forbidden)]
        if hit:
            out.append(f"{change.status['lane']} 通道不允许改动：{'、'.join(hit[:5])}")
    if "new_acceptance_criteria" in (limits.get("forbid") or []):
        hit = new_acceptance_criteria(change)
        if hit:
            out.append(f"{change.status['lane']} 通道不允许新增验收标准：{'、'.join(hit)}")
    for item in limits.get("require") or []:
        if item == "regression_test":
            paths = [t["path"] for t in (change.trace or {}).get("tests") or []]
            changed = changed_since_base(change) or []
            if change.status["stage"] != "develop" or change.status["state"] != "in_progress":
                continue
            if not any(p in changed for p in paths):
                out.append("还没有回归测试：trace.yaml 里登记的测试文件都不在本次改动中")
        elif item == "rollback_plan":
            if change.read("tech-plan.md") is not None:
                f = plan_doc(change).fields("migration-rollback")
                if md.is_blank_value(f.get("rollback-steps")):
                    out.append("tech-plan 没有填写回滚步骤（@rollback-steps）")
        # staged_rollout 在 deploy 阶段核对
    return out


def verify(change: Change) -> dict:
    """判定这个变更是否还适合留在当前通道。"""
    with memoized():
        return _verify(change)


def _verify(change: Change) -> dict:
    lanes_file = load_rules(change)
    current = change.status["lane"]
    if fork_point(change) is None:
        return {"lane": current, "determinable": False, "required": current, "escalations": [], "violations": []}
    escalations = []
    for rule in lanes_file:
        when = rule.get("when") or {}
        hits = [_evaluate_escalation(change, k, v) for k, v in when.items()]
        if when and all(hits):
            escalations.append({"id": rule.get("id", "?"), "min_lane": rule["min_lane"],
                                "reason": f"{rule.get('reason', rule.get('id', ''))}（{'；'.join(hits)}）"})
    required = current
    for e in escalations:
        if lane_rank(change, e["min_lane"]) > lane_rank(change, required):
            required = e["min_lane"]
    needed = [e for e in escalations if lane_rank(change, e["min_lane"]) > lane_rank(change, current)]
    # 会被升级解决的限制不再重复报告。契约判定不了的（核对命令出错、超时……）升级解决不了，总要报告、归人
    violations = ([] if required != current else limit_violations(change)) + undetermined_contracts(change)
    return {"lane": current, "determinable": True, "required": required, "escalations": needed, "violations": violations}


def load_rules(change: Change) -> list[dict]:
    from .repo import load_yaml

    return (load_yaml(change.project.root / "lanes.yaml") or {}).get("escalation_rules") or []


def stage_after_lane_change(change: Change, status: dict, old: str, new: str) -> str:
    """换通道后变更应该处在哪个阶段：新通道要求的、最早一个还没按新通道的要求完成的阶段。"""
    stages = change.project.lanes[new]["stages"]
    current = status["stage"]
    if old in LITE_LANES and old != new:
        return stages[0]  # 简版文档不满足更重通道的要求，从头来
    if "architect" in change.project.lanes[new].get("human_gates", []):
        order = ["plan", "design", "architect", "develop", "deploy", "maintain"]
        approved = {a["artifact"]: a["decision"] for a in status["approvals"]}
        if order.index(current) > order.index("architect") and approved.get("tech-plan.md") != "approved":
            return "architect"  # 新通道要求人审批技术方案，而它还没被人批准过
    return current if current in stages else stages[0]
