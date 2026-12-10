"""变更请求（CR）：develop 阶段向上游文档提出修改的唯一途径。

生命周期：open → under_review → accepted → applied，或 → rejected。
CR 文件在状态分支上（.aipm/state/changes/<变更>/change-requests/），只由引擎写，
agent 通过 aipm cr 命令操作，所以级别、状态这些字段无法被自报。
规则见 docs/design/01-protocol.md 第 8、9 节。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from . import handoff, history, permissions, units
from . import repo
from .repo import AipmError, Change, dump_yaml, git, git_run, git_show, load_yaml, now, schema_errors, sha256, yaml_text

TARGET_LEVEL = {"test": "dispute", "tech-plan": "L1", "contract": "L2", "spec": "L3", "intent": "L4"}
RANK = {"dispute": 0, "L1": 1, "L2": 2, "L3": 3, "L4": 4}
REGRESS_TO = {"L3": "design", "L4": "plan"}
UNRESOLVED = ("open", "under_review", "accepted")
VERDICTS = ("code_wrong", "test_wrong", "spec_ambiguous", "undecided")
STAGE_ORDER = ["plan", "design", "architect", "develop", "deploy", "maintain"]
STAGE_ARTIFACTS = {"plan": ["intent.md"], "design": ["spec.md"], "architect": ["tech-plan.md"], "deploy": ["deploy-plan.yaml"]}


# ---------- 读写 ----------

def cr_dir(change: Change) -> Path:
    return change.state_dir / "change-requests"


def load(change: Change, cr_id: str) -> dict:
    path = cr_dir(change) / f"{cr_id}.yaml"
    if not path.is_file():
        raise AipmError(f"{change.id} 没有变更请求 {cr_id}。")
    return load_yaml(path)


def save(change: Change, cr: dict) -> None:
    """变更请求唯一的写入途径。流转记录在这里产生：提出时记下内容，之后记每次变化（裁决、仲裁、落实）。"""
    from . import history  # 避免循环导入

    errs = schema_errors(cr, "change-request")
    if errs:
        raise AipmError(f"引擎内部错误：将要写入的 {cr['id']} 不合法：\n  " + "\n  ".join(errs))
    path = cr_dir(change) / f"{cr['id']}.yaml"
    before = load_yaml(path) if path.is_file() else None
    history.save(change.project, path, yaml_text(cr),
                 history.object_events("cr", f"{change.id}/{cr['id']}", before, cr, change=change.id))


def all_crs(change: Change) -> list[dict]:
    if not cr_dir(change).is_dir():
        return []
    return [load_yaml(p) for p in sorted(cr_dir(change).glob("CR-*.yaml"))]


def _next_id(change: Change) -> str:
    nums = [int(p.stem.split("-")[1]) for p in cr_dir(change).glob("CR-*.yaml")] if cr_dir(change).is_dir() else []
    return f"CR-{(max(nums) + 1 if nums else 1):03d}"


# ---------- 分类 ----------

def classify(change: Change, rel: str) -> str | None:
    """一个文件属于哪一层。返回 target 名，或 None（不是上游文件也不是测试）。"""
    config = change.project.config
    prefix = f"changes/{change.id}/"
    if rel == prefix + "intent.md":
        return "intent"
    if rel == prefix + "spec.md":
        return "spec"
    if rel in (prefix + "tech-plan.md", prefix + "trace.yaml"):
        return "tech-plan"
    if permissions.matches(rel, permissions.named(config, "contracts")):
        return "contract"
    if permissions.matches(rel, permissions.named(config, "unit_tests") + permissions.named(config, "e2e_tests")):
        return "test"
    return None


def accepted_level(change: Change) -> int:
    """已采纳、尚未落实的 L1/L2 变更请求里最高的级别。没有则为 0。"""
    return max((RANK[c["level"]] for c in all_crs(change)
                if c["status"] == "accepted" and c["level"] in ("L1", "L2")), default=0)


# ---------- 状态辅助 ----------

def _threshold(change: Change, name: str, default: int) -> int:
    return (change.project.config.get("thresholds") or {}).get(name, default)


def _actor_is_agent() -> str | None:
    return os.environ.get("AIPM_ROLE")


def _require_develop(status: dict, change: Change, allow_blocked: bool = False) -> None:
    if handoff.suspended(status):  # 人主动暂缓着：变更请求等恢复之后再处理（恢复后回到原来的状态，原来的事项照旧等人）
        raise AipmError(handoff.suspended_hint(change.id, status) + "。变更请求在恢复之后处理")
    ok_states = ("in_progress", "blocked") if allow_blocked else ("in_progress",)
    if status["stage"] != "develop" or status["state"] not in ok_states:
        raise AipmError(f"{change.id} 当前是 {status['stage']} / {status['state']}。变更请求只在 develop 阶段处理。")


def _block_tasks(status: dict, cr: dict) -> None:
    previous = {}
    for t in cr["blocking_tasks"]:
        entry = status["tasks"].setdefault(t, {"status": "pending", "blocked_by": None})
        if entry["status"] != "blocked":
            previous[t] = entry["status"]
            entry["status"], entry["blocked_by"] = "blocked", cr["id"]
    cr["previous_task_status"] = previous


def _release(status: dict, cr: dict, redo_tasks=(), redo_tests=()) -> None:
    """解除这个 CR 造成的阻塞。需要重做的任务和测试回到 pending，其余恢复原状态。"""
    previous = cr.get("previous_task_status") or {}
    for t in cr["blocking_tasks"]:
        entry = status["tasks"].get(t)
        if entry and entry.get("blocked_by") == cr["id"]:
            entry["status"], entry["blocked_by"] = previous.get(t, "pending"), None
    for t in redo_tasks:
        if t in status["tasks"] and status["tasks"][t]["status"] != "blocked":
            status["tasks"][t]["status"] = "pending"
    for t in redo_tests:
        if t in status["tests"]:
            status["tests"][t].update(status="pending", fix_attempts=0)
    if cr["id"] in status["change_requests"]["open"]:
        status["change_requests"]["open"].remove(cr["id"])
    if handoff.waits_for(status, cr["id"]):
        status["state"], status["blocked_reason"] = "in_progress", None


def _breaker(change: Change, status: dict, cr: dict, limit: int) -> None:
    """L2 及以上的变更请求太多：熔断，交给人（经过 handoff.pause，和别的交给人一样）。调用方拿着状态，由它保存。"""
    handoff.pause(change.project, change.id, "circuit_breaker", status=status, gate=handoff.BREAKER, key="circuit_breaker",
                  quote=f"L2 及以上的变更请求已有 {status['change_requests']['l2_plus_count']} 个，超过上限 {limit}（最新的是 {cr['id']}：{cr['claim']}）",
                  commands=[f"aipm cr list --change {change.id} --all",
                            f"aipm regress --change {change.id} --to architect --reason \"<理由>\"",
                            f"aipm resume --change {change.id} --reason \"<理由>\"（计数清零）",
                            f"aipm cancel --change {change.id} --reason \"<理由>\""])


def _needs_human(change: Change, status: dict, cr: dict) -> None:
    """涉及产品行为的变更请求（L3、L4，或仲裁认定规格有歧义改成的 L3）：暂停，等人裁决。裁决之后自动解除（_release）。"""
    handoff.pause(change.project, change.id, cr["id"], status=status, gate=handoff.CHANGE_REQUEST, key=cr["id"],
                  quote=f"{cr['id']}（{cr['level']}，{cr['raised_by']} 提出）：{cr['claim']}。建议：{cr['proposed_change']}",
                  commands=[f"aipm cr show {cr['id']} --change {change.id}",
                            f"aipm cr resolve {cr['id']} --change {change.id} --accept --reason \"<理由>\"（要签名；采纳后退回上游阶段）",
                            f"aipm cr resolve {cr['id']} --change {change.id} --reject --reason \"<理由>\"（要签名）"])


def _resolution(decision: str, by: str, reason: str, **extra) -> dict:
    return {"decision": decision, "decided_by": by, "decided_at": now(), "reason": reason, **extra}


def supersede_approvals(change: Change, status: dict, from_stage: str, by: str, comment: str) -> None:
    """退回到 from_stage 时，这个阶段及之后的已批准文档不再受“批准后不可改”的约束。"""
    latest = {}
    for a in status["approvals"]:
        latest[a["artifact"]] = a
    for stage in STAGE_ORDER[STAGE_ORDER.index(from_stage):]:
        for artifact in STAGE_ARTIFACTS.get(stage, []):
            path = change.path(artifact)
            if latest.get(artifact, {}).get("decision") == "approved" and path.is_file():
                status["approvals"].append({"stage": stage, "artifact": artifact, "sha256": sha256(path),
                                            "decision": "superseded", "by": by, "at": now(), "comment": comment, "via": "engine"})


def regress(change: Change, status: dict, to_stage: str, by: str, comment: str) -> None:
    """退回更早的阶段（人退回、L3/L4 的变更请求被同意、通道升级）。之后各角色新开会话：
    旧会话里是退回之前的文档和讨论，接着它做会带进过时的内容（03-workbench.md 9.5）。只清会话编号，不动无进展次数和费用。"""
    from . import agents  # 避免循环导入
    supersede_approvals(change, status, to_stage, by, comment)
    status.update(stage=to_stage, state="in_progress", blocked_reason=None, approval_reasons=[])
    agents.forget_sessions(change.project, change.id, "regress")


# ---------- 创建 ----------

def new(change: Change, *, raised_by: str, target: str, tasks: list[str], claim: str, evidence: list[dict],
        proposed: str, touches: list[str], test_id: str | None, compatible: bool) -> tuple[dict, list[str]]:
    trace = change.trace or {}
    task_ids = {t["id"] for t in trace.get("tasks") or []}
    tests = {t["id"]: t for t in trace.get("tests") or []}
    unknown = [t for t in tasks if t not in task_ids]
    if unknown:
        raise AipmError(f"不存在的任务：{', '.join(unknown)}。")
    if not evidence:
        raise AipmError("变更请求必须有证据：用 --evidence '出处::原文' 引用 spec 或契约的具体条款。")
    if target == "test":
        if test_id not in tests:
            raise AipmError("target 为 test 时必须用 --test 指定被争议的测试，且它要在 trace.yaml 里。")
        touches = [tests[test_id]["path"]]
    elif not touches:
        raise AipmError("请用 --touches 列出这个改动需要修改的文件，引擎据此核定级别。")

    notes = []
    declared = target
    for rel in touches:
        kind = classify(change, rel)
        if kind is None:
            raise AipmError(f"{rel} 不是上游文档、契约或测试，不需要变更请求。")
        if RANK[TARGET_LEVEL[kind]] > RANK[TARGET_LEVEL[target]]:
            target = kind
    if target != declared:
        notes.append(f"涉及的文件属于更高的层级，target 已从 {declared} 上调为 {target}")
    level = TARGET_LEVEL[target]

    with change.locked_status() as status:
        _require_develop(status, change)
        breaking = None
        requires_human = level in ("L3", "L4")
        if level == "L2":
            breaking = not compatible
            requires_human = breaking
        if level == "dispute":
            entry = status["tests"].setdefault(test_id, {"status": "pending", "fix_attempts": 0, "disputes": 0})
            if entry["disputes"] >= _threshold(change, "max_disputes_per_test", 1):
                requires_human = True
                notes.append(f"{test_id} 已被争议过 {entry['disputes']} 次，这次直接转人工裁决")
            entry["status"], entry["disputes"] = "disputed", entry["disputes"] + 1

        cr = {
            "id": _next_id(change), "change_id": change.id, "raised_by": raised_by, "raised_at": now(),
            "blocking_tasks": tasks, "target": target, "disputed_test": test_id,
            "claim": claim, "evidence": evidence, "proposed_change": proposed, "touches": touches,
            "level": level, "breaking": breaking, "requires_human": requires_human, "status": "open",
            "arbitration": None, "resolution": None,
        }
        _block_tasks(status, cr)
        status["change_requests"]["open"].append(cr["id"])

        if RANK[level] >= 2:
            status["change_requests"]["l2_plus_count"] += 1
            limit = _threshold(change, "l2_plus_cr_limit", 3)
            if status["change_requests"]["l2_plus_count"] > limit:
                _breaker(change, status, cr, limit)
                notes.append(f"L2 及以上的变更请求已达 {status['change_requests']['l2_plus_count']} 个，超过上限 {limit}，"
                             "触发熔断：变更暂停，等人决定退回 architect（aipm regress）或取消（aipm cancel）")
        if level in ("L3", "L4") and status["state"] != "blocked":
            _needs_human(change, status, cr)
            notes.append(f"{level} 涉及产品行为，变更暂停，等人裁决")
        save(change, cr)
    return cr, notes


# ---------- 仲裁（target: test） ----------

def arbitrate(change: Change, cr_id: str, *, verdict: str, cited: list[str], reasoning: str,
              retarget: str | None, by: str) -> tuple[dict, list[str]]:
    role = _actor_is_agent()
    if role and role != "arbiter":
        raise AipmError(f"仲裁只能由 arbiter 或人执行，当前会话的角色是 {role}。")
    notes = []
    with change.locked_status() as status:
        _require_develop(status, change, allow_blocked=True)
        cr = load(change, cr_id)
        if cr["level"] != "dispute" or cr["status"] not in ("open", "under_review"):
            raise AipmError(f"{cr_id} 不是待仲裁的测试争议（级别 {cr['level']}，状态 {cr['status']}）。")
        if cr["requires_human"] and role:
            raise AipmError(f"{cr_id} 已转人工裁决，arbiter 不能处理。")
        test_id = cr["disputed_test"]
        test = status["tests"].setdefault(test_id, {"status": "disputed", "fix_attempts": 0, "disputes": 1})
        cr["arbitration"] = {"verdict": verdict, "cited_clauses": cited, "reasoning": reasoning}
        # 提出方如果是因为测试不过被引擎退回返工的，结论会影响它的返工
        trace = change.trace or {}
        role_of = {t["id"]: units.task_unit_id(trace, t) for t in trace.get("tasks") or []}  # 任务 → 工作单元（返工按单元记）
        rework = status.get("rework") or {}
        sent_back = {role_of.get(t) for t in cr["blocking_tasks"] if rework.get(role_of.get(t), {}).get("kind") == "tests"}

        if verdict == "code_wrong":
            cr["status"], cr["resolution"] = "rejected", _resolution("rejected", by, "仲裁结论：代码错")
            test["status"] = "failing"
            if not test.get("reset_used"):
                test.update(fix_attempts=0, reset_used=True)
                notes.append(f"测试没有问题。{test_id} 的修复次数已重置一次，退回 dev 修改实现")
            else:
                notes.append(f"测试没有问题。{test_id} 的修复次数不再重置")
            for role in sent_back:  # 返工次数同样只重置一次
                if not rework[role].get("reset_used"):
                    rework[role].update(attempts=0, reset_used=True)
            _release(status, cr)
        elif verdict == "test_wrong":
            owner = next(t["task"] for t in change.trace["tests"] if t["id"] == test_id)
            cr["status"] = "accepted"
            cr["resolution"] = _resolution("accepted", by, "仲裁结论：测试错",
                                           invalidated={"tasks": [owner], "tests": [test_id]})
            test.update(status="pending", fix_attempts=0)
            if status["tasks"].get(owner, {}).get("status") != "blocked":
                status["tasks"].setdefault(owner, {"blocked_by": None})["status"] = "pending"
            # 测试错了：提出方不用再改，它被退回的任务在落实后恢复为完成，返工记录作废
            for t in cr["blocking_tasks"]:
                if role_of.get(t) in sent_back:
                    cr.setdefault("previous_task_status", {})[t] = "done"
            for role in sent_back:
                rework.pop(role)
            if "rework" in status and not rework:
                del status["rework"]
            notes.append(f"测试有问题。{owner} 重新打开，由写这个测试的角色修改；改完后运行 aipm cr apply {cr_id}")
        elif verdict == "spec_ambiguous":
            if retarget not in ("tech-plan", "contract", "spec"):
                raise AipmError("结论为规格有歧义时，必须用 --retarget 指明要改哪一层：tech-plan、contract 或 spec。")
            cr.update(target=retarget, level=TARGET_LEVEL[retarget], status="open")
            cr["breaking"] = True if retarget == "contract" else None
            cr["requires_human"] = retarget in ("contract", "spec")
            test["status"] = "failing"
            notes.append(f"规格有歧义。{cr_id} 改为 {cr['level']}，按上游变更请求处理")
            if RANK[cr["level"]] >= 2:
                status["change_requests"]["l2_plus_count"] += 1
                if status["change_requests"]["l2_plus_count"] > _threshold(change, "l2_plus_cr_limit", 3):
                    _breaker(change, status, cr, _threshold(change, "l2_plus_cr_limit", 3))
                    notes.append("L2 及以上的变更请求超过上限，触发熔断")
            if cr["level"] == "L3" and status["state"] != "blocked":
                _needs_human(change, status, cr)
        else:  # undecided
            cr["status"], cr["requires_human"] = "under_review", True
            notes.append("仲裁给不出结论，已转人工：aipm cr arbitrate 由人执行")
        save(change, cr)
    return cr, notes


def brief(change: Change, cr_id: str) -> Path:
    """为仲裁准备一个只含四样东西的目录：spec、契约、被争议的测试、变更请求。不含实现代码。"""
    cr = load(change, cr_id)
    if cr["level"] != "dispute":
        raise AipmError(f"{cr_id} 不是测试争议。")
    root, ws = change.project.root, change.workspace
    out = root / ".aipm" / "arbitration" / change.id / cr_id
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    shutil.copyfile(change.path("spec.md"), out / "spec.md")
    if (ws / "contracts").is_dir():
        shutil.copytree(ws / "contracts", out / "contracts")
    from . import contracts  # 避免循环导入
    for rel in contracts.files_now(change, permissions.named(change.project.config, "contracts")):
        if not (out / rel).exists():  # 别的种类的契约（审查报告 G2）可能不在 contracts/ 下：按原来的相对路径放进来
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ws / rel, out / rel)
    dump_yaml(cr, out / f"{cr_id}.yaml")

    test = next(t for t in change.trace["tests"] if t["id"] == cr["disputed_test"])
    owner_role = units.task_unit_id(change.trace, next(t for t in change.trace["tasks"] if t["id"] == test["task"]))  # 写它的工作单元
    target = out / "disputed-test" / Path(test["path"]).name
    target.parent.mkdir()
    # 测试还没合并时在该角色的分支上
    found = git_show(root, f"wt/{change.id}/{owner_role}", test["path"])
    if found is not None:
        target.write_bytes(found)
    elif (ws / test["path"]).is_file():
        shutil.copyfile(ws / test["path"], target)
    else:
        raise AipmError(f"找不到被争议的测试文件 {test['path']}（{owner_role} 的分支和变更的工作区里都没有）。")
    (out / "README.md").write_text(
        f"# 仲裁 {change.id} / {cr_id}\n\n"
        f"被争议的测试：{cr['disputed_test']}（disputed-test/{target.name}）\n\n"
        "只依据本目录里的 spec.md、contracts/ 和变更请求判断：这个测试的断言是否符合规格。\n"
        "这里没有实现代码，也不需要。\n\n"
        "给出结论：\n\n"
        f"    aipm cr arbitrate {cr_id} --verdict <code_wrong|test_wrong|spec_ambiguous|undecided> \\\n"
        "        --cite '<引用的条款>' --reasoning '<理由>'\n\n"
        "- code_wrong：测试符合规格，是实现错了\n"
        "- test_wrong：测试不符合规格\n"
        "- spec_ambiguous：规格本身有歧义或矛盾，同时用 --retarget 指明要改 tech-plan、contract 还是 spec\n"
        "- undecided：判断不了，转人工\n", encoding="utf-8")
    return out


# ---------- 裁决（L1–L4） ----------

def resolve(change: Change, cr_id: str, *, accept: bool, reason: str, by: str,
            redo_tasks: list[str], redo_tests: list[str], signed: dict | None = None) -> tuple[dict, list[str]]:
    role = _actor_is_agent()
    notes = []
    with change.locked_status() as status:
        _require_develop(status, change, allow_blocked=True)
        cr = load(change, cr_id)
        if cr["level"] == "dispute":
            raise AipmError(f"{cr_id} 是测试争议，用 aipm cr arbitrate 处理。")
        if cr["status"] not in ("open", "under_review"):
            raise AipmError(f"{cr_id} 的状态是 {cr['status']}，不能再裁决。")
        if cr["requires_human"] and role:
            raise AipmError(f"{cr_id}（{cr['level']}）需要人裁决，当前会话的角色是 {role}。")
        if role and role != "reviewer":
            raise AipmError(f"变更请求由 reviewer 或人裁决，当前会话的角色是 {role}。")
        if role and role == cr["raised_by"]:
            raise AipmError("不能裁决自己提出的变更请求。")

        if not accept:
            cr["status"], cr["resolution"] = "rejected", _resolution("rejected", by, reason)
            _release(status, cr)
            notes.append("已驳回，被阻塞的任务恢复，按原文档继续")
        elif cr["level"] in ("L1", "L2"):
            head = git(change.workspace, "rev-parse", "HEAD")
            if head is None:
                raise AipmError("采纳变更请求需要 git 仓库：引擎要用提交来核对上游文档的改动。")
            tasks = sorted(set(cr["blocking_tasks"]) | set(redo_tasks))
            cr["status"] = "accepted"
            cr["resolution"] = _resolution("accepted", by, reason, accepted_commit=head, human=not role,
                                           invalidated={"tasks": tasks, "tests": sorted(set(redo_tests))})
            allowed = "tech-plan.md、trace.yaml" + ("、contracts/" if cr["level"] == "L2" else "")
            notes.append(f"已采纳。由 architect 修改 {allowed} 并提交，然后运行 aipm cr apply {cr_id}")
        else:  # L3、L4：回到上游阶段。作废的范围按追溯链算（03-workbench.md 9.13，01-protocol.md 8.2）
            to_stage = REGRESS_TO[cr["level"]]
            scope = invalidation_scope(change, cr, status, redo_tasks, redo_tests)
            cr["status"] = "accepted"
            cr["resolution"] = _resolution("accepted", by, reason, human=True,
                                           invalidated={"tasks": scope["tasks"], "tests": scope["tests"]}, scope=scope["record"])
            _release(status, cr, scope["tasks"], scope["tests"])
            status["change_requests"]["open"].append(cr["id"])  # 回到 develop 之前仍算未落实
            regress(change, status, to_stage, by, cr_id)
            notes.append(f"已采纳。变更退回 {to_stage} 阶段，按正常流程修改并重新审批；回到 develop 时 {cr_id} 自动标记为已落实")
            notes += scope_lines(cr["resolution"])
        if signed:  # 人的裁决：签名随裁决保存，闸门 G3 据此认定改动已批准文档的是人
            cr["resolution"]["signed"] = signed
        save(change, cr)
    return cr, notes


# ---------- 落实 ----------

def _git_out(root: Path, *args: str) -> subprocess.CompletedProcess:
    return git_run(root, *args, timeout=max(120.0, repo.GIT_TIMEOUT))


def apply(change: Change, cr_id: str, *, by: str, signed: dict | None = None) -> tuple[dict, list[str]]:
    from . import develop, gates  # 避免循环导入

    role = _actor_is_agent()
    root = change.workspace  # 上游文档在变更的工作区里修改、提交
    notes = []
    with change.locked_status() as status:
        _require_develop(status, change)
        cr = load(change, cr_id)
        if cr["status"] != "accepted":
            raise AipmError(f"{cr_id} 的状态是 {cr['status']}，只有已采纳的变更请求才能落实。")
        res = cr["resolution"]
        redo = res.get("invalidated") or {}

        if cr["level"] == "dispute":
            if role and role not in ("test", "e2e"):
                raise AipmError(f"测试的修改由 test、e2e 或人确认，当前会话的角色是 {role}。")
        else:
            if role and role != "architect":
                raise AipmError(f"上游文档的修改由 architect 或人落实，当前会话的角色是 {role}。")
            upstream_dirty = [f for f in develop.dirty_files(change) or [] if classify(change, f) not in (None, "test")]
            if upstream_dirty:
                raise AipmError("上游文档的修改还没有提交：" + "、".join(upstream_dirty))
            r = _git_out(root, "diff", "--name-only", "-z", res["accepted_commit"], "HEAD")
            changed = [f for f in r.stdout.split("\0") if f and classify(change, f) not in (None, "test")]
            if not changed:
                raise AipmError(f"{cr_id} 被采纳后，上游文档没有任何已提交的改动。")
            too_high = [f for f in changed if RANK[TARGET_LEVEL[classify(change, f)]] > RANK[cr["level"]]]
            if too_high:
                raise AipmError(f"{cr_id} 是 {cr['level']}，不能改动：{'、'.join(too_high)}。这些改动需要更高级别的变更请求。")
            contracts = [f for f in changed if classify(change, f) == "contract"]
            # 没有经过人裁决、又由 agent 落实的契约改动，要核对是否真的只是新增
            if contracts and role and not res.get("human"):
                from . import contracts as contract_checks

                found = contract_checks.breaking_since(change, res["accepted_commit"])
                if found:
                    detail = "；".join(f"{rel}：{items[0]}" for rel, items in found.items())
                    cr.update(breaking=True, requires_human=True)
                    save(change, cr)
                    raise AipmError(f"契约的改动不向后兼容（{detail}）。"
                                    f"已标记为需要人确认：请由人运行 aipm cr apply {cr_id}。")
            with history.gate_purpose("cr_apply"):  # 落实变更请求时的核对记进流转记录
                failures = [r for r in gates.run_stage(change, "architect") if r.status == "fail"]
            if failures:
                raise AipmError("修改后的上游文档没有通过 architect 阶段的闸门：\n  " +
                                "\n  ".join(f"{r.id} {m}" for r in failures for m in r.messages))
            if not role:
                res["human"] = True  # 由人落实，等于人确认了这次改动
            elif cr["requires_human"] and not res.get("human"):
                raise AipmError(f"{cr_id} 已标记为需要人确认，请由人运行 aipm cr apply {cr_id}。")
            res["applied_files"] = {f: sha256(root / f) for f in changed if (root / f).is_file()}
            # 被人批准过的文档改了，把新版本记为经这个变更请求批准
            approved = {a["artifact"] for a in status["approvals"] if a["decision"] == "approved"}
            for f in changed:
                name = Path(f).name
                if f.startswith(f"changes/{change.id}/") and name in approved:
                    stage = next(s for s, arts in STAGE_ARTIFACTS.items() if name in arts)
                    status["approvals"].append({"stage": stage, "artifact": name, "sha256": sha256(root / f),
                                                "decision": "approved", "by": by, "at": now(), "comment": cr_id, "via": "cr"})
            notes.append("已落实：" + "、".join(changed))

        res["applied_at"], res["applied_by"] = now(), by
        if signed:
            res["applied_signed"] = signed
        cr["status"] = "applied"
        _release(status, cr, redo.get("tasks") or [], redo.get("tests") or [])
        if redo.get("tasks"):
            notes.append("需要重做的任务：" + "、".join(redo["tasks"]))
        save(change, cr)
    if cr["level"] != "dispute":
        notes += develop.sync(change)
    return cr, notes


def on_reenter_develop(change: Change, status: dict) -> list[str]:
    """变更因 L3/L4 退回上游后重新进入 develop：这些变更请求视为已落实。
    同意时知道的范围之外，再对比重新批准前后的验收标准（9.13）：新增、删掉、内容变了的验收标准关联的任务和测试也作废。
    调用方（_enter_stage）已经按新的追溯链登记了任务和测试（保留了没有作废的状态），这里只会把更多的退回待办，不会少。"""
    done, notes = [], []
    for cr in all_crs(change):
        if cr["status"] == "accepted" and cr["level"] in ("L3", "L4"):
            cr["status"] = "applied"
            cr["resolution"]["applied_at"] = now()
            notes += _reapproval_invalidation(change, status, cr)
            save(change, cr)
            if cr["id"] in status["change_requests"]["open"]:
                status["change_requests"]["open"].remove(cr["id"])
            done.append(cr["id"])
    return ([f"变更请求 {', '.join(done)} 已随上游文档的重新审批落实"] if done else []) + notes


# ---------- L3、L4 同意时作废的范围（03-workbench.md 9.13，01-protocol.md 8.2） ----------
# 原则：宁可多作废，不能漏。算不清楚的一律作废全部任务和测试。
# - 同意时：修改请求改到的验收标准（它的主张、建议、证据、涉及的文件里写到的 AC 编号，写到的 SC 编号对应的验收标准，
#   被它阻塞的任务覆盖的验收标准，被争议的测试验证的验收标准），和它们关联的任务、测试；作废的任务所属的测试、
#   依赖作废的任务的任务（逐层）也作废。写到了追溯链里没有的编号、什么都没写到、追溯链和登记的任务测试对不上：全部作废。
# - 重新批准之后回到 develop 时（on_reenter_develop）：对比同意时记下的每条验收标准（追溯链的条目 + spec 里那一条的原文）
#   和现在的：新增、删掉、内容变了的验收标准关联的任务、测试（同意时的和现在的追溯链里的都算），以及在追溯链里定义变了的
#   任务、测试也作废。L4 的成功标准变了、同意时没记下对比的基准、读不出追溯链：全部作废。
# - 人用 --redo-task、--redo-test 指定时以人为准（另一项没指定的仍按算出来的）：可以比算出来的多，
#   但不能少于修改请求明确涉及的（被阻塞的任务、被争议的测试、它写到的验收标准关联的任务和测试），少了拒绝。

_AC_ID = re.compile(r"\bAC-\d+\b")
_SC_ID = re.compile(r"\bSC-\d+\b")


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _block_text(change: Change, name: str, block: str) -> str:
    """文档里 `### AC-n`（或 SC-n）那一条的原文（去掉注释，空白合并）。没有时是空字符串。"""
    from . import docs  # 避免循环导入
    doc = docs.of(change, name)
    lines = [line for s in [doc.head, *doc.sections] for line, _, where in s.lines if where == block]
    return " ".join(" ".join(lines).split())


def criteria_baseline(change: Change, trace: dict) -> dict:
    """每条验收标准、成功标准现在的内容摘要（追溯链的条目 + 文档里那一条的原文），和每条验收标准关联的任务、测试。"""
    acs = {a["id"]: a for a in trace.get("acceptance_criteria") or [] if isinstance(a, dict) and a.get("id")}
    scs = {s["id"]: s for s in trace.get("success_criteria") or [] if isinstance(s, dict) and s.get("id")}
    tasks = [t for t in trace.get("tasks") or [] if isinstance(t, dict) and t.get("id")]
    tests = [t for t in trace.get("tests") or [] if isinstance(t, dict) and t.get("id")]
    return {
        "acs": {i: _digest({"trace": a, "doc": _block_text(change, "spec.md", i)}) for i, a in acs.items()},
        "scs": {i: _digest({"trace": s, "doc": _block_text(change, "intent.md", i)}) for i, s in scs.items()},
        "links": {i: {"tasks": sorted(t["id"] for t in tasks if i in (t.get("covers") or [])),
                      "tests": sorted(t["id"] for t in tests if i in (t.get("verifies") or []))} for i in acs},
        "tasks": {t["id"]: _digest(t) for t in tasks},
        "tests": {t["id"]: _digest(t) for t in tests},
    }


def _closure_tasks(trace: dict, tasks: set[str], tests: set[str]) -> set[str]:
    """作废的任务再加上：作废的测试所属的任务，依赖作废的任务的任务（逐层）。"""
    entries = [t for t in trace.get("tasks") or [] if isinstance(t, dict) and t.get("id")]
    out = set(tasks) | {t.get("task") for t in trace.get("tests") or [] if isinstance(t, dict) and t.get("id") in tests and t.get("task")}
    while True:
        more = {t["id"] for t in entries if set(t.get("depends_on") or []) & out} - out
        if not more:
            return out
        out |= more


def _closure_tests(trace: dict, tasks: set[str], tests: set[str]) -> set[str]:
    """作废的测试再加上：由作废的任务写的测试。"""
    return set(tests) | {t["id"] for t in trace.get("tests") or [] if isinstance(t, dict) and t.get("task") in tasks}


def invalidation_scope(change: Change, cr: dict, status: dict, redo_tasks=(), redo_tests=()) -> dict:
    """L3、L4 被同意时作废哪些任务和测试。返回 {"tasks", "tests", "record"}，record 记进裁决（resolution.scope）。"""
    trace = change.trace or {}
    all_tasks, all_tests = sorted(status["tasks"]), sorted(status["tests"])
    acs = {a["id"]: a for a in trace.get("acceptance_criteria") or [] if isinstance(a, dict) and a.get("id")}
    scs = {s["id"] for s in trace.get("success_criteria") or [] if isinstance(s, dict) and s.get("id")}
    task_entries = {t["id"]: t for t in trace.get("tasks") or [] if isinstance(t, dict) and t.get("id")}
    test_entries = {t["id"]: t for t in trace.get("tests") or [] if isinstance(t, dict) and t.get("id")}
    unknown = [x for x in (*(redo_tasks or []), *(redo_tests or [])) if x not in status["tasks"] and x not in status["tests"]]
    if unknown:
        raise AipmError(f"--redo-task、--redo-test 里有这个变更没有的任务或测试：{'、'.join(unknown)}。现有的任务："
                        f"{'、'.join(all_tasks) or '无'}；测试：{'、'.join(all_tests) or '无'}")

    text = " ".join([cr.get("claim") or "", cr.get("proposed_change") or "", *(cr.get("touches") or []),
                     *(f"{e.get('ref')} {e.get('quote')}" for e in cr.get("evidence") or [])])
    why: dict[str, list[str]] = {}

    def because(ac: str, reason: str) -> None:
        why.setdefault(ac, [])
        if reason not in why[ac]:
            why[ac].append(reason)

    named_acs, named_scs = sorted(set(_AC_ID.findall(text))), sorted(set(_SC_ID.findall(text)))
    for a in named_acs:
        because(a, "修改请求里写到了它")
    for sc in named_scs:
        for a, entry in acs.items():
            if sc in (entry.get("satisfies") or []):
                because(a, f"修改请求写到的 {sc} 由它满足")
    explicit = set(why)  # 修改请求明确写到的验收标准
    for t in cr.get("blocking_tasks") or []:
        for a in (task_entries.get(t) or {}).get("covers") or []:
            because(a, f"被阻塞的任务 {t} 覆盖它")
    if cr.get("disputed_test"):
        for a in (test_entries.get(cr["disputed_test"]) or {}).get("verifies") or []:
            because(a, f"被争议的测试 {cr['disputed_test']} 验证它")

    missing = sorted({a for a in why if a not in acs} | {s for s in named_scs if s not in scs})
    linked_unknown = sorted({a for t in task_entries.values() for a in t.get("covers") or [] if a not in acs}
                            | {a for t in test_entries.values() for a in t.get("verifies") or [] if a not in acs})
    mismatch = set(task_entries) != set(status["tasks"]) or set(test_entries) != set(status["tests"])
    fallback = None
    if missing:
        fallback = f"修改请求写到的 {'、'.join(missing)} 不在追溯链里，算不出影响的范围"
    elif not why:
        fallback = "修改请求没有写出改到哪条验收标准（也没有被阻塞的任务、被争议的测试可以对上），算不出影响的范围"
    elif linked_unknown:
        fallback = f"追溯链里的任务、测试关联了不存在的验收标准（{'、'.join(linked_unknown)}），追溯链对不上"
    elif mismatch:
        fallback = "追溯链里的任务、测试和变更登记的对不上"

    by_ac = {}
    for a in sorted(why):
        linked_tasks = sorted(t for t, e in task_entries.items() if a in (e.get("covers") or []))
        linked_tests = sorted(t for t, e in test_entries.items() if a in (e.get("verifies") or []))
        by_ac[a] = {"tasks": linked_tasks, "tests": linked_tests, "why": why[a]}
    if fallback:
        tasks, tests = set(all_tasks), set(all_tests)
    else:
        tasks = {t for v in by_ac.values() for t in v["tasks"]} | set(cr.get("blocking_tasks") or [])
        tests = {t for v in by_ac.values() for t in v["tests"]} | ({cr["disputed_test"]} if cr.get("disputed_test") else set())
        tasks = _closure_tasks(trace, tasks, tests)
        tests = _closure_tests(trace, tasks, tests)
        tasks = {t for t in tasks if t in status["tasks"]}
        tests = {t for t in tests if t in status["tests"]}

    basis = "all" if fallback else "computed"
    if redo_tasks or redo_tests:
        # 人指定的为准，但不能少于修改请求明确涉及的：被阻塞的任务、被争议的测试、它写到的验收标准关联的任务和测试
        must_tasks = set(cr.get("blocking_tasks") or []) | {t for a in explicit if a in by_ac for t in by_ac[a]["tasks"]}
        must_tests = ({cr["disputed_test"]} if cr.get("disputed_test") else set()) | {t for a in explicit if a in by_ac for t in by_ac[a]["tests"]}
        short_tasks = sorted(must_tasks - set(redo_tasks)) if redo_tasks else []
        short_tests = sorted(must_tests - set(redo_tests)) if redo_tests else []
        if short_tasks or short_tests:
            raise AipmError("指定的 --redo-task、--redo-test 少于修改请求明确涉及的范围，没有裁决。还要包括："
                            + "；".join(x for x in (f"任务 {'、'.join(short_tasks)}" if short_tasks else "",
                                                    f"测试 {'、'.join(short_tests)}" if short_tests else "") if x)
                            + "（被阻塞的任务、被争议的测试、修改请求写到的验收标准关联的任务和测试）。不指定时由引擎按追溯链算")
        tasks = set(redo_tasks) if redo_tasks else tasks
        tests = set(redo_tests) if redo_tests else tests
        basis = "human"
    record = {
        "basis": basis,
        "why": fallback or ("人用 --redo-task、--redo-test 指定" if basis == "human" else "按追溯链算出修改请求改到的验收标准和它们关联的任务、测试"),
        "acs": sorted(by_ac),
        "by_ac": by_ac,
        "kept": {"tasks": sorted(set(all_tasks) - tasks), "tests": sorted(set(all_tests) - tests)},
        "baseline": criteria_baseline(change, trace),
    }
    return {"tasks": sorted(tasks), "tests": sorted(tests), "record": record}


def _reapproval_invalidation(change: Change, status: dict, cr: dict) -> list[str]:
    """重新批准之后回到 develop：对比同意时和现在的验收标准，多作废的任务和测试退回待办，记进裁决（resolution.scope.reapproval）。"""
    res = cr.get("resolution") or {}
    scope = res.get("scope") or {}
    base = scope.get("baseline")
    trace = change.trace
    all_tasks, all_tests = sorted(status["tasks"]), sorted(status["tests"])
    fallback, changed = None, {"added": [], "removed": [], "changed": []}
    now_base = criteria_baseline(change, trace) if isinstance(trace, dict) else None
    if not base:
        fallback = "同意时没有记下对比的基准（旧版本的引擎裁决的），算不出变了什么"
    elif now_base is None:
        fallback = "读不出现在的追溯链，算不出变了什么"
    elif cr["level"] == "L4" and base.get("scs") != now_base["scs"]:
        fallback = "L4：成功标准变了，影响不能从验收标准算出来"
    tasks, tests = set(), set()
    if fallback:
        tasks, tests = set(all_tasks), set(all_tests)
    else:
        old, new = base.get("acs") or {}, now_base["acs"]
        changed = {"added": sorted(set(new) - set(old)), "removed": sorted(set(old) - set(new)),
                   "changed": sorted(a for a in set(old) & set(new) if old[a] != new[a])}
        for a in changed["added"] + changed["removed"] + changed["changed"]:
            for links in ((base.get("links") or {}).get(a) or {}, now_base["links"].get(a) or {}):
                tasks |= set(links.get("tasks") or [])
                tests |= set(links.get("tests") or [])
        # 追溯链里定义变了的任务、测试（覆盖、范围、依赖、验证的条目、路径……）：方案按新的需求改了它们
        tasks |= {t for t, d in now_base["tasks"].items() if (base.get("tasks") or {}).get(t) not in (None, d)}
        tests |= {t for t, d in now_base["tests"].items() if (base.get("tests") or {}).get(t) not in (None, d)}
        tasks = _closure_tasks(trace, tasks, tests)
        tests = _closure_tests(trace, tasks, tests)
    tasks &= set(status["tasks"])
    tests &= set(status["tests"])
    already = set((res.get("invalidated") or {}).get("tasks") or []), set((res.get("invalidated") or {}).get("tests") or [])
    for t in tasks:
        status["tasks"][t].update(status="pending", blocked_by=None)
    for t in tests:
        status["tests"][t].update(status="pending", fix_attempts=0)
    fresh_tasks = sorted(t for t in all_tasks if t not in (base or {}).get("tasks", {}))
    fresh_tests = sorted(t for t in all_tests if t not in (base or {}).get("tests", {}))
    record = {"basis": "all" if fallback else "computed", "why": fallback or "对比重新批准前后的验收标准",
              "acs": changed, "tasks": sorted(tasks), "tests": sorted(tests),
              "new": {"tasks": fresh_tasks, "tests": fresh_tests},
              "kept": {"tasks": sorted(t for t in all_tasks if t not in tasks and t not in already[0] and t not in fresh_tasks),
                       "tests": sorted(t for t in all_tests if t not in tests and t not in already[1] and t not in fresh_tests)}}
    if scope:
        scope["reapproval"] = record
    else:
        res["scope"] = {"basis": "all", "why": record["why"], "acs": [], "by_ac": {}, "kept": {"tasks": [], "tests": []},
                        "reapproval": record}
    extra_tasks, extra_tests = sorted(tasks - already[0]), sorted(tests - already[1])
    if fallback:
        return [f"{cr['id']}：{fallback}，全部任务和测试回到待办"]
    diff = "；".join(f"{w} {'、'.join(ids)}" for w, ids in (("新增", changed["added"]), ("删掉", changed["removed"]),
                                                          ("内容变了", changed["changed"])) if ids) or "验收标准没有变化"
    more = "、".join(extra_tasks + extra_tests)
    return [f"{cr['id']}：重新批准前后对比，{diff}" + (f"；另外作废 {more}" if more else "；不用另外作废任务和测试")]


def scope_lines(res: dict) -> list[str]:
    """给人看的作废范围：作废了什么、因为哪条验收标准、保留了什么。"""
    scope = res.get("scope") or {}
    inv = res.get("invalidated") or {}
    out = []
    label = {"computed": "按追溯链算出", "all": "全部作废", "human": "按人指定"}.get(scope.get("basis"), scope.get("basis") or "")
    out.append(f"作废的范围（{label}：{scope.get('why') or ''}）：任务 {'、'.join(inv.get('tasks') or []) or '无'}；"
               f"测试 {'、'.join(inv.get('tests') or []) or '无'}")
    for a, v in (scope.get("by_ac") or {}).items():
        out.append(f"  {a}（{'；'.join(v.get('why') or [])}）→ 任务 {'、'.join(v.get('tasks') or []) or '无'}，"
                   f"测试 {'、'.join(v.get('tests') or []) or '无'}")
    kept = scope.get("kept") or {}
    out.append(f"保留：任务 {'、'.join(kept.get('tasks') or []) or '无'}；测试 {'、'.join(kept.get('tests') or []) or '无'}。"
               "重新批准之后回到 develop 时还会对比验收标准的变化，变了的再作废")
    return out


def applied_upstream(change: Change) -> dict[str, str]:
    """经变更请求落实的上游文件及其内容哈希。同一文件以最后落实的为准。"""
    out: dict[str, str] = {}
    for cr in all_crs(change):
        if cr["status"] == "applied" and cr.get("resolution"):
            out.update(cr["resolution"].get("applied_files") or {})
    return out
