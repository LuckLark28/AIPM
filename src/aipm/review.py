"""技术方案的审查：审查状态和每条意见是引擎状态，不是方案里任何角色都能改的一节。

文件在状态分支上（.aipm/state/changes/<变更>/review.yaml），只由引擎根据命令执行者的角色写：
- architect 写完方案后 aipm review request 提交审查；逐条回应意见用 aipm review respond。
- reviewer 用 aipm review comment 提意见，aipm review resolve / reopen 确认上一轮的意见解决了没有，aipm review done 结束这一轮。
- 人（要签名）可以做 reviewer 和 architect 能做的全部事，用于审查谈不拢时裁决。
审查结论只对审查时的方案有效：之后 tech-plan.md、trace.yaml、spec.md、intent.md 或契约变了，要重新审查才能出 architect 阶段（闸门 A4）。
规则见 docs/design/02-engine.md 第 16 节。
"""
from __future__ import annotations

import copy
import hashlib

from . import permissions
from .repo import AipmError, Change, load_yaml, now, yaml_text

LEVELS = ("阻断", "建议")
DOCS = ("intent.md", "spec.md", "tech-plan.md", "trace.yaml")
EMPTY = {"status": "未开始", "requested": None, "rounds": [], "counted_from": 0, "comments": []}


def path(change: Change):
    return change.state_dir / "review.yaml"


def load(change: Change) -> dict:
    p = path(change)
    data = load_yaml(p) if p.is_file() else None
    return {**copy.deepcopy(EMPTY), **data} if isinstance(data, dict) else copy.deepcopy(EMPTY)


def save(change: Change, data: dict) -> None:
    """审查记录唯一的写入途径。流转记录在这里产生：每次提交审查、意见、回应、确认、结束一轮都记一条变化。"""
    from . import history  # 避免循环导入

    p = path(change)
    before = load_yaml(p) if p.is_file() else None
    history.save(change.project, p, yaml_text(data),
                 history.object_events("review", None, before if isinstance(before, dict) else None, data, change=change.id))


def fingerprint(change: Change) -> str:
    """审查针对的内容：这个变更的需求、规格、方案、追溯链，加上工作区里的契约。"""
    digest = hashlib.sha256()
    ws = change.workspace
    files = [change.path(n) for n in DOCS]
    for glob in permissions.named(change.project.config, "contracts"):
        prefix = glob.split("*", 1)[0]
        base = ws / prefix.rsplit("/", 1)[0] if "/" in prefix else ws
        if base.is_dir():
            files += [p for p in base.rglob("*") if p.is_file() and ".git" not in p.parts
                      and permissions.matches(p.relative_to(ws).as_posix(), [glob])]
    for p in sorted(set(files)):
        if p.is_file():
            digest.update(p.relative_to(ws).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
    return digest.hexdigest()


def unresolved_blockers(data: dict) -> list[dict]:
    return [c for c in data["comments"] if c["level"] == "阻断" and c["status"] != "已解决"]


def stale(change: Change, data: dict | None = None) -> bool:
    """审查完成之后，被审查的内容又变了。"""
    data = data or load(change)
    return data["status"] == "已完成" and bool(data["rounds"]) and data["rounds"][-1]["fingerprint"] != fingerprint(change)


def state(change: Change) -> tuple[str, list[str]]:
    """调度器用：（审查状态，未解决的阻断意见）。"""
    data = load(change)
    return data["status"], [f"{c['id']} {c['text']}" for c in unresolved_blockers(data)]


def rounds(change: Change) -> int:
    """人上次解除暂停以来审查了几轮。"""
    data = load(change)
    return len(data["rounds"]) - data.get("counted_from", 0)


def reset_rounds(change: Change) -> None:
    data = load(change)
    if data["rounds"] and data.get("counted_from") != len(data["rounds"]):
        data["counted_from"] = len(data["rounds"])
        save(change, data)


def _require(change: Change, role: str | None, allowed: tuple[str, ...], what: str) -> None:
    status = change.status
    if status["stage"] != "architect" or status["state"] != "in_progress":
        raise AipmError(f"{change.id} 当前是 {status['stage']} / {status['state']}。技术方案的审查只在 architect 阶段进行。")
    if role and role not in allowed:
        raise AipmError(f"{what}由 {' 或 '.join(allowed)} 做（或由人签名后做），当前会话的角色是 {role}。")


def _comment(data: dict, cid: str) -> dict:
    found = next((c for c in data["comments"] if c["id"] == cid), None)
    if found is None:
        raise AipmError(f"没有审查意见 {cid}。用 aipm review show 查看。")
    return found


def request(change: Change, role: str | None, by: str) -> list[str]:
    _require(change, role, ("architect",), "提交审查")
    data = load(change)
    if data["status"] == "待审查":
        return ["已经在等审查了，不用重复提交"]
    pending = [c["id"] for c in data["comments"] if c["status"] == "未解决"]
    data.update(status="待审查", requested={"by": by, "at": now(), "fingerprint": fingerprint(change)})
    save(change, data)
    notes = ["已提交审查，reviewer 会接手"]
    if pending:
        notes.append(f"还没有回应的意见：{'、'.join(pending)}（aipm review respond <编号> \"...\"）。reviewer 会看到它们没有回应")
    return notes


def comment(change: Change, role: str | None, by: str, level: str, text: str) -> dict:
    _require(change, role, ("reviewer", "architect"), "提审查意见")
    if level not in LEVELS:
        raise AipmError(f"级别只能是 {' 或 '.join(LEVELS)}。")
    data = load(change)
    if role == "reviewer" and data["status"] != "待审查":
        raise AipmError("现在不在审查中（architect 还没有提交审查），不能提意见。")
    item = {"id": f"R-{len(data['comments']) + 1}", "level": level, "text": text, "by": by, "at": now(),
            "round": len(data["rounds"]) + 1, "status": "未解决", "responses": [], "resolved": None}
    data["comments"].append(item)
    save(change, data)
    return item


def respond(change: Change, role: str | None, by: str, cid: str, text: str) -> dict:
    _require(change, role, ("architect",), "回应审查意见")
    data = load(change)
    item = _comment(data, cid)
    if item["status"] == "已解决":
        raise AipmError(f"{cid} 已经解决了，不用回应。")
    item["responses"].append({"by": by, "at": now(), "text": text})
    item["status"] = "已回应"
    save(change, data)
    return item


def resolve(change: Change, role: str | None, by: str, cid: str, reason: str, reopen: bool = False) -> dict:
    """确认一条意见已解决（或没解决，重新打开）。只有 reviewer 在审查中、或人能做：architect 不能自己宣布解决。"""
    _require(change, role, ("reviewer",), "确认意见是否解决")
    data = load(change)
    if role and data["status"] != "待审查":
        raise AipmError("现在不在审查中，不能确认意见。")
    item = _comment(data, cid)
    if reopen:
        item["responses"].append({"by": by, "at": now(), "text": f"没有解决：{reason}"})
        item.update(status="未解决", resolved=None)
    else:
        item.update(status="已解决", resolved={"by": by, "at": now(), "reason": reason})
    save(change, data)
    return item


def done(change: Change, role: str | None, by: str) -> list[str]:
    _require(change, role, ("reviewer",), "结束审查")
    data = load(change)
    if data["status"] != "待审查":
        raise AipmError("现在不在审查中（architect 还没有提交审查）。")
    data["status"] = "已完成"
    data["rounds"].append({"round": len(data["rounds"]) + 1, "by": by, "at": now(), "fingerprint": fingerprint(change)})
    save(change, data)
    left = unresolved_blockers(data)
    if left:
        return [f"这一轮审查结束，还有 {len(left)} 条未解决的阻断意见：{'、'.join(c['id'] for c in left)}。architect 会被重新启动"]
    return ["这一轮审查结束，没有未解决的阻断意见。可以运行 aipm submit"]


def a4_errors(change: Change) -> list[str]:
    data = load(change)
    errs = []
    if data["status"] != "已完成":
        errs.append(f"审查尚未完成（审查状态：{data['status']}）。architect 写完后运行 aipm review request，reviewer 审完后运行 aipm review done")
    errs += [f"未解决的阻断意见 {c['id']}：{c['text']}" for c in unresolved_blockers(data)]
    # develop 期间落实变更请求时也会核对 architect 的闸门：那时方案按 reviewer 采纳的请求修改，不再要求整份重审
    if change.status["stage"] == "architect" and stale(change, data):
        errs.append("审查之后方案（tech-plan.md、trace.yaml、spec.md、intent.md 或契约）又被修改过，要重新审查：aipm review request")
    return errs


def lines(change: Change) -> list[str]:
    """给人看的审查记录。"""
    data = load(change)
    if data["status"] == "未开始" and not data["comments"]:
        return []
    out = [f"技术方案审查：{data['status']}，{len(data['rounds'])} 轮" + ("（审查之后方案又被修改过）" if stale(change, data) else "")]
    for c in data["comments"]:
        out.append(f"{c['id']} [{c['level']}][{c['status']}] {c['by']}：{c['text']}")
        out += [f"    {r['by']}：{r['text']}" for r in c["responses"]]
        if c.get("resolved"):
            out.append(f"    {c['resolved']['by']} 确认解决：{c['resolved']['reason']}")
    return out
