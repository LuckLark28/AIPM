"""变更之外的需求文档：人的草稿（03-workbench.md 9.6）和需求候选的需求文档（9.10）。规则见 docs/design/02-engine.md 第 28 节。

两种都是一份 intent.md，加上追溯链里成功标准那一部分（trace.yaml，只有 success_criteria，写法和变更的 trace.yaml 一样）。
交给引擎时（aipm new --draft、aipm candidate approve）一次签名完成建变更、放文档、提交、批准（cli._create_and_approve）。

- 草稿：人和 AI 在本机的 .aipm/drafts/<编号>/ 里写，直接改文件，不经过命令。草稿不是引擎状态：不进状态分支，没有流转记录。
- 候选的需求文档：引擎为候选启动 planner，它在本机的 .aipm/candidates/<候选>/ 里起草，用 aipm candidate draft 交给引擎；
  引擎核对之后存到状态分支上候选的旁边（candidates/<候选>/intent.md、trace.yaml），候选的 doc 记它的起草状态和内容的哈希。
- 核对（check）：在同样的内容上运行变更里的那几个闸门函数（P1–P3），另外核对成功标准的结构、通道的建议成不成立（简版的
  “确认不触及”有没勾上的就会被升级）、还有几个待定问题没回答。只读。
"""
from __future__ import annotations

import fcntl
import hashlib
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import docs, gates, lanes, md, questions
from .repo import AipmError, Project, load_yaml, now, parse_yaml, schema_errors, write_text, yaml_text

DRAFTS = ".aipm/drafts"              # 人的草稿，相对主检出。本机的，不进仓库、不进状态分支
CANDIDATE_WORK = ".aipm/candidates"  # planner 起草候选需求文档的目录，相对主检出。本机的
DRAFT_META = "draft.yaml"
DOC_FILES = ("intent.md", "trace.yaml")
# 候选的需求文档的状态（候选的 doc.state）。没有 doc 的旧候选按 not_started
DOC_STATES = ("not_started",  # 还没有开始起草：调度器下一轮启动 planner
              "drafting",     # planner 在起草（或合并之后在重写）
              "drafted",      # 起草好了：P1–P3 在存下时通过，可以批准（还要答完待定问题）
              "failed",       # planner 连续没有进展，调度器不再自动启动它：aipm dispatch --retry project:planner:<候选>
              "stopped",      # 候选被否决时还没起草好：不再起草
              "discarded")    # 候选被合并进别的候选：它的文档丢掉
PLACEHOLDER = "CHG-0000"     # 还没有变更号时，front matter 和结构核对里用的占位
_DRAFT_ID = re.compile(r"^D-(\d{4,})$")
_CAND_ID = re.compile(r"^CAND-\d{4,}$")
TRACE_HEADER = ("# 成功标准：写法和变更的 trace.yaml 里的 success_criteria 一样（docs/design/01-protocol.md 第 5 节），只写这一部分。\n"
                "# intent.md 里的每条 SC-n 在这里各有一项。交给引擎时连同 intent.md 一起放进新建的变更。\n")


# ---------- 一份变更之外的需求文档 ----------

class DocSet:
    """一份还没有变更的需求文档。按闸门 P1–P3、待定问题、简版确认要用的样子提供内容（和 Change 同名的那几样）。"""

    def __init__(self, project: Project, ident: str, lane: str, intent: str | None, trace):
        self.project, self.id, self.lane_name = project, ident, lane
        self._intent = intent
        self._trace = trace if isinstance(trace, dict) else None

    @property
    def lane(self) -> dict:
        found = self.project.lanes.get(self.lane_name)
        if found is None:
            raise AipmError(f"lanes.yaml 里没有通道 {self.lane_name}。")
        return found

    @property
    def trace(self) -> dict | None:
        return self._trace

    @property
    def status(self) -> dict:
        return {"lane": self.lane_name, "approvals": []}

    def read(self, name: str) -> str | None:
        return self._intent if name == "intent.md" else None


class _Context:
    """闸门函数要的输入（gates.Context 的那几样）。"""

    def __init__(self, d: DocSet):
        self.change, self.trace, self.intent, self.results = d, d.trace or {}, d.read("intent.md"), {}
        self.status = d.status

    def body(self, text: str | None) -> str:
        return md.split_front_matter(text)[1] if text else ""


def lane_problem(project: Project, lane: str | None) -> str | None:
    """这个通道能不能用需求文档创建变更：要从需求阶段开始，需求阶段要人批准（批准就是交给引擎时的那一次签名）。"""
    if not lane:
        return "没有写通道"
    found = project.lanes.get(lane)
    if found is None:
        return f"lanes.yaml 里没有通道 {lane}"
    if (found.get("stages") or [None])[0] != "plan":
        return f"{lane} 通道不从需求阶段开始（例如 hotfix），不能用需求文档创建：用 aipm new 创建"
    if "plan" not in (found.get("human_gates") or []):
        return f"{lane} 通道的需求阶段不要人批准，交给引擎时没有可签的批准：用 aipm new 创建，再按通道的流程走"
    return None


def structure_problems(trace) -> list[str]:
    """成功标准那一部分的结构：只有 success_criteria，每一项符合 trace.yaml 的格式，编号不重复。"""
    if not isinstance(trace, dict):
        return ["trace.yaml 不存在或不是合法的 YAML 映射（只写 success_criteria 一项）"]
    errs = []
    extra = sorted(set(trace) - {"change_id", "success_criteria"})
    if extra:
        errs.append(f"trace.yaml 只写成功标准（success_criteria），不能有 {', '.join(map(str, extra))}：验收标准、任务、测试、监控在之后的阶段写")
    if "success_criteria" not in trace:
        errs.append("trace.yaml 没有 success_criteria")
        return errs
    errs += [f"trace.yaml {e}" for e in schema_errors({"change_id": PLACEHOLDER, "success_criteria": trace.get("success_criteria")}, "trace")]
    ids = gates._ids(trace.get("success_criteria") if isinstance(trace.get("success_criteria"), list) else [])
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        errs.append(f"trace.yaml 的 success_criteria 里有重复的 ID：{', '.join(map(str, dup))}")
    return errs


def lane_advice(d: DocSet) -> dict:
    """通道的建议成不成立。简版（minor）的“确认不触及”有没勾上的项时，升级规则会把它升到更重的通道：照这份文档建了变更，
    一过闸门就要升级、从头重写，所以这时不成立，交给引擎会被拒绝。"""
    problem = lane_problem(d.project, d.lane_name)
    if problem:
        return {"lane": d.lane_name, "holds": False, "would_become": None, "unconfirmed": [], "why": problem}
    hit = lanes.unconfirmed_lite_conditions(d)
    if not hit:
        return {"lane": d.lane_name, "holds": True, "would_become": None, "unconfirmed": [], "why": None}
    target = next((r.get("min_lane") for r in lanes.load_rules(d) if (r.get("when") or {}).get("lite_intent_unconfirmed")), None) or "feature"
    return {"lane": d.lane_name, "holds": False, "would_become": target, "unconfirmed": hit,
            "why": f"建议的通道是 {d.lane_name}，但“确认不触及”里有没勾上的项（{'；'.join(hit)}）：按升级规则会升到 {target}。"
                   f"确认不触及就勾上；触及了就改按 {target} 写（完整的 intent 模板）"}


def check(d: DocSet) -> dict:
    """在这份文档上运行 P1–P3（和变更里同一套函数），加上结构、通道建议和待定问题。只读。

    返回：ready（能不能交给引擎）、gates（P1–P3 的结果，同 aipm check 的每一项）、structure（成功标准的结构问题）、
    lane（通道的建议成不成立）、open_questions（待定问题：没回答的个数和全部问题）、problems（不能交的原因，给人看的话）。"""
    c = _Context(d)
    results = [gates.p1_intent_answers(c), gates.p2_success_criteria(c), gates.p3_assumptions_present(c)] \
        if lane_problem(d.project, d.lane_name) is None else []
    structure = structure_problems(d.trace)
    advice = lane_advice(d)
    items = questions.listing(d) if d.read("intent.md") is not None else []
    left = [q for q in items if not q["answered"]]
    problems = [f"{r.id} {r.title}：{'；'.join(r.messages)}" for r in results if r.status == "fail"]
    problems += structure
    if not advice["holds"]:
        problems.append(advice["why"])
    if left:
        problems.append(f"还有 {len(left)} 个待定问题没有回答：" + "；".join(q["text"] for q in left))
    return {"ready": not problems, "gates": [r.as_dict() for r in results], "structure": structure, "lane": advice,
            "open_questions": {"count": len(left), "items": items}, "problems": problems}


def gates_passed(result: dict) -> bool:
    """P1–P3、结构、通道都没有问题（待定问题可以还有：那是给人回答的）。"""
    return all(g["status"] != "fail" for g in result["gates"]) and not result["structure"] and result["lane"]["holds"]


def template_texts(project: Project, lane: str, title: str) -> tuple[str, str]:
    """这个通道的 intent 模板（minor 是简版）和只有成功标准的 trace.yaml。"""
    name = project.lanes[lane].get("intent_template") or "intent.md"
    text = docs.fill_title(docs.template(project, name), title)
    text = md.set_front_matter(text, "title", title)
    return text, TRACE_HEADER + "success_criteria: []\n"


def parse_trace(text: str | None) -> tuple[dict | None, str | None]:
    if text is None:
        return None, "trace.yaml 不存在"
    try:
        data = parse_yaml(text)
    except Exception as e:  # noqa: BLE001  YAML 写错了：照实说
        return None, f"trace.yaml 不是合法的 YAML：{str(e).splitlines()[0][:200]}"
    if data is None:
        data = {}
    return (data, None) if isinstance(data, dict) else (None, "trace.yaml 不是 YAML 映射")


def success_criteria(trace: dict | None) -> list:
    return list((trace or {}).get("success_criteria") or [])


def change_docs(intent: str, sc: list, change_id: str, title: str, origin: str, refs: list[str]) -> tuple[str, dict]:
    """放进新建的变更的两份文件：intent.md 的 front matter 换成这个变更的，trace.yaml 只有变更号和成功标准。"""
    text = intent
    if not md.split_front_matter(text)[0] and not text.startswith("---"):  # 起草的人删掉了 front matter：补上
        text = f"---\nchange_id: {change_id}\n---\n\n" + text.lstrip("\n")
    for key, value in (("change_id", change_id), ("title", title), ("origin", origin), ("origin_refs", refs)):
        text = md.set_front_matter(text, key, value)
    return text, {"change_id": change_id, "success_criteria": sc}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------- 草稿（9.6） ----------

def drafts_root(project: Project) -> Path:
    return project.root / DRAFTS


def draft_dir(project: Project, did: str) -> Path:
    if not _DRAFT_ID.match(str(did)):
        raise AipmError(f"{did} 不是草稿的编号（D-0001 这样的）。aipm draft list 列出现有的草稿")
    return drafts_root(project) / did


def draft_ids(project: Project) -> list[str]:
    root = drafts_root(project)
    return sorted((p.name for p in root.iterdir() if p.is_dir() and _DRAFT_ID.match(p.name)),
                  key=lambda n: int(_DRAFT_ID.match(n).group(1))) if root.is_dir() else []


def _next_draft_id(project: Project) -> str:
    """本机的流水号：删掉的草稿的编号不再用（同一个编号指的总是同一份草稿）。调用方拿着锁。"""
    root = drafts_root(project)
    last_file = root / ".last"
    try:
        last = int(last_file.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        last = 0
    nums = [int(_DRAFT_ID.match(d).group(1)) for d in draft_ids(project)]
    n = max([last, *nums]) + 1
    last_file.write_text(f"{n}\n", encoding="utf-8")
    return f"D-{n:04d}"


def new_draft(project: Project, title: str, lane: str, reason: str | None, by: str) -> dict:
    """建一份草稿：放这个通道的模板（minor 是简版），之后由 AI 和人直接改文件。"""
    title = (title or "").strip()
    if not title:
        raise AipmError("草稿要有标题（--title）。")
    problem = lane_problem(project, lane)
    if problem:
        raise AipmError(f"不能建这个通道的草稿：{problem}。")
    root = drafts_root(project)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        did = _next_draft_id(project)
        folder = root / did
        folder.mkdir()
    intent, trace = template_texts(project, lane, title)
    (folder / "intent.md").write_text(md.set_front_matter(intent, "origin", "human"), encoding="utf-8")
    (folder / "trace.yaml").write_text(trace, encoding="utf-8")
    meta = {"id": did, "title": title, "source": "human", "lane": lane, "lane_reason": reason or None,
            "created_by": by, "created_at": now(), "handed_in": None}
    (folder / DRAFT_META).write_text(yaml_text(meta), encoding="utf-8")
    return load_draft(project, did)


def load_draft(project: Project, did: str) -> dict:
    """一份草稿现在的样子：元数据（draft.yaml，加上按文件算的 updated_at）、intent 的原文、成功标准、读不了的原因。"""
    folder = draft_dir(project, did)
    if not folder.is_dir():
        raise AipmError(f"没有草稿 {did}（{folder}）。aipm draft list 列出现有的草稿")
    problems = []
    meta_path = folder / DRAFT_META
    meta, why = parse_trace(meta_path.read_text(encoding="utf-8") if meta_path.is_file() else None)  # 同样是一个 YAML 映射
    if why:
        problems.append(why.replace("trace.yaml", DRAFT_META) + "：要有 title、lane")
    meta = meta or {}
    meta = {"id": did, "title": meta.get("title"), "source": meta.get("source") or "human", "lane": meta.get("lane"),
            "lane_reason": meta.get("lane_reason"), "created_by": meta.get("created_by"), "created_at": meta.get("created_at"),
            "handed_in": meta.get("handed_in")}
    if not isinstance(meta["title"], str) or not meta["title"].strip():
        problems.append(f"{DRAFT_META} 里没有标题（title）")
    if not isinstance(meta["lane"], str):
        problems.append(f"{DRAFT_META} 里没有通道（lane）")
    intent_path = folder / "intent.md"
    intent = intent_path.read_text(encoding="utf-8") if intent_path.is_file() else None
    if intent is None:
        problems.append("intent.md 不存在")
    trace_path = folder / "trace.yaml"
    trace, why = parse_trace(trace_path.read_text(encoding="utf-8") if trace_path.is_file() else None)
    if why:
        problems.append(why)
    times = [p.stat().st_mtime for p in (meta_path, intent_path, trace_path) if p.is_file()]
    meta["updated_at"] = _iso(max(times)) if times else None
    return {"meta": meta, "dir": str(folder), "intent": intent, "trace": trace, "problems": problems}


def draft_docset(project: Project, loaded: dict, lane: str | None = None) -> DocSet:
    use = lane or loaded["meta"]["lane"]
    return DocSet(project, loaded["meta"]["id"], use if isinstance(use, str) else "", loaded["intent"], loaded["trace"])


def replace_draft_intent(project: Project, did: str, before: str, after: str) -> None:
    """回答草稿里的待定问题之后换掉 intent.md。写之前再核对一次内容没变（人和 AI 都直接改这个文件）。"""
    path = draft_dir(project, did) / "intent.md"
    if not path.is_file() or path.read_text(encoding="utf-8") != before:
        raise AipmError(f"{did} 的 intent.md 刚刚变了，没有回答。重新运行 aipm open-question list --draft {did} 看看")
    write_text(path, after)


def draft_check(project: Project, loaded: dict, lane: str | None = None) -> dict:
    """草稿的核对：读不了的问题（元数据、文件）也算不能交。lane：按另一个通道核对（aipm new --draft --lane）。"""
    result = check(draft_docset(project, loaded, lane))
    if loaded["meta"].get("handed_in"):
        h = loaded["meta"]["handed_in"]
        result["problems"].insert(0, f"这份草稿已经交给引擎，成了 {h.get('change_id')}（{h.get('at')}）。接着处理那个变更：aipm status --change {h.get('change_id')}")
    result["problems"] = loaded["problems"] + result["problems"]
    result["ready"] = not result["problems"]
    return result


def mark_handed_in(project: Project, did: str, change_id: str, by: str, partial: bool) -> None:
    """交给引擎之后没有全部做完：草稿留着、记下成了哪个变更，不能再交一次（同一份需求不会建出两个变更）。"""
    path = draft_dir(project, did) / DRAFT_META
    meta = (load_yaml(path) if path.is_file() else None) or {}
    meta["handed_in"] = {"change_id": change_id, "at": now(), "by": by, "partial": partial}
    path.write_text(yaml_text(meta), encoding="utf-8")


def discard_draft(project: Project, did: str) -> str:
    folder = draft_dir(project, did)
    if not folder.is_dir():
        raise AipmError(f"没有草稿 {did}。aipm draft list 列出现有的草稿")
    shutil.rmtree(folder)
    return str(folder)


# ---------- 需求候选的需求文档（9.10） ----------

def doc_meta(candidate: dict) -> dict:
    """候选的 doc：起草的状态、通道的建议和理由、谁什么时候存下的、两份文件的哈希、进入这个状态的时间和原因。没有的按 not_started。"""
    base = {"state": "not_started", "lane": None, "lane_reason": None, "by": None, "at": None,
            "intent_sha256": None, "trace_sha256": None, "since": candidate.get("created_at"), "reason": None}
    return {**base, **(candidate.get("doc") or {})}


def stored_dir(project: Project, cid: str) -> Path:
    return project.state_root / "candidates" / cid


def work_dir(project: Project, cid: str) -> Path:
    if not _CAND_ID.match(str(cid)):
        raise AipmError(f"{cid} 不是候选的编号")
    return project.root / CANDIDATE_WORK / cid


def stored_doc(project: Project, candidate: dict) -> tuple[str, dict] | None:
    """存在状态分支上的需求文档（intent 原文，成功标准那一部分）。没有时 None。"""
    folder = stored_dir(project, candidate["id"])
    if not (folder / "intent.md").is_file() or not (folder / "trace.yaml").is_file():
        return None
    trace, _ = parse_trace((folder / "trace.yaml").read_text(encoding="utf-8"))
    return (folder / "intent.md").read_text(encoding="utf-8"), trace or {}


def stored_problem(project: Project, candidate: dict) -> str | None:
    """存下的文件和候选的 doc 里记的哈希对不对得上（状态分支上的文件只由引擎写）。"""
    meta = doc_meta(candidate)
    folder = stored_dir(project, candidate["id"])
    for name, key in (("intent.md", "intent_sha256"), ("trace.yaml", "trace_sha256")):
        path = folder / name
        if not path.is_file():
            return f"{candidate['id']} 的 {name} 不在状态分支上"
        if hashlib.sha256(path.read_bytes()).hexdigest() != meta.get(key):
            return f"{candidate['id']} 的 {name} 和存下时记的哈希对不上：不是经引擎写的"
    return None


def candidate_lane(candidate: dict, override: str | None = None) -> str:
    return override or doc_meta(candidate).get("lane") or candidate.get("suggested_lane") or "feature"


def candidate_docset(project: Project, candidate: dict, lane: str | None = None) -> DocSet | None:
    found = stored_doc(project, candidate)
    if found is None:
        return None
    return DocSet(project, candidate["id"], candidate_lane(candidate, lane), found[0], found[1])


def summary(project: Project, candidate: dict, full: bool = False) -> dict:
    """aipm candidate list / show、aipm inbox 里候选的需求文档：状态、通道、P1–P3、待定问题、能不能批准。只读。

    full：再带上核对的全部结果（check）、intent 的原文和成功标准（aipm candidate show）。"""
    meta = doc_meta(candidate)
    out = {"state": meta["state"], "lane": meta["lane"], "lane_reason": meta["lane_reason"], "by": meta["by"], "at": meta["at"],
           "since": meta["since"], "reason": meta["reason"], "intent_sha256": meta["intent_sha256"], "trace_sha256": meta["trace_sha256"],
           "gates": {}, "open_questions": 0, "ready": False, "why_not": None}
    d = candidate_docset(project, candidate) if meta["state"] in ("drafted", "drafting", "not_started", "failed", "stopped") else None
    result = check(d) if d is not None else None
    if result is not None:
        out["gates"] = {g["id"]: g["status"] for g in result["gates"]}
        out["open_questions"] = result["open_questions"]["count"]
    if candidate.get("status") != "pending":
        out["why_not"] = f"候选已经是 {candidate.get('status')}"
    elif meta["state"] != "drafted":
        out["why_not"] = not_drafted_text(candidate["id"], meta)
    elif stored_problem(project, candidate):
        out["why_not"] = stored_problem(project, candidate)
    elif result is not None and not result["ready"]:
        out["why_not"] = "；".join(result["problems"])
    elif result is None:
        out["why_not"] = f"{candidate['id']} 的需求文档不在状态分支上"
    out["ready"] = out["why_not"] is None
    if full:
        out["check"] = result
        out["intent"] = d.read("intent.md") if d is not None else None
        out["success_criteria"] = success_criteria(d.trace) if d is not None else []
    return out


def not_drafted_text(cid: str, meta: dict) -> str:
    state = meta["state"]
    if state == "failed":
        return (f"{cid} 的需求文档起草失败（{meta.get('reason') or 'planner 连续没有进展'}）。"
                f"看日志后 aipm dispatch --retry project:planner:{cid} 让 AI 重新起草，或者否决这个候选")
    if state in ("stopped", "discarded"):
        return f"{cid} 的需求文档已经不再起草（{state}）"
    return f"AI 正在起草需求文档（{cid} 的需求文档状态是 {state}），起草好了才能批准"


def set_state(project: Project, cid: str, state: str, reason: str | None = None) -> dict:
    """改候选的需求文档的状态（调度器启动 planner、连续没有进展……）。记进流转记录（maintain._save）。"""
    from . import maintain  # 避免循环导入
    if state not in DOC_STATES:
        raise AipmError(f"引擎内部错误：没有需求文档的状态 {state}")
    with maintain.project_lock(project):
        item = maintain.candidate(project, cid)
        meta = doc_meta(item)
        if meta["state"] == state and meta.get("reason") == reason:
            return item
        meta.update(state=state, since=now(), reason=reason)
        item["doc"] = meta
        maintain._save(project, "candidate", item)
    return item


def prepare_work_dir(project: Project, cid: str) -> Path:
    """planner 起草的目录：intent.md、trace.yaml（已经有的不动，是上一次没交完的；没有的放存下的文档，再没有就放模板），
    templates/ 下两种 intent 模板（只读的参考，换通道时照着改）。只写本机文件，不改状态。"""
    from . import maintain  # 避免循环导入
    c = maintain.candidate(project, cid)
    folder = work_dir(project, cid)
    folder.mkdir(parents=True, exist_ok=True)
    found = stored_doc(project, c)
    lane = candidate_lane(c)
    if lane not in project.lanes or lane_problem(project, lane):
        lane = "feature" if "feature" in project.lanes else next(iter(project.lanes))
    intent, trace = template_texts(project, lane, c["title"])
    if found is not None:
        intent, trace = found[0], TRACE_HEADER + yaml_text({"success_criteria": success_criteria(found[1])})
    if not (folder / "intent.md").is_file():
        (folder / "intent.md").write_text(md.set_front_matter(intent, "origin", origin_of(c)), encoding="utf-8")
    if not (folder / "trace.yaml").is_file():
        (folder / "trace.yaml").write_text(trace, encoding="utf-8")
    tmpl = folder / "templates"
    tmpl.mkdir(exist_ok=True)
    for name in ("intent.md", "intent-lite.md"):
        write_text(tmpl / name, docs.fill_title(docs.template(project, name), c["title"]))
    return folder


def sync_work_dir(project: Project, cid: str) -> Path:
    """讨论候选的需求文档之前（02-engine.md 第 30 节）：起草目录里的两份文件换成存下的那一版，原样复制（人在评审页上看到的就是它）。
    上一次讨论里改了却没存下的内容不留：讨论从人看到的那一版开始。"""
    from . import maintain  # 避免循环导入
    folder = prepare_work_dir(project, cid)
    if stored_doc(project, maintain.candidate(project, cid)) is not None:
        for name in DOC_FILES:
            (folder / name).write_bytes((stored_dir(project, cid) / name).read_bytes())
    return folder


def clear_work_dir(project: Project, cid: str) -> None:
    """候选处理完了（批准、否决、被合并）：本机起草的目录不再要。"""
    try:
        shutil.rmtree(work_dir(project, cid), ignore_errors=True)
    except AipmError:
        pass


def origin_of(candidate: dict) -> str:
    """候选批准成变更时的来源：按来源信号的种类（复盘、事故优先），和以前一样。"""
    types = [s["type"] for s in candidate.get("sources") or []]
    return next((t for t in ("postmortem", "incident", "metrics", "ticket", "feedback") if t in types), "feedback")


def store(project: Project, cid: str, lane: str, reason: str, by: str) -> tuple[dict | None, dict]:
    """planner 交来的需求文档：从起草的目录读，核对，通过了就存到状态分支上候选的旁边，doc 改成 drafted。
    返回（存下之后的候选，核对结果）；没通过时候选是 None，什么都没写。待定问题可以还有：那是给人回答的。"""
    from . import maintain  # 避免循环导入
    c = maintain.candidate(project, cid)
    if c["status"] != "pending":
        raise AipmError(f"{cid} 的状态是 {c['status']}，不再起草它的需求文档。")
    folder = work_dir(project, cid)
    intent_path, trace_path = folder / "intent.md", folder / "trace.yaml"
    if not intent_path.is_file():
        raise AipmError(f"起草的目录里没有 intent.md（{intent_path}）：先写好需求文档再交。")
    intent = intent_path.read_text(encoding="utf-8")
    trace, why = parse_trace(trace_path.read_text(encoding="utf-8") if trace_path.is_file() else None)
    d = DocSet(project, cid, lane, intent, trace)
    result = check(d)
    if why:
        result["structure"].insert(0, why)
        result["problems"].insert(0, why)
    if why or not gates_passed(result):
        return None, result
    text = TRACE_HEADER + yaml_text({"success_criteria": success_criteria(trace)})
    with maintain.project_lock(project):
        item = maintain.candidate(project, cid)
        if item["status"] != "pending":
            raise AipmError(f"{cid} 的状态是 {item['status']}，不再起草它的需求文档。")
        target = stored_dir(project, cid)
        target.mkdir(parents=True, exist_ok=True)
        write_text(target / "intent.md", intent)
        write_text(target / "trace.yaml", text)
        meta = doc_meta(item)
        meta.update(state="drafted", lane=lane, lane_reason=reason, by=by, at=now(), intent_sha256=_sha(intent),
                    trace_sha256=_sha(text), since=now(), reason=None)
        item["doc"] = meta
        maintain._save(project, "candidate", item)
    return item, result


def replace_intent(project: Project, cid: str, before: str, after: str) -> dict:
    """回答候选需求文档里的待定问题之后：换掉 intent.md，doc 记新的哈希（状态不变）。调用方核对过内容。"""
    from . import maintain  # 避免循环导入
    with maintain.project_lock(project):
        item = maintain.candidate(project, cid)
        path = stored_dir(project, cid) / "intent.md"
        if item["status"] != "pending" or doc_meta(item)["state"] != "drafted" or path.read_text(encoding="utf-8") != before:
            raise AipmError(f"{cid} 在签名期间变了（状态或需求文档的内容），没有回答。重新运行 aipm open-question list --candidate {cid} 看看")
        write_text(path, after)
        meta = doc_meta(item)
        meta["intent_sha256"] = _sha(after)
        item["doc"] = meta
        maintain._save(project, "candidate", item)
    return item


def discard_stored(project: Project, cid: str) -> None:
    """被合并掉的候选：状态分支上它的需求文档删掉（调用方改 doc 的状态并保存）。"""
    shutil.rmtree(stored_dir(project, cid), ignore_errors=True)


def seed_postmortem(project: Project, cid: str, change_id: str, title: str, problem: str, proposal: str) -> None:
    """hotfix 发布后引擎起草的复盘：按简版 intent 放一份初稿在候选的旁边（问题、依据由引擎写），状态是 not_started，
    planner 在它的基础上补全（成功标准、确认不触及、假设），和别的候选走同一条路。"""
    from . import maintain  # 避免循环导入
    lane = "minor" if "minor" in project.lanes and not lane_problem(project, "minor") else "feature"
    intent, _ = template_texts(project, lane, title)
    intent = md.set_front_matter(intent, "origin", "postmortem")
    if lane == "minor":
        intent = docs.append_to_section(intent, "intent.md", "problem", f"{problem}\n\n建议：{proposal}")
        intent = docs.append_to_section(intent, "intent.md", "basis", f"hotfix {change_id} 的复盘：不改变用户可见的行为，补根因分析和回归防护。")
    text = TRACE_HEADER + "success_criteria: []\n"
    with maintain.project_lock(project):
        item = maintain.candidate(project, cid)
        target = stored_dir(project, cid)
        target.mkdir(parents=True, exist_ok=True)
        write_text(target / "intent.md", intent)
        write_text(target / "trace.yaml", text)
        meta = doc_meta(item)
        meta.update(state="not_started", lane=lane, lane_reason="hotfix 的复盘：引擎起草的初稿，planner 补全", by="engine", at=now(),
                    intent_sha256=_sha(intent), trace_sha256=_sha(text), since=now(), reason="引擎放了复盘的初稿，等 planner 补全")
        item["doc"] = meta
        maintain._save(project, "candidate", item)
