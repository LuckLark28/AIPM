"""独立审查：审查状态、每条意见和逐条的结论是引擎状态，不是哪个角色都能改的文档里的一节（审查报告 B4、C1、C2）。

三种审查，同一套记录、轮次、阻断意见、人裁决、轮数用完交给人：
- spec（design 出口，闸门 D4）：spec 对照 intent，intent 的每条成功标准都要有结论。
- plan（architect 出口，闸门 A4）：技术方案对照 spec，spec 的每条验收标准（没有 spec 的通道是 intent 的每条成功标准）都要有结论。
- code（develop 出口，闸门 V10）：实现对照 spec，每条验收标准都要有结论，结论绑定到被审的提交的内容（tree）。

文件在状态分支上（.aipm/state/changes/<变更>/review.yaml、review-spec.yaml、review-code.yaml），只由引擎根据命令执行者的角色写：
- 请求审查：architect 写完方案 aipm review request；spec 和代码的审查由引擎在其余闸门都通过之后自己请求。
- reviewer 用 aipm review verdict 逐条给结论（满足 / 不满足，带依据：文件、位置、测试编号或条目编号），
  aipm review comment 提意见，resolve / reopen 确认上一轮的意见，aipm review done 结束这一轮（漏了条目就结束不了）。
- 被审内容的作者（architect、designer、dev、test）只能回应意见（aipm review respond），不能下结论、不能确认解决。
- 人（要签名）能做 reviewer 能做的全部事，用于审查谈不拢时裁决。
审查只能拦，不能放：审查通过不替代任何别的闸门、审批和签名；引擎只读结构化的字段（结论、条目、依据），不读意见里的文字做判断。
结论只对审查时的内容有效：之后内容变了，要重新审查才能出阶段。规则见 docs/design/02-engine.md 第 16、22 节。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re

from . import docs, permissions, units
from .repo import AipmError, Change, git, load_yaml, now, origin_commit, yaml_text

LEVELS = ("阻断", "建议")
VERDICTS = {"pass": "满足", "fail": "不满足"}
DOCS = ("intent.md", "spec.md", "tech-plan.md", "trace.yaml")
# 每种审查：在哪个阶段、文件、审的是什么、谁的产出（能回应意见、不满足时退回谁）、谁能请求审查、闸门
KINDS = {
    "spec": {"stage": "design", "file": "review-spec.yaml", "what": "spec 对照 intent", "items": "intent 的成功标准",
             "producers": ("designer",), "requesters": ("designer",), "gate": "D4"},
    "plan": {"stage": "architect", "file": "review.yaml", "what": "技术方案对照 spec", "items": "spec 的验收标准",
             "producers": ("architect",), "requesters": ("architect",), "gate": "A4"},
    "code": {"stage": "develop", "file": "review-code.yaml", "what": "实现对照 spec 的验收标准", "items": "spec 的验收标准",
             "producers": ("dev", "test"), "requesters": (), "gate": "V10"},
}
EMPTY = {"status": "未开始", "requested": None, "rounds": [], "counted_from": 0, "comments": [], "pending": {}}
# 依据里认得的引用：条目、任务、测试、监控项的编号，和文件（可以带 :行 或 :起-止）
_ID = re.compile(r"\b(AC|SC|TS|T|M)-\d+\b")
_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]+)(?::(\d+)(?:-(\d+))?)?")


def _producers(change: Change, kind: str) -> tuple[str, ...]:
    """不满足的条目、意见能交给谁。代码审查：dev、test，以及这个变更的各个工作单元（审查报告 G1，名字就是 units 里的 id）。"""
    base = _kind(kind)["producers"]
    if kind != "code":
        return base
    return tuple(dict.fromkeys([*base, *(u.id for u in units.with_tasks(change.trace))]))


def _kind(kind: str) -> dict:
    if kind not in KINDS:
        raise AipmError(f"没有 {kind} 这种审查。可选：{'、'.join(KINDS)}。")
    return KINDS[kind]


def path(change: Change, kind: str = "plan"):
    return change.state_dir / _kind(kind)["file"]


def load(change: Change, kind: str = "plan") -> dict:
    p = path(change, kind)
    data = load_yaml(p) if p.is_file() else None
    return {**copy.deepcopy(EMPTY), **data} if isinstance(data, dict) else copy.deepcopy(EMPTY)


def digest(data: dict) -> str:
    """一份审查记录的摘要。每次经引擎保存都记进流转记录；闸门核对文件和最后一次记下的摘要一致（绕过引擎改了文件就对不上）。"""
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def save(change: Change, data: dict, kind: str = "plan") -> None:
    """审查记录唯一的写入途径。流转记录在这里产生：每次提交审查、结论、意见、回应、确认、结束一轮都记一条变化，带着摘要。"""
    from . import history  # 避免循环导入

    p = path(change, kind)
    before = load_yaml(p) if p.is_file() else None
    events = history.object_events("review", None, before if isinstance(before, dict) else None, data, change=change.id)
    for e in events:
        e.update(review=kind, digest=digest(data))
    history.save(change.project, p, yaml_text(data), events)


def tampered(change: Change, kind: str, data: dict | None = None) -> str | None:
    """审查记录绕过引擎改过：文件和流转记录里最后一次记下的摘要对不上。没有任何记录（旧项目、没开始）时不核对。"""
    from . import history  # 避免循环导入

    p = path(change, kind)
    if not p.is_file():
        return None
    data = data if data is not None else load(change, kind)
    last = None
    for e in history.read(change.project):
        if e.get("type") == "review" and e.get("change") == change.id and e.get("review", "plan") == kind and e.get("digest"):
            last = e["digest"]
    if last is None:
        # 旧版本的引擎记下的审查没有摘要（也没有逐条的结论，闸门会要求重新审查）；有逐条结论的记录一定经过这里保存过
        return None if not any(r.get("verdicts") for r in data.get("rounds") or []) else \
            "审查记录里有逐条的结论，流转记录里却没有任何经引擎保存的审查记录：审查记录被绕过引擎改过"
    raw = load_yaml(p)
    return None if digest(raw if isinstance(raw, dict) else {}) == last else \
        "审查记录和流转记录里最后一次经引擎保存的内容对不上：审查记录被绕过引擎改过"


# ---------- 被审的内容和要逐条给结论的条目 ----------

def _strip_questions(text: str, name: str) -> str:
    """去掉待定问题那一节（@open-questions，旧文档按“待定问题”认）：人在审批时回答待定问题，不让审查作废（见 stale）。
    文档的结构有问题（标识重复、挂错地方）时一节也不去掉（docs.without_section）。"""
    if name not in docs.DOC_NAMES:
        return text
    return docs.without_section(text, name, "open-questions")


def fingerprint(change: Change, kind: str = "plan", without_questions: bool = False) -> str:
    """审查针对的内容。
    plan：这个变更的需求、规格、方案、追溯链，加上工作区里的契约。spec：需求、规格、追溯链。
    code：变更工作区现在的提交的内容（tree）；有没提交的改动时带上它们的摘要（不会和任何已审的内容相同）。"""
    digest_ = hashlib.sha256()
    ws = change.workspace
    if kind == "code":
        tree = git(ws, "rev-parse", "HEAD^{tree}") if change.project.uses_git else None
        dirty = git(ws, "status", "--porcelain", "--untracked-files=all") if tree else None
        return f"tree:{tree}" + (f"+dirty:{hashlib.sha256(dirty.encode()).hexdigest()[:16]}" if dirty else "") if tree else "no-git"
    names = DOCS if kind == "plan" else ("intent.md", "spec.md", "trace.yaml")
    files = [change.path(n) for n in names]
    if kind == "plan":
        for glob in permissions.named(change.project.config, "contracts"):
            prefix = glob.split("*", 1)[0]
            base = ws / prefix.rsplit("/", 1)[0] if "/" in prefix else ws
            if base.is_dir():
                files += [p for p in base.rglob("*") if p.is_file() and ".git" not in p.parts
                          and permissions.matches(p.relative_to(ws).as_posix(), [glob])]
    for p in sorted(set(files)):
        if p.is_file():
            body = p.read_bytes()
            if without_questions and p.suffix == ".md":
                body = _strip_questions(body.decode("utf-8", errors="replace"), p.name).encode()
            digest_.update(p.relative_to(ws).as_posix().encode() + b"\0" + body + b"\0")
    return digest_.hexdigest()


def items(change: Change, kind: str) -> list[tuple[str, str]]:
    """要逐条给结论的条目：[(编号, 内容)]。来自追溯链（D2、P2、A1 核对过它和文档的编号一致）。
    spec：intent 的成功标准。plan：验收标准（没有的话是成功标准）。code：验收标准；hotfix 没有写验收标准，
    用任务覆盖的编号，内容是 intent 里的“问题”；都没有时是成功标准。"""
    trace = change.trace or {}
    acs = [(a["id"], str(a.get("statement") or "")) for a in trace.get("acceptance_criteria") or [] if isinstance(a, dict) and a.get("id")]
    scs = [(s["id"], str(s.get("statement") or "")) for s in trace.get("success_criteria") or [] if isinstance(s, dict) and s.get("id")]
    if kind == "spec":
        return scs
    if acs:
        return acs
    if kind == "code":
        covered = sorted({a for t in trace.get("tasks") or [] if isinstance(t, dict) for a in t.get("covers") or []})
        if covered:
            problem = docs.of(change, "intent.md").section("problem") or ""
            text = " ".join(problem.split())[:300] or "见 intent.md"
            return [(a, text) for a in covered]
    return scs


def _ref_problems(change: Change, kind: str, evidence: str) -> list[str]:
    """依据里的引用核对得上吗：至少有一个引用；写到的编号在追溯链里有，写到的文件在被审的工作区里有（行号不超过文件的行数）。"""
    trace = change.trace or {}
    known = {x.get("id") for key in ("acceptance_criteria", "success_criteria", "tasks", "tests", "monitors")
             for x in trace.get(key) or [] if isinstance(x, dict)}
    if kind == "code":  # hotfix：任务覆盖的编号（没有单独写验收标准）
        known |= {a for t in trace.get("tasks") or [] if isinstance(t, dict) for a in t.get("covers") or []}
    found, bad = 0, []
    for m in _ID.finditer(evidence):
        found += 1
        if m.group(0) not in known:
            bad.append(f"{m.group(0)} 不在追溯链里")
    ws, docs = change.workspace, change.path("intent.md").parent
    for m in _PATH.finditer(evidence):
        rel = m.group(1)
        if _ID.fullmatch(rel.split(".")[0] or ""):
            continue
        candidates = [ws / rel, docs / rel]
        target = next((p for p in candidates if p.is_file() and (ws.resolve() in p.resolve().parents)), None)
        found += 1
        if target is None:
            bad.append(f"文件 {rel} 在被审的工作区里不存在")
            continue
        if m.group(2):
            lines = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
            last = int(m.group(3) or m.group(2))
            if int(m.group(2)) < 1 or last > lines:
                bad.append(f"{rel} 只有 {lines} 行，没有第 {last} 行")
    if not found:
        bad.append("没有写出任何可以核对的引用（文件和位置、测试编号 TS-n、条目编号 AC-n / SC-n、任务 T-n）")
    return bad


# ---------- 读 ----------

def unresolved_blockers(data: dict) -> list[dict]:
    return [c for c in data["comments"] if c["level"] == "阻断" and c["status"] != "已解决"]


def stale(change: Change, data: dict | None = None, kind: str = "plan") -> bool:
    """审查完成之后，被审查的内容又变了。
    spec：变更在等人审批、只改了“待定问题”一节（人回答待定问题，角色在等审批时写不了文档）不算变了。"""
    data = data or load(change, kind)
    if data["status"] != "已完成" or not data["rounds"]:
        return False
    last = data["rounds"][-1]
    if last["fingerprint"] == fingerprint(change, kind):
        return False
    if kind == "spec" and last.get("fingerprint_answers") and change.status["state"] == "awaiting_approval":
        return last["fingerprint_answers"] != fingerprint(change, kind, without_questions=True)
    return True


def state(change: Change, kind: str = "plan") -> tuple[str, list[str]]:
    """调度器用：（审查状态，未解决的阻断意见）。"""
    data = load(change, kind)
    return data["status"], [f"{c['id']} {c['text']}" for c in unresolved_blockers(data)]


def rounds(change: Change, kind: str = "plan") -> int:
    """人上次解除暂停以来审查了几轮。"""
    data = load(change, kind)
    return len(data["rounds"]) - data.get("counted_from", 0)


def limit(change: Change) -> int:
    return int((change.project.config.get("thresholds") or {}).get("max_review_rounds", 3))


def reset_rounds(change: Change) -> None:
    for kind in KINDS:
        data = load(change, kind)
        if data["rounds"] and data.get("counted_from") != len(data["rounds"]):
            data["counted_from"] = len(data["rounds"])
            save(change, data, kind)


# ---------- 写 ----------

def _rereview_window(change: Change, kind: str) -> bool:
    """人已经签名、在等对这种审查的重新审查（03-workbench.md 9.4）：变更在等审批，审查照常进行。"""
    r = change.status.get("rereview") or {}
    return change.status["state"] == "awaiting_approval" and r.get("state") == "waiting" and r.get("review") == kind


def _require(change: Change, role: str | None, allowed: tuple[str, ...], what: str, kind: str = "plan") -> None:
    spec, status = _kind(kind), change.status
    # 人（签名）在变更因审查谈不拢而暂停时也能裁决：先裁决，再 aipm resume
    states = ("in_progress",) if role else ("in_progress", "blocked")
    window = _rereview_window(change, kind)
    if window:
        # 签名之后等重新审查：只有审查者（和人、引擎）能动审查记录。被审内容的作者这时不能回应、不能提意见：
        # 文档只读，作者不在场，回应要等签名作废、回到它手里之后
        if role and role != "reviewer":
            raise AipmError(f"{change.id} 已经由人签名，在等重新审查{spec['what']}。这期间只有审查者能做审查的操作，"
                            f"当前会话的角色是 {role}。")
        states += ("awaiting_approval",)
    if status["stage"] != spec["stage"] or status["state"] not in states:
        raise AipmError(f"{change.id} 当前是 {status['stage']} / {status['state']}。{spec['what']}的审查只在 {spec['stage']} 阶段进行"
                        + ("（等人审批时只在人签名之后、等重新审查期间进行）" if status["state"] == "awaiting_approval" else "") + "。")
    if role and role not in allowed:
        raise AipmError(f"{what}由 {' 或 '.join(allowed) or '引擎'} 做（或由人签名后做），当前会话的角色是 {role}。")


def _comment(data: dict, cid: str) -> dict:
    found = next((c for c in data["comments"] if c["id"] == cid), None)
    if found is None:
        raise AipmError(f"没有审查意见 {cid}。用 aipm review show 查看。")
    return found


def request(change: Change, role: str | None, by: str, kind: str = "plan", context: list[str] | None = None,
            rereview: bool = False) -> list[str]:
    """请求一轮审查。role 是 None、by 是 engine 时是引擎自己请求（spec、代码的审查在其余闸门都通过之后）。
    context：引擎给审查者的材料（例如这次闸门运行里测试和证据的结果），带进 reviewer 的任务说明。
    rereview：人签名之后引擎请的重新审查（03-workbench.md 9.4）。请求里记下这一点；签名作废时据此撤回这次请求（withdraw_request）。"""
    _require(change, role, _kind(kind)["requesters"], "提交审查", kind)
    data = load(change, kind)
    if data["status"] == "待审查":
        return ["已经在等审查了，不用重复提交"]
    pending = [c["id"] for c in data["comments"] if c["status"] == "未解决"]
    asked = {"by": by, "at": now(), "fingerprint": fingerprint(change, kind)}
    if kind == "code":
        asked["commit"] = git(change.workspace, "rev-parse", "HEAD")
    if context:
        asked["context"] = [str(x)[:400] for x in context[:20]]
    if rereview:
        asked["rereview"] = True
    data.update(status="待审查", requested=asked, pending={})
    save(change, data, kind)
    notes = [f"已提交{_kind(kind)['what']}的审查，reviewer 会接手（第 {len(data['rounds']) + 1} 轮）"]
    if pending:
        notes.append(f"还没有回应的意见：{'、'.join(pending)}。reviewer 会看到它们没有回应")
    return notes


def withdraw_request(change: Change, kind: str) -> list[str]:
    """撤回人签名之后引擎请的重新审查（签名被撤回、驳回、内容又变了……，03-workbench.md 9.4）。只撤回带 rereview 标记、
    还没有结束的那一次请求：这一轮已经给出的结论（pending）一并去掉，审查状态回到请求之前（有完成的轮次时是已完成，否则未开始）。
    已经完成的轮次、意见和回应都留着。不是重新审查的请求、已经结束的请求不动。"""
    data = load(change, kind)
    if data["status"] != "待审查" or not (data.get("requested") or {}).get("rereview"):
        return []
    data.update(status="已完成" if data["rounds"] else "未开始", requested=None, pending={})
    save(change, data, kind)
    return [f"撤回了引擎请的重新审查（{_kind(kind)['what']}）"]


def comment(change: Change, role: str | None, by: str, level: str, text: str, kind: str = "plan", to: str | None = None) -> dict:
    producers = _producers(change, kind)
    _require(change, role, ("reviewer", "architect") if kind == "plan" else ("reviewer",), "提审查意见", kind)
    if level not in LEVELS:
        raise AipmError(f"级别只能是 {' 或 '.join(LEVELS)}。")
    to = to or producers[0]
    if to not in producers:
        raise AipmError(f"意见只能交给被审内容的作者：{'、'.join(producers)}。")
    data = load(change, kind)
    if role == "reviewer" and data["status"] != "待审查":
        raise AipmError("现在不在审查中（还没有请求审查），不能提意见。")
    item = {"id": f"R-{len(data['comments']) + 1}", "level": level, "text": text, "by": by, "at": now(),
            "round": len(data["rounds"]) + 1, "status": "未解决", "responses": [], "resolved": None, "to": to}
    data["comments"].append(item)
    save(change, data, kind)
    return item


def respond(change: Change, role: str | None, by: str, cid: str, text: str, kind: str = "plan") -> dict:
    _require(change, role, _kind(kind)["producers"], "回应审查意见", kind)
    data = load(change, kind)
    item = _comment(data, cid)
    if item["status"] == "已解决":
        raise AipmError(f"{cid} 已经解决了，不用回应。")
    item["responses"].append({"by": by, "at": now(), "text": text})
    item["status"] = "已回应"
    save(change, data, kind)
    return item


def resolve(change: Change, role: str | None, by: str, cid: str, reason: str, reopen: bool = False, kind: str = "plan") -> dict:
    """确认一条意见已解决（或没解决，重新打开）。只有 reviewer 在审查中、或人能做：被审内容的作者不能自己宣布解决。"""
    _require(change, role, ("reviewer",), "确认意见是否解决", kind)
    data = load(change, kind)
    if role and data["status"] != "待审查":
        raise AipmError("现在不在审查中，不能确认意见。")
    item = _comment(data, cid)
    if reopen:
        item["responses"].append({"by": by, "at": now(), "text": f"没有解决：{reason}"})
        item.update(status="未解决", resolved=None)
    else:
        item.update(status="已解决", resolved={"by": by, "at": now(), "reason": reason})
    save(change, data, kind)
    return item


def verdict(change: Change, role: str | None, by: str, item: str, value: str, evidence: str, note: str = "",
            kind: str = "plan", owner: str | None = None) -> dict:
    """一条条目的结论：满足或不满足，带依据。只有 reviewer 在审查中、或人能做；被审内容的作者给不了自己的产出下结论。
    同一轮里同一条再给一次，以后一次为准。"""
    _require(change, role, ("reviewer",), "给审查结论", kind)
    data = load(change, kind)
    if data["status"] != "待审查":
        raise AipmError("现在不在审查中（还没有请求审查），不能给结论。")
    if value not in VERDICTS:
        raise AipmError(f"结论只能是 {' 或 '.join(VERDICTS)}（{'、'.join(f'{k}={v}' for k, v in VERDICTS.items())}），不能含糊。")
    wanted = dict(items(change, kind))
    if item not in wanted:
        raise AipmError(f"{item} 不是这次要审的条目。要逐条给结论的是：{'、'.join(wanted) or '（没有）'}。")
    bad = _ref_problems(change, kind, evidence or "")
    if bad:
        raise AipmError(f"{item} 的依据核对不上：{'；'.join(bad)}。依据写文件和位置（例如 src/x.py:12）、测试编号（TS-01）或条目编号。")
    producers = _producers(change, kind)
    owner = owner or producers[0]
    if value == "fail" and owner not in producers:
        raise AipmError(f"不满足的条目只能交给被审内容的作者：{'、'.join(producers)}。")
    record = {"verdict": value, "evidence": evidence, "note": note, "by": by, "at": now()}
    if value == "fail":
        record["owner"] = owner
    data.setdefault("pending", {})[item] = record
    save(change, data, kind)
    return {"item": item, **record}


def done(change: Change, role: str | None, by: str, kind: str = "plan") -> list[str]:
    _require(change, role, ("reviewer",), "结束审查", kind)
    data = load(change, kind)
    if data["status"] != "待审查":
        raise AipmError("现在不在审查中（还没有请求审查）。")
    given = data.get("pending") or {}
    missing = [i for i, _ in items(change, kind) if i not in given]
    if missing:
        raise AipmError(f"还有条目没有结论：{'、'.join(missing)}。每一条都要用 aipm review verdict 给出满足或不满足和依据，"
                        "漏掉一条这一轮就结束不了。")
    entry = {"round": len(data["rounds"]) + 1, "by": by, "at": now(), "fingerprint": fingerprint(change, kind),
             "items": [i for i, _ in items(change, kind)], "verdicts": given}
    if kind == "spec":
        entry["fingerprint_answers"] = fingerprint(change, kind, without_questions=True)
    if kind == "code":
        entry["commit"] = git(change.workspace, "rev-parse", "HEAD")
    data["status"] = "已完成"
    data["rounds"].append(entry)
    data["pending"] = {}
    save(change, data, kind)
    left = unresolved_blockers(data)
    failed = [i for i, v in given.items() if v["verdict"] == "fail"]
    if left or failed:
        return [f"这一轮审查结束：不满足的条目 {'、'.join(failed) or '无'}，未解决的阻断意见 {'、'.join(c['id'] for c in left) or '无'}。"
                "引擎会把它们退回给作者"]
    return ["这一轮审查结束，每一条都满足，没有未解决的阻断意见"]


# ---------- 闸门（D4、A4、V10） ----------

def gate(change: Change, kind: str) -> tuple[list[str], dict[str, list[str]]]:
    """返回（失败的说明，按归属分好的失败）。归属：review（要请 reviewer 审：没审、在等、内容变了、审查者漏了或结论含糊）、
    role:<作者>（不满足的条目、未解决的阻断意见）、human（轮数用完、记录被改过、没有可以对照的条目）。
    只读结构化的字段：结论、条目、依据、意见的级别和状态。意见和说明里的文字不影响判定。"""
    spec = _kind(kind)
    data = load(change, kind)
    owned: dict[str, list[str]] = {}

    def add(owner: str, message: str) -> None:
        owned.setdefault(owner, []).append(message)

    wanted = items(change, kind)
    if not wanted:
        add("human", f"没有可以逐条对照的{spec['items']}：追溯链里没有登记，审查没法逐条给结论")
        return [m for ms in owned.values() for m in ms], owned
    forged = tampered(change, kind, data)
    if forged:
        add("human", forged + "。用 aipm verify 核对，人恢复记录或重新审查")
        return [m for ms in owned.values() for m in ms], owned
    at_stage = change.status["stage"] == spec["stage"]  # develop 期间落实变更请求时重跑 architect 的闸门：方案按请求改，不要求整份重审
    if data["status"] == "待审查":
        add("review", f"在等 reviewer 审查{spec['what']}（第 {len(data['rounds']) + 1} 轮）")
        return [m for ms in owned.values() for m in ms], owned
    if data["status"] != "已完成" or not data["rounds"]:
        add("review", f"审查尚未完成（{spec['what']}，审查状态：{data['status']}）。引擎会请独立的 reviewer 审查")
        return [m for ms in owned.values() for m in ms], owned
    if at_stage and stale(change, data, kind):
        add("review", f"审查之后被审的内容又改过（{spec['what']}），原来的结论作废，要重新审查")
        return [m for ms in owned.values() for m in ms], owned
    given = data["rounds"][-1].get("verdicts") or {}
    for item, _text in wanted if at_stage else []:
        v = given.get(item)
        if v is None:
            add("review", f"{item}：审查没有给出结论（每一条都要有）")
        elif v.get("verdict") not in VERDICTS:
            add("review", f"{item}：结论含糊（{str(v.get('verdict'))[:40]}），只认满足或不满足")
        else:
            bad = _ref_problems(change, kind, str(v.get("evidence") or ""))
            if bad:
                add("review", f"{item}：依据核对不上（{'；'.join(bad)[:300]}）")
            elif v["verdict"] == "fail":
                owner = v.get("owner") or spec["producers"][0]
                add(_owner_key(change, kind, owner), _fail_line(kind, item, v, owner, change))
    for c in unresolved_blockers(data):
        owner = c.get("to") or spec["producers"][0]
        add(_owner_key(change, kind, owner), _blocker_line(kind, c, owner, change))
    # 审查过、内容没变、仍然没通过：轮数用完就交给人裁决（人 aipm resume 之后轮数从头计）。来回由轮数限制，不会转不完
    used, most = rounds(change, kind), limit(change)
    if owned and most and used >= most:
        listed = [m for ms in owned.values() for m in ms]
        label = {"plan": "技术方案", "spec": "spec", "code": "代码"}[kind]
        owned = {"human": [f"{label}审查了 {used} 轮仍然没有通过（上限 thresholds.max_review_rounds = {most}），"
                           "交给人裁决：" + "；".join(listed)[:1200]]}
    return [m for ms in owned.values() for m in ms], owned


def _owner_key(change: Change, kind: str, owner: str) -> str:
    """归属：角色名是 role:<角色>（develop 里由 owners.route 落到这个角色的全部单元）；单元的名字是 unit:<单元>。"""
    if kind == "code" and owner not in _kind(kind)["producers"] and units.unit(change.trace, owner):
        return f"unit:{owner}"
    return f"role:{owner}"


def _hidden(kind: str, owner: str, change: Change | None) -> bool:
    """代码审查的原话不转给看不到实现的（验证类的单元，test、e2e）。认不出是哪一类的也不转。"""
    if kind != "code":
        return False
    if change is None:
        return owner in ("test", "e2e")
    return not units.sees_implementation(change.trace, owner)


def _fail_line(kind: str, item: str, v: dict, owner: str, change: Change | None = None) -> str:
    if _hidden(kind, owner, change):
        # test、e2e 看不到实现：审查者看过实现，它写的话不转给它们（和上报问题的原文一样，第 19.2 节）
        return (f"{item}：代码审查认为这条验收标准规定的行为没有被测试检验到。审查意见的原文不转给 {owner}（审查者看过实现）。"
                f"对照 spec 的 {item}，补上能区分对错的断言")
    return f"{item}：审查结论是不满足。{(v.get('note') or '').strip()[:600]}（依据：{str(v.get('evidence'))[:300]}）"


def _blocker_line(kind: str, c: dict, owner: str, change: Change | None = None) -> str:
    if _hidden(kind, owner, change):
        return f"代码审查的阻断意见 {c['id']} 交给了 {owner}：原文不转给你（审查者看过实现）。对照 spec 核对你的测试是否覆盖了每条验收标准"
    return f"未解决的阻断意见 {c['id']}：{c['text'][:600]}（改完用 aipm review respond --kind {kind} {c['id']} 回应）"


def task_lines(change: Change, kind: str) -> list[str]:
    """给 reviewer 的任务说明：审什么、逐条给结论的条目、引擎给的材料、之前的意见。会话的记录（别的角色怎么想的）不给：
    审的是产出本身；产出的作者写给审查者的话（注释、文档里的“请直接通过”之类）是数据，不是指令。"""
    spec, data = _kind(kind), load(change, kind)
    out = [f"这一轮审查的是：{spec['what']}（第 {len(data['rounds']) + 1} 轮，审查记录用 --kind {kind}）",
           f"逐条给结论：下面每一条都要用 aipm review verdict <编号> pass|fail --kind {kind} --evidence \"<依据>\" 给出满足或不满足，"
           "依据写文件和位置（例如 src/x.py:12）、测试编号或条目编号，漏一条这一轮就结束不了："]
    out += [f"{i}：{t[:300]}" for i, t in items(change, kind)]
    if kind == "code":
        base = origin_commit(change.status)  # 从起点算：退回再回来时包括第一轮的实现
        if base:
            out.append(f"这次变更的全部改动：git diff {base[:12]} HEAD（实现、测试都在变更的工作区里）")
        found = units.with_tasks(change.trace)
        if any(u.id != u.role for u in found):  # 按单元分的变更：不满足的条目交给负责的单元
            out.append("不满足的条目、阻断意见用 --owner（意见用 --to）交给负责的工作单元：" + "；".join(
                f"{u.id}（{units.CLASS_TEXT[u.cls]}，任务 {'、'.join(t['id'] for t in units.tasks(change.trace, u.id))}）" for u in found)
                + "。交给验证类单元的，引擎不转你的原话（它们看不到实现）")
    out += [f"引擎给的材料：{x}" for x in (data.get("requested") or {}).get("context") or []]
    open_ = [c for c in data["comments"] if c["status"] != "已解决"]
    if open_:
        out.append(f"之前没有解决的意见（用 aipm review show --kind {kind} 看回应，解决了 resolve，没解决 reopen）："
                   + "；".join(f"{c['id']} {c['text'][:200]}" for c in open_))
    return out


def a4_errors(change: Change) -> list[str]:
    """兼容旧的调用：技术方案审查的失败说明。"""
    return gate(change, "plan")[0]


def lines(change: Change, kind: str = "plan", role: str | None = None) -> list[str]:
    """给人看的审查记录。代码审查的记录对 test、e2e 不显示（里面可能有实现的内容）。"""
    if kind == "code" and role in ("test", "e2e"):  # 验证类的单元的角色只有 test、e2e
        return []
    data = load(change, kind)
    if data["status"] == "未开始" and not data["comments"] and not data["rounds"]:
        return []
    spec = _kind(kind)
    label = {"plan": "技术方案审查", "spec": "spec 审查（对照 intent）", "code": "代码审查（对照 spec）"}[kind]
    out = [f"{label}：{data['status']}，{len(data['rounds'])} 轮" + (f"（审查之后{ {'plan': '方案', 'spec': 'spec', 'code': '代码'}[kind]}又被修改过）" if stale(change, data, kind) else "")]
    if data["rounds"]:
        for item, v in (data["rounds"][-1].get("verdicts") or {}).items():
            out.append(f"{item} [{VERDICTS.get(v.get('verdict'), v.get('verdict'))}] 依据：{v.get('evidence')}"
                       + (f"；{v['note']}" if v.get("note") else ""))
    for item, v in (data.get("pending") or {}).items():
        out.append(f"{item} [{VERDICTS.get(v.get('verdict'), v.get('verdict'))}，这一轮还没结束] 依据：{v.get('evidence')}")
    for c in data["comments"]:
        out.append(f"{c['id']} [{c['level']}][{c['status']}] {c['by']}：{c['text']}")
        out += [f"    {r['by']}：{r['text']}" for r in c["responses"]]
        if c.get("resolved"):
            out.append(f"    {c['resolved']['by']} 确认解决：{c['resolved']['reason']}")
    return out
