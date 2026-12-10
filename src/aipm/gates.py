"""机器闸门。每项检查是一个确定性函数，返回失败原因列表（空列表表示通过）。

检查 ID 与 docs/design/02-engine.md 第 3 节一致。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import yaml

from . import develop, docs, lanes, md, permissions, units
from .repo import parse_yaml, AipmError, Change, GitFailure, git, load_yaml, now, origin_commit, schema_errors, sha256

# 各阶段审批时要记录哈希的产物
STAGE_ARTIFACTS = {
    "plan": ["intent.md"],
    "design": ["spec.md"],
    "architect": ["tech-plan.md"],
    "deploy": ["deploy-plan.yaml"],
}

# 必答的小节和字段按标识认（审查报告 G7，docs.py）：显示的名字在模板里，没有标识的旧文档按中文的小节名认
INTENT_REQUIRED = ["who", "value", "scenario"]
INTENT_LITE_REQUIRED = ["problem", "basis"]
AC_FIELDS = ["precondition", "action", "expected"]


@dataclass
class Result:
    id: str
    title: str
    status: str = "pass"  # pass | fail | skip
    messages: list[str] = field(default_factory=list)
    # 检查自己知道某条失败归谁时（例如偶发失败的测试是谁写的）写在这里：{归属: [说明]}，归属的写法同 OWNERS。
    # 没有时按 OWNERS 里这个闸门的声明分（owners.route）
    owned: dict[str, list[str]] | None = None
    # 这次运行观察到的、要记下来的事（测试时过时不过）。只有引擎据以行动的运行（history.gate_purpose）才记进状态
    findings: list[dict] = field(default_factory=list)
    seconds: float | None = None  # 这个闸门用了多久（gates.run 量）
    reused: bool = False          # 它运行的检查命令里有结果是复用的（checks.run，同一个进程、同一个提交、干净的工作区）

    def as_dict(self) -> dict:
        out = {"id": self.id, "title": self.title, "status": self.status, "messages": self.messages}
        if self.owned:
            out["owned"] = self.owned
        if self.reused:
            out["reused"] = True
        return out


def _result(id: str, title: str, errors: list[str]) -> Result:
    return Result(id, title, "fail" if errors else "pass", errors)


def _ids(items) -> list[str]:
    return [i.get("id") for i in (items or []) if isinstance(i, dict)]


def _sync(label: str, in_doc: set[str], in_trace: set[str], doc: str) -> list[str]:
    errs = []
    if in_doc - in_trace:
        errs.append(f"{doc} 里有、trace.yaml 里没有的{label}：{', '.join(sorted(in_doc - in_trace))}")
    if in_trace - in_doc:
        errs.append(f"trace.yaml 里有、{doc} 里没有的{label}：{', '.join(sorted(in_trace - in_doc))}")
    return errs


class Context:
    """一次检查用到的全部输入，读一次、各项检查共用。"""

    def __init__(self, change: Change):
        self.change = change
        self.status = change.status
        self.trace = change.trace or {}
        self.intent = change.read("intent.md")
        self.spec = change.read("spec.md")
        self.plan = change.read("tech-plan.md")
        self.results: dict[str, Result] = {}  # 这次运行里已经得出的结果：V7、V9 要知道 V2 过没过

    def body(self, text: str | None) -> str:
        return md.split_front_matter(text)[1] if text else ""


# ---------- 通用 ----------

def g0_structure(c: Context) -> Result:
    errs = [f"status.yaml {e}" for e in schema_errors(c.status, "status")]
    if not c.change.trace:
        errs.append("trace.yaml 不存在或不是合法的 YAML 映射")
    else:
        errs += [f"trace.yaml {e}" for e in schema_errors(c.trace, "trace")]
        if c.trace.get("change_id") != c.change.id:
            errs.append(f"trace.yaml 的 change_id 应为 {c.change.id}")
        for key in ("success_criteria", "acceptance_criteria", "units", "tasks", "tests", "monitors"):
            ids = _ids(c.trace.get(key))
            dup = sorted({i for i in ids if ids.count(i) > 1})
            if dup:
                errs.append(f"trace.yaml 的 {key} 里有重复的 ID：{', '.join(dup)}")
    return _result("G0", "status.yaml 和 trace.yaml 结构合法", errs)


def approval_problems(change: Change, status: dict | None = None) -> tuple[list[str], set[int]]:
    """审批记录能不能当真（闸门 G3）。返回（问题，不算数的记录的下标）。

    人写的记录（批准、驳回、发布确认）要有审批人的有效签名，签的就是这条记录的变更、阶段和文档版本或提交；
    引擎因变更请求落实而记的批准（via: cr）要和那个变更请求落实时记下的文件版本对得上；
    通道里固定要人批准的、已经走过的阶段，最后一条记录必须是有效的批准。
    有人直接往状态文件里写了一条审批，它不算数，闸门也不通过。"""
    from . import cr as crs, rereview, signing  # 避免循环导入

    status = status or change.status
    project, records = change.project, status.get("approvals") or []
    problems, bad = [], set()
    for i, a in enumerate(records):
        via = a.get("via")
        if via == "engine":
            # 退回、升级通道时引擎作废之前的批准：只会让文档重新要人批准。带这个标记的批准、驳回一律不算数
            why = None if a["decision"] == "superseded" else f"引擎只会写“作废”，不会写“{a['decision']}”"
        elif via == "cr":
            why = _cr_approval_problem(change, a)
        elif via == "forge":
            # 代码托管平台上人的批准、要求修改，经桥接密钥签名记下（第 21 节）：按签名和平台上的依据核对
            why = signing.forge_problem(project, change.id, a, records)
        elif via == "policy":
            # 引擎按主检出的 auto_release 策略代替人确认发布：不是人的批准，按记录的依据重新核对（02-engine.md 17.3）
            from . import policy
            why = policy.record_problem(change, a, records)
        elif a["decision"] == "superseded":
            why = "作废的记录只能由引擎写（via: engine）"
        else:
            # 人的审批：签名核对；先签名、重新审查通过后才生效的批准（03-workbench.md 9.4）另核对审查的结论
            why = signing.approval_problem(project, change.id, a) or rereview.record_problem(change, a)
        if why:
            bad.add(i)
            problems.append(f"{a['at']} {a['by']} 对 {a['stage']} 阶段 {a['artifact']} 的 {a['decision']} 不算数：{why}")
    stages = change.lane["stages"]
    passed = stages[:stages.index(status["stage"])] if status["stage"] in stages else []
    if status["state"] == "done" and status["stage"] in stages:
        passed.append(status["stage"])
    for stage in (s for s in passed if s in change.lane.get("human_gates", [])):
        latest = {a["artifact"]: (i, a) for i, a in enumerate(records) if a["stage"] == stage}
        if not latest:
            problems.append(f"{stage} 阶段要人批准，但没有任何审批记录")
        for artifact, (i, a) in latest.items():
            if i in bad or a["decision"] != "approved":
                problems.append(f"{stage} 阶段要人批准，{artifact} 最后一条有效的记录不是批准（{a['decision']}）")
    return problems, bad


def _cr_approval_problem(change: Change, record: dict) -> str | None:
    """变更请求落实时引擎记下的批准（via: cr）能不能当真。

    L1、可兼容的 L2 按协议由 reviewer 裁决、architect 落实，不需要人：这里核对的是那个请求确实以这个版本落实了
    （变更请求文件也是没有签名的状态，见 02-engine.md 15.5）。需要人裁决的请求（requires_human）必须能追到一条人的有效签名：
    人裁决采纳时的签名，或人落实时的签名。追不到就不算数。"""
    from . import cr as crs, signing  # 避免循环导入

    c = next((x for x in crs.all_crs(change) if x["id"] == record.get("comment")), None)
    res = (c or {}).get("resolution") or {}
    files = res.get("applied_files") or {}
    if c is None or c["status"] != "applied" or not any(
            f.endswith("/" + record["artifact"]) and sha == record["sha256"] for f, sha in files.items()):
        return f"对应的变更请求 {record.get('comment')} 没有以这个版本落实"
    if record["decision"] != "approved":
        return f"变更请求只会让文档记为批准，不会记为 {record['decision']}"
    if not c.get("requires_human"):
        return None
    project, expect = change.project, {"change": change.id, "cr": c["id"]}
    decided = signing.verify_record(project, {"by": res.get("decided_by"), "signed": res.get("signed")}, "cr",
                                    {**expect, "op": "resolve", "accept": True})
    applied = signing.verify_record(project, {"by": res.get("applied_by"), "signed": res.get("applied_signed")}, "cr",
                                    {**expect, "op": "apply"})
    if decided and applied:
        return f"{c['id']} 需要人裁决，但裁决和落实都追不到人的有效签名（裁决：{decided}；落实：{applied}）"
    return None


def g3_approvals_signed(c: Context) -> Result:
    return _result("G3", "审批记录有审批人的有效签名，要人批准的阶段都批准过", approval_problems(c.change, c.status)[0])


def approved_doc_changes(change: Change) -> dict[str, str]:
    """批准之后又变了的文档 → 怎么变的。闸门 G1 和调度器共用：调度器靠它在启动角色之前就把变更交给人。"""
    # 每个文档以最后一条记录为准：被驳回或因退回而作废后，文档可以再改。核对不过的记录不算（G3 会报出来）
    status = change.status
    _, bad = approval_problems(change, status)
    latest: dict[str, dict] = {}
    for i, a in enumerate(status.get("approvals", [])):
        if i not in bad:
            latest[a["artifact"]] = a
    found = {}
    for artifact, a in latest.items():
        if a["decision"] != "approved" or a.get("commit"):
            continue  # 发布确认记录的是提交，不是文档
        path = change.path(artifact)
        if not path.is_file():
            found[artifact] = f"{artifact} 已被批准，但文件不存在了"
        elif sha256(path) != a["sha256"]:
            found[artifact] = f"{artifact} 在 {a['at']} 被 {a['by']} 批准后又被修改。已批准的文档只能通过变更请求修改"
    return found


def g1_approved_unchanged(c: Context) -> Result:
    errs = list(approved_doc_changes(c.change).values())
    return _result("G1", "已批准的文档未被改动", errs)


def g2_lane_fits(c: Context) -> Result:
    title = "变更符合当前通道的规则"
    v = lanes.verify(c.change)
    if not v["determinable"]:
        if not c.change.project.uses_git:  # 13.7：不在 git 仓库里的试用项目没有分支，通道校验本来就做不了
            return Result("G2", title, "skip", ["不在 git 仓库里，无法校验通道"])
        # 在仓库里却判定不了：不能当成通过或跳过（审查报告 G6）
        return Result("G2", title, "fail", [f"找不到主干分支 {c.change.project.base}，或变更分支和它没有共同的祖先：判定不了改动了什么，"
                                            "无法校验通道。核对 aipm.yaml 的 base_branch"])
    errs = [f"需要升级到 {e['min_lane']} 通道：{e['reason']}" for e in v["escalations"]]
    if errs:
        errs.append("运行 aipm lane verify --apply 升级通道")
    return _result("G2", title, errs + v["violations"])


# ---------- plan ----------

def p1_intent_answers(c: Context) -> Result:
    if c.intent is None:
        return _result("P1", "intent.md 四个必答问题有内容", ["intent.md 不存在"])
    doc, project = docs.parse(c.intent, "intent.md"), c.change.project
    required = INTENT_LITE_REQUIRED if lanes.is_lite_intent(c.change) else INTENT_REQUIRED
    errs = list(doc.problems)  # 标识重复、挂错地方、写错：文档的结构不可信，出不了阶段
    errs += [f"小节{docs.label(project, 'intent.md', k)}缺失或没有实质内容" for k in required if not md.has_content(doc.section(k))]
    if not md.id_blocks(c.body(c.intent), "SC"):
        errs.append("小节“成功标准”里没有任何 `### SC-n` 条目")
    return _result("P1", "intent.md 四个必答问题有内容", errs)


def p2_success_criteria(c: Context) -> Result:
    title = "每条成功标准可度量，或说明了为何不可度量"
    blocks = md.id_blocks(c.body(c.intent), "SC")
    in_trace = c.trace.get("success_criteria") or []
    errs = _sync("成功标准", set(blocks), set(_ids(in_trace)), "intent.md")
    for sc_id, (name, _) in blocks.items():
        if md.is_blank_value(name):
            errs.append(f"intent.md 的 {sc_id} 没有名称")
    for sc in in_trace:
        if sc.get("measurable") is True and not sc.get("metric"):
            errs.append(f"{sc.get('id')} 标为可度量，但没有 metric")
        if sc.get("measurable") is False and not sc.get("reason"):
            errs.append(f"{sc.get('id')} 标为不可度量，但没有写 reason")
        # 有 maintain 阶段的通道会在上线后评估成功标准：不可度量的必须有人负责
        if sc.get("measurable") is False and "maintain" in c.change.lane["stages"] and not sc.get("evaluation"):
            errs.append(f"{sc.get('id')} 不可度量，必须在 trace.yaml 里写明 evaluation.by（谁来评估）和 evaluation.when（什么时候评估）")
    return _result("P2", title, errs)


def p3_assumptions_present(c: Context) -> Result:
    doc = docs.parse(c.intent, "intent.md")
    needed = ("assumptions",) if lanes.is_lite_intent(c.change) else ("assumptions", "open-questions")
    errs = [f"intent.md 缺少小节{docs.label(c.change.project, 'intent.md', k)}" for k in needed if not doc.has(k)]
    return _result("P3", "intent.md 有“假设”和“待定问题”两节", errs)


# ---------- design ----------

def d1_sc_covered(c: Context) -> Result:
    scs = set(_ids(c.trace.get("success_criteria")))
    covered: set[str] = set()
    errs = []
    for ac in c.trace.get("acceptance_criteria") or []:
        refs = set(ac.get("satisfies") or [])
        covered |= refs
        if refs - scs:
            errs.append(f"{ac.get('id')} 引用了不存在的成功标准：{', '.join(sorted(refs - scs))}")
    if scs - covered:
        errs.append(f"没有被任何验收标准覆盖的成功标准：{', '.join(sorted(scs - covered))}")
    return _result("D1", "每条成功标准至少被一条验收标准覆盖", errs)


def d2_ac_decidable(c: Context) -> Result:
    title = "每条验收标准有前置条件、操作、预期结果"
    if c.spec is None:
        return _result("D2", title, ["spec.md 不存在"])
    blocks = md.id_blocks(c.body(c.spec), "AC")
    doc = docs.parse(c.spec, "spec.md")
    errs = list(doc.problems)
    errs += _sync("验收标准", set(blocks), set(_ids(c.trace.get("acceptance_criteria"))), "spec.md")
    if not blocks:
        errs.append("spec.md 里没有任何 `### AC-n` 条目")
    for ac_id, (name, content) in blocks.items():
        if md.is_blank_value(name):
            errs.append(f"{ac_id} 没有名称")
        f = doc.block_fields(ac_id)
        missing = [k for k in AC_FIELDS if md.is_blank_value(f.get(k))]
        if missing:
            errs.append(f"{ac_id} 缺少：{docs.field_list(missing)}")
    return _result("D2", title, errs)


def open_questions(change: Change) -> list[str]:
    """需求文档（intent、spec）里还没有回答的待定问题。

    待定问题是 AI 判断必须由人回答的问题，归人，不归任何角色：角色答不了，把它当成闸门失败派回去只会空转。
    所以提交出阶段时有待定问题就转给人，批准之前必须答完。"""
    out = []
    for name in ("intent.md", "spec.md"):
        text = change.read(name)
        if text is None:
            continue
        # 按标识认（G7）：@open-questions 里没勾的，加上文档里别处没勾的复选框（标识挂在空小节上、问题写在别处，照样算）
        out += [f"{name}：{q}" for q in docs.parse(text, name).open_questions()]
    return out


def d3_no_open_questions(c: Context) -> Result:
    return _result("D3", "待定问题已清空", [f"有未回答的待定问题（{q}）" for q in open_questions(c.change)])


def _review_result(c: Context, kind: str, gid: str, title: str) -> Result:
    """独立审查的闸门（D4、A4、V10）：结论来自引擎记录的审查（aipm review），逐条、绑定到被审的内容；归属由审查记录分好。"""
    from . import review  # 避免循环导入

    errors, owned = review.gate(c.change, kind)
    r = _result(gid, title, errors)
    r.owned = owned or None
    return r


def d4_spec_review(c: Context) -> Result:
    # 语义上的忠实（spec 是否忠实于 intent）确定性的检查做不了：独立的审查角色逐条给结论，结论走引擎的记录（审查报告 C2）
    return _review_result(c, "spec", "D4", "spec 经独立审查：intent 的每条成功标准都有结论且满足")


# ---------- architect ----------

def _closure(tasks: list[dict]) -> tuple[dict[str, set[str]], list[str]]:
    """每个任务的全部（传递）依赖；同时报告环。"""
    deps = {t["id"]: set(t.get("depends_on") or []) for t in tasks}
    cycles: list[str] = []
    done: dict[str, set[str]] = {}

    def visit(node: str, stack: list[str]) -> set[str]:
        if node in done:
            return done[node]
        if node in stack:
            cycles.append(" → ".join(stack[stack.index(node):] + [node]))
            return set()
        acc: set[str] = set()
        for d in deps.get(node, ()):  # 不存在的依赖由 A1 另行报告
            if d in deps:
                acc |= {d} | visit(d, stack + [node])
        done[node] = acc
        return acc

    for t in deps:
        visit(t, [])
    return done, sorted(set(cycles))


def a1_trace_complete(c: Context) -> Result:
    t = c.trace
    scs = {s["id"]: s for s in t.get("success_criteria") or []}
    acs = set(_ids(t.get("acceptance_criteria")))
    tasks = t.get("tasks") or []
    tests = t.get("tests") or []
    monitors = t.get("monitors") or []
    task_ids = set(_ids(tasks))
    errs = []

    # 规则 1：SC → AC
    errs += d1_sc_covered(c).messages
    # 工作单元（审查报告 G1）：每个任务属于一个写对了的单元，单元的类由角色决定，跨单元不依赖
    errs += units.problems(t)
    # 规则 2：AC → 实现类单元（dev）的任务、测试
    impl = {u.id for u in units.all_units(t) if u.cls == "impl"}
    dev_cover = {a for x in tasks if units.task_unit_id(t, x) in impl for a in x.get("covers") or []}
    test_cover = {a for x in tests for a in x.get("verifies") or []}
    if acs - dev_cover:
        errs.append(f"没有 dev 任务覆盖的验收标准：{', '.join(sorted(acs - dev_cover))}（实现类单元的任务都没有覆盖它们）")
    if acs - test_cover:
        errs.append(f"没有测试验证的验收标准：{', '.join(sorted(acs - test_cover))}")
    # 新的行为至少要有一个“改动之前会失败”的测试来验证，否则 V7 没有东西可以核对
    from . import evidence  # 避免循环导入
    proving = {a for x in tests if evidence.expectation(x, t) == "fail" for a in x.get("verifies") or []}
    behaviour = {a["id"] for a in t.get("acceptance_criteria") or [] if not a.get("invariant")}
    unproven = (behaviour & test_cover) - proving
    if unproven:
        errs.append(f"只被保护已有行为的测试（baseline: pass）验证的验收标准：{', '.join(sorted(unproven))}。"
                    "新的行为至少要有一个在改动之前会失败的测试")
    # 规则 3：可度量的 SC → 监控项
    monitored = {m.get("measures") for m in monitors}
    unmonitored = sorted(i for i, s in scs.items() if s.get("measurable") and i not in monitored)
    if unmonitored:
        errs.append(f"可度量但没有监控项的成功标准：{', '.join(unmonitored)}")
    # 规则 4：引用都存在
    for x in tasks:
        bad = set(x.get("covers") or []) - acs
        if bad:
            errs.append(f"{x['id']} 覆盖了不存在的验收标准：{', '.join(sorted(bad))}")
        bad = set(x.get("depends_on") or []) - task_ids
        if bad:
            errs.append(f"{x['id']} 依赖了不存在的任务：{', '.join(sorted(bad))}")
    for x in tests:
        bad = set(x.get("verifies") or []) - acs
        if bad:
            errs.append(f"{x['id']} 验证了不存在的验收标准：{', '.join(sorted(bad))}")
        if x.get("task") not in task_ids:
            errs.append(f"{x['id']} 所属的任务 {x.get('task')} 不存在")
    for m in monitors:
        if m.get("measures") not in scs:
            errs.append(f"{m.get('id')} 指向不存在的成功标准 {m.get('measures')}")
    # 规则 5：文档与 trace 的 ID 一致
    errs += _sync("成功标准", set(md.id_blocks(c.body(c.intent), "SC")), set(scs), "intent.md")
    if "design" in c.change.lane["stages"]:
        errs += _sync("验收标准", set(md.id_blocks(c.body(c.spec), "AC")), acs, "spec.md")
    # 引用其他变更的验收标准时，被引用的必须存在
    for ac in t.get("acceptance_criteria") or []:
        if ac.get("ref"):
            other_id, _, ac_id = ac["ref"].partition(":")
            project = c.change.project
            other = project.change(other_id).trace if other_id in project.change_ids() else None
            known = _ids((other or {}).get("acceptance_criteria"))
            if ac_id not in known:
                errs.append(f"{ac['id']} 引用的 {ac['ref']} 不存在")
    if c.plan is None:
        errs.append("tech-plan.md 不存在")
    else:
        body = c.body(c.plan)
        doc = docs.parse(c.plan, "tech-plan.md")
        errs += doc.problems  # 标识重复、挂错地方、写错（G7）
        errs += _sync("任务", set(md.id_blocks(body, "T")), task_ids, "tech-plan.md")
        errs += _sync("测试", set(md.id_blocks(body, "TS")), set(_ids(tests)), "tech-plan.md")
        section = doc.section("monitoring") or ""
        in_doc = {row[0] for row in md.table_rows(section) if row and row[0].startswith("M-")}
        errs += _sync("监控项", in_doc, set(_ids(monitors)), "tech-plan.md")
    # 规则 6：无环
    _, cycles = _closure(tasks)
    errs += [f"任务依赖成环：{cyc}" for cyc in cycles]
    return _result("A1", "追溯链完整", errs)


def a2_contracts_valid(c: Context) -> Result:
    root = c.change.workspace / "contracts"
    errs: list[str] = []
    notes: list[str] = []

    def load(name: str):
        path = root / name
        if not path.is_file():
            notes.append(f"contracts/{name} 不存在，跳过")
            return None
        try:
            return parse_yaml(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            errs.append(f"contracts/{name} 不是合法的 YAML：{str(e).splitlines()[0]}")
            return None

    api = load("api.openapi.yaml")
    if api is not None and not (isinstance(api, dict) and "openapi" in api and isinstance(api.get("paths"), dict)):
        errs.append("contracts/api.openapi.yaml 缺少 openapi 或 paths")
    ui = load("ui-manifest.yaml")
    if ui is not None:
        if not (isinstance(ui, dict) and isinstance(ui.get("pages"), list)):
            errs.append("contracts/ui-manifest.yaml 缺少 pages 列表")
        else:
            seen: dict[str, str] = {}
            for page in ui["pages"]:
                for item in (page.get("states") or []) + (page.get("elements") or []):
                    tid = item.get("testid")
                    if tid and tid in seen:
                        errs.append(f"testid 重复：{tid}（页面 {seen[tid]} 和 {page.get('id')}）")
                    elif tid:
                        seen[tid] = page.get("id")
    sql = root / "schema.sql"
    if not sql.is_file():
        notes.append("contracts/schema.sql 不存在，跳过")
    elif not sql.read_text(encoding="utf-8").strip():
        errs.append("contracts/schema.sql 是空文件")
    r = _result("A2", "契约文件语法合法", errs)
    if not errs:
        r.messages = notes
    return r


def _static_prefix(glob: str) -> str:
    for i, ch in enumerate(glob):
        if ch in "*?[":
            return glob[:i]
    return glob


def _may_overlap(a: str, b: str) -> bool:
    """保守判断两个 glob 是否可能匹配到同一个文件：比较通配符之前的固定前缀。"""
    pa, pb = _static_prefix(a), _static_prefix(b)
    if pa == a and pb == b:
        return a == b
    return pa.startswith(pb) or pb.startswith(pa)


def a3_scopes_disjoint(c: Context) -> Result:
    """任务的文件范围，负责它的角色按 aipm.yaml 写得进去（permissions.scope_gaps）；可并行的任务文件范围不重叠。列出了工作单元（units）时，不同单元的任何两个任务都不能重叠（审查报告 G1）：
    不同单元在各自的工作区里同时工作、只在合并时相遇，依赖关系不能让它们错开（跨单元的依赖 A1 就不认），
    重叠就一定在合并时冲突或互相覆盖，所以在方案阶段就拦住，不留到合并。
    旧写法（dev、test、e2e 各一个单元）照旧：有先后依赖的任务不算并行，各角色的可写范围本来就分开。"""
    tasks = [x for x in c.trace.get("tasks") or [] if isinstance(x, dict)]
    closure, _ = _closure(tasks)
    split = units.declared(c.trace)
    errs = []
    for i, x in enumerate(tasks):
        for y in tasks[i + 1:]:
            ux, uy = units.task_unit_id(c.trace, x), units.task_unit_id(c.trace, y)
            across = split and ux != uy
            if not across and (y["id"] in closure.get(x["id"], ()) or x["id"] in closure.get(y["id"], ())):
                continue  # 有先后依赖的任务不会并行
            hit = [(p, q) for p in x.get("scope") or [] for q in y.get("scope") or [] if _may_overlap(p, q)]
            if hit and across:
                errs.append(f"{x['id']} 和 {y['id']} 属于不同的单元（{ux}、{uy}），文件范围可能重叠：{hit[0][0]} 与 {hit[0][1]}。"
                            "不同单元在各自的工作区里同时工作，重叠的文件合并时会冲突：把范围分开，或把这些任务放进同一个单元")
            elif hit:
                errs.append(f"{x['id']} 和 {y['id']} 可并行但文件范围可能重叠：{hit[0][0]} 与 {hit[0][1]}")
    for g in permissions.scope_gaps(c.change.project.config, c.trace):
        allowed = "、".join(permissions.role_writes(c.change.project.config, g["role"])) or "无"
        errs.append(f"{'、'.join(map(str, g['tasks']))} 的文件范围 {g['path']} 不在 {g['role']} 的可写范围（{allowed}）里，到了 develop 会写不进去。"
                    + (f"它{g['why_not']}" if g["why_not"] else
                       f"优先换一个不用改它的做法；确实要改，就留着这个范围，用 aipm escalate 交给人，问题里写明 {g['path']} 和为什么要改：人可以直接允许"))
    return _result("A3", "任务的文件范围：负责的角色写得进去，可并行的、不同单元的不重叠", errs)


def a4_review_clean(c: Context) -> Result:
    # 审查结论是引擎状态（aipm review），不读 tech-plan.md 里的任何一节：architect 改不了它。
    # 逐条：spec 的每条验收标准（没有 spec 的通道是 intent 的每条成功标准）都要有满足的结论（审查报告 C2）
    return _review_result(c, "plan", "A4", "技术方案经独立审查：逐条覆盖上游的每一条，没有未解决的阻断意见，审查之后没有再改")


def a5_migration_plan(c: Context) -> Result:
    title = "有破坏性契约变更或走 critical 通道时，有迁移和回滚方案"
    breaking = lanes.breaking_summary(c.change)
    critical = c.status.get("lane") == "critical"
    if not breaking and not critical:
        return Result("A5", title, "pass", ["未声明破坏性变更，通道不是 critical，无需迁移方案"])
    f = docs.parse(c.plan, "tech-plan.md").fields("migration-rollback")
    project = c.change.project
    missing = [k for k in ("migration-steps", "rollback-steps") if md.is_blank_value(f.get(k))]
    why = "通道为 critical" if critical else f"有不向后兼容的改动（{'；'.join(breaking[:3])}）"
    where = docs.label(project, "tech-plan.md", "migration-rollback")
    return _result("A5", title, [f"{why}，但{where}缺少：{docs.field_list(missing)}"] if missing else [])


def a6_dependencies_declared(c: Context) -> Result:
    title = "已声明是否新增外部依赖或服务"
    if lanes.declared_dependencies(c.change) is None:
        where = docs.label(c.change.project, "tech-plan.md", "contract-changes")
        return _result("A6", title, [f"tech-plan.md {where}一节没有填写{docs.field_label(c.change.project, 'new-dependencies')}（没有就写“无”）"])
    return _result("A6", title, [])


# ---------- develop ----------

def v1_tasks_done(c: Context) -> Result:
    tasks = c.status.get("tasks") or {}
    pending = sorted(t for t, s in tasks.items() if s["status"] != "done")
    errs = [f"未完成的任务：{', '.join(pending)}"] if pending else []
    if not tasks:
        errs.append("status.yaml 里没有登记任何任务")
    return _result("V1", "全部任务已完成", errs)


def v2_tests_pass(c: Context) -> Result:
    from . import flaky  # 避免循环导入

    # 失败时在同一个提交上重跑，区分偶发失败（审查报告 C6）：只有失败过、重跑又通过了的才算偶发
    return flaky.suite_result(c.change, "V2", "全部测试通过")


def v3_no_open_crs(c: Context) -> Result:
    open_ids = set(c.status["change_requests"]["open"])
    cr_dir = c.change.state_dir / "change-requests"
    for path in sorted(cr_dir.glob("*.yaml")) if cr_dir.is_dir() else []:
        try:
            data = load_yaml(path) or {}
        except Exception:  # 读不了的 CR 文件按未关闭处理
            open_ids.add(path.stem)
            continue
        if data.get("status") in ("open", "under_review", "accepted"):
            open_ids.add(data.get("id") or path.stem)
    return _result("V3", "没有未关闭的变更请求",
                   [f"未关闭的变更请求：{', '.join(sorted(open_ids))}"] if open_ids else [])


def _git_gate(c: Context, id: str, title: str, fn) -> Result:
    if not c.status.get("baseline_commit") or git(c.change.workspace, "rev-parse", "--git-dir") is None:
        return _result(id, title, ["没有 baseline_commit 或不在 git 仓库里，无法核对提交"])
    try:
        return _result(id, title, fn(c.change, "HEAD"))
    except GitFailure:
        raise  # 判定不了：由 _timed 记成失败，写明是哪条查询（审查报告 G6）
    except AipmError as e:
        return _result(id, title, [str(e)])


def v4_commits_in_scope(c: Context) -> Result:
    return _git_gate(c, "V4", "每个提交都在所属任务的文件范围内，每个单元只提交了自己的任务", develop.scope_and_unit_errors)


def v5_upstream_untouched(c: Context) -> Result:
    return _git_gate(c, "V5", "develop 期间上游文档和契约未被改动", develop.upstream_change_errors)


def _undeclared_dependency_changes(change: Change, tip: str) -> list[str]:
    manifests = permissions.named(change.project.config, "dependency_manifests")
    if not manifests or lanes.declared_dependencies(change):
        return []  # 没配置清单文件，或方案里已声明新增依赖
    # 从起点算（repo.origin_commit）：退回再回来时第一轮改的依赖清单也算，合进来的主干的改动不算
    r = develop._git_ok(change.workspace, "diff", "--name-only", "-z", origin_commit(change.status), tip)
    touched = [f for f in r.stdout.split("\0") if f and permissions.matches(f, manifests)]
    return [f"tech-plan 声明没有新增外部依赖，但依赖清单被改动了：{f}。新增依赖需要通过变更请求补进方案" for f in touched]


def v6_dependencies_as_declared(c: Context) -> Result:
    return _git_gate(c, "V6", "依赖清单的改动与方案声明一致", _undeclared_dependency_changes)


def v7_test_evidence(c: Context) -> Result:
    from . import evidence  # 避免循环导入

    found: list[dict] = []
    status, messages = evidence.check(c.change, suite_passed=_suite_passed(c, "V2"), findings=found)
    r = Result("V7", "登记的测试都有通过的用例，且验证到了这次改动", status, messages)
    r.findings = found
    return r


def _suite_passed(c: Context, gate: str) -> bool | None:
    """这次运行里测试命令（V2）的结论。没有运行时是 None。"""
    r = c.results.get(gate)
    return None if r is None else r.status != "fail"


def v8_delivered_tests(c: Context) -> Result:
    from . import evidence  # 避免循环导入

    status, messages = evidence.check_delivered(c.change)
    return Result("V8", "以前的变更交付的测试都还在", status, messages)


def v10_code_review(c: Context) -> Result:
    """develop 出口的独立代码审查（审查报告 C1）：在其余 develop 闸门之后。其余闸门没通过时不请审查（先修，审的才是要交付的代码）。"""
    title = "代码经独立审查：spec 的每条验收标准都有结论且满足，结论针对的就是现在的提交"
    earlier = [r.id for r in c.results.values() if r.status == "fail" and r.id != "V10"]
    if earlier:
        return Result("V10", title, "skip", [f"其余闸门没有通过（{'、'.join(earlier)}）：先修好，之后再请独立审查"])
    return _review_result(c, "code", "V10", title)


def v9_reproduction(c: Context) -> Result:
    """引擎为事故自动建立的修复：复现测试在出问题的提交上失败、修复后通过。其余变更不适用。"""
    from . import incident  # 避免循环导入

    found: list[dict] = []
    status, messages = incident.reproduction(c.change, suite_passed=_suite_passed(c, "V2"), findings=found)
    r = Result("V9", "事故修复的复现测试在出问题的提交上失败、修复后通过", status, messages)
    r.findings = found
    return r


# ---------- deploy ----------

def r1_regression(c: Context) -> Result:
    from . import flaky  # 避免循环导入

    return flaky.suite_result(c.change, "R1", "回归测试通过")


def r2_conformance(c: Context) -> Result:
    from . import contracts  # 避免循环导入

    problems, notes = contracts.conformance(c.change)
    return Result("R2", "实现与契约一致", "fail" if problems else "pass", problems or notes)


def r3_ai_config_eval(c: Context) -> Result:
    from . import evals  # 避免循环导入

    title = "AI 配置有变化时，回归达标"
    project = c.change.project
    changed = lanes.changed_since_base(c.change)
    if changed is None:
        return _result("R3", title, ["不在 git 仓库里或找不到主干分支，无法判断 AI 配置是否有变化"])
    touched = [f for f in changed if permissions.matches(f, permissions.named(project.config, "ai_config"))]
    if not touched:
        return Result("R3", title, "pass", ["AI 配置没有变化"])
    settings = project.config.get("evals") or {}
    if not evals.load_tasks(project):
        if settings.get("allow_empty"):
            return Result("R3", title, "pass", ["AI 配置有变化，但还没有回归任务（配置里允许）"])
        return _result("R3", title, [f"AI 配置有变化（{'、'.join(touched[:3])}），但 evals/ 下没有回归任务"])
    latest = evals.latest(project)
    if latest is None or latest["config_hash"] != evals.config_hash(project, c.change.workspace):
        return _result("R3", title, [f"AI 配置有变化（{'、'.join(touched[:3])}），需要对这个变更的配置运行 aipm eval run --change {c.change.id}"])
    if not latest["passed"]:
        why = latest["regressions"] or [f"通过率 {latest['pass_rate']} 低于 {latest['min_pass_rate']}"]
        return _result("R3", title, ["最近一次回归未达标：" + "；".join(why)])
    return Result("R3", title, "pass", [f"回归达标，通过率 {latest['pass_rate']}"])


def r4_release_plan(c: Context) -> Result:
    title = "高风险变更有回滚和灰度方案"
    required = (c.change.lane.get("limits") or {}).get("require") or []
    f = docs.parse(c.plan, "tech-plan.md").fields("migration-rollback")
    project = c.change.project
    wanted = {"rollback_plan": "rollback-steps", "staged_rollout": "staged-rollout"}
    missing = [fid for key, fid in wanted.items() if key in required and md.is_blank_value(f.get(fid))]
    if not any(k in required for k in wanted):
        return Result("R4", title, "pass", ["当前通道不要求"])
    where = docs.label(project, "tech-plan.md", "migration-rollback")
    return _result("R4", title, [f"tech-plan{where}缺少：{docs.field_list(missing)}"] if missing else [])


def r5_deploy_plan(c: Context) -> Result:
    from . import release  # 避免循环导入

    return _result("R5", "有完整的发布方案和回滚命令", release.plan_errors(c.change))


STAGE_CHECKS = {
    "plan": [p1_intent_answers, p2_success_criteria, p3_assumptions_present],
    "design": [d1_sc_covered, d2_ac_decidable, d3_no_open_questions, d4_spec_review],
    "architect": [a1_trace_complete, a2_contracts_valid, a3_scopes_disjoint, a4_review_clean, a5_migration_plan,
                  a6_dependencies_declared],
    "develop": [v1_tasks_done, v3_no_open_crs, v4_commits_in_scope, v5_upstream_untouched,
                v6_dependencies_as_declared, v2_tests_pass, v7_test_evidence, v8_delivered_tests, v9_reproduction, v10_code_review],
    "deploy": [r5_deploy_plan, r2_conformance, r3_ai_config_eval, r4_release_plan, r1_regression],
}
COMMON = ("G0", "G1", "G2", "G3")  # 每个阶段都运行的通用闸门

# 每个闸门的归属（审查报告 C4）：没通过时由谁处理。没有默认值：新增的闸门不在这里声明，tests/test_ownership.py 就失败。
#   role:<角色>   这个角色能修。调度器带着原话启动它；被退回的次数有上限，用完交给人（owners.relaunch、owners.send_back）
#   human         没有哪个角色能修，重试也不会变：暂停，带着原话交给人（handoff.pause）
#   engine        引擎自己处理（升级通道、跟上主干）
#   approval      归人回答，走正常的审批：提交时转给人（待定问题）
#   split:<规则>  同一个闸门的不同失败归不同的人，按 owners.py 里同名的规则逐条分；分不出归属的交给人
# 检查自己知道某条失败归谁时写在 Result.owned 里，优先于这里的声明（例如偶发失败的测试是谁写的）。
OWNERS = {
    "G0": "split:structure",   # status.yaml 的问题归人（角色写不了状态）；trace.yaml 的归这个阶段写它的角色，别的阶段归人
    "G1": "human",             # 已批准的文档被改：角色无权改回
    "G2": "split:lane",        # 命中升级规则归引擎（升级通道）；违反当前通道的硬限制归人（改通道或缩小改动）
    "G3": "human",             # 审批的签名：只有人能签
    "P1": "role:planner", "P2": "role:planner", "P3": "role:planner",
    "D1": "role:designer", "D2": "role:designer",
    "D3": "approval",          # 待定问题：人回答
    # 独立审查（D4、A4、V10）：没审、在等、内容变了、审查者漏了条目或结论含糊 → 引擎请 reviewer 审（review）；
    # 不满足的条目、未解决的阻断意见 → 被审内容的作者；轮数用完、记录被绕过引擎改过 → 人。检查总在 Result.owned 里写明
    "D4": "split:review",
    "A1": "role:architect", "A2": "role:architect", "A3": "role:architect",
    "A4": "split:review",      # 同 D4。审查的来回由审查轮数限制（thresholds.max_review_rounds），不算返工；待审查时调度器启动 reviewer
    "A5": "role:architect", "A6": "role:architect",
    "V1": "split:tasks",       # 没做完的任务归任务的角色
    "V2": "split:suite",       # 稳定失败归 dev；这次变更自己的测试偶发归写它的角色；以前的测试偶发超过上限、分不清是哪个测试的归人
    "V3": "human",             # 合并时还有没关闭的变更请求：调度器本该先处理它们，到这里说明状态对不上
    "V4": "human", "V5": "human", "V6": "human",  # 合并前已经按角色逐个分支核对过；合并之后才发现的，不是哪个角色的分支能修的
    "V7": "split:test_id",     # 按测试 ID 找到写它的角色
    "V8": "split:test_path",   # 按测试文件找到任务范围包含它的角色
    "V9": "split:test_id",
    "V10": "split:review",     # 同 D4：不满足的条目和阻断意见按审查者写的归属退回 dev 或 test
    "R1": "split:suite",       # deploy 阶段没有写代码和测试的角色：稳定失败、这次的测试偶发都归人；以前的测试偶发放过或超过上限归人
    "R2": "human", "R3": "human", "R4": "human",  # 实现、AI 配置回归（要人或 CI 运行 aipm eval run）、已批准的方案：releaser 都改不了
    "R5": "role:releaser",
    # 可配置的检查（审查报告 C7）：Q 加数字，归属写在 aipm.yaml 的 quality_gates 里每一项的 owner（没有默认值，写错了这项闸门失败、归人）
    "Q*": "config",
}


def gate_id(check) -> str:
    return getattr(check, "gate_id", None) or check.__name__.split("_")[0].upper()


def owner_spec(gid: str) -> str | None:
    """一个闸门声明的归属。可配置的检查（Q 加数字）共用一条声明，具体的归属在配置里。"""
    from . import quality  # 避免循环导入
    return OWNERS.get("Q*") if quality.ID.match(gid) else OWNERS.get(gid)


def stage_checks(change: Change, stage: str) -> list:
    """这个阶段的出口要运行的检查：引擎自己的，加上 aipm.yaml 里配置在这个阶段的（quality_gates）。
    可配置的检查排在测试、证据之后，独立审查（V10）之前：审查最后做，审的是其余检查都通过了的代码。"""
    from . import quality  # 避免循环导入
    built = list(STAGE_CHECKS.get(stage, []))
    extra = quality.checks_for(change.project, stage)
    if built and built[-1] is v10_code_review:
        return built[:-1] + extra + built[-1:]
    return built + extra


def all_gate_ids() -> list[str]:
    return [*COMMON, *(gate_id(check) for checks in STAGE_CHECKS.values() for check in checks)]


# git 查询超时或出错、判定不了的失败归谁（审查报告 G6，02-engine.md 19.1）：不是哪个角色的产出有问题，重试也不一定会好，
# 交给人看（超时就调 git.timeout_seconds，仓库坏了就修仓库），人 aipm resume 之后重新判定。对所有闸门一样，优先于 OWNERS
UNDETERMINED = "human"
TITLES = {"G0": "status.yaml 和 trace.yaml 结构合法", "G1": "已批准的文档未被改动", "G2": "变更符合当前通道的规则",
          "G3": "审批记录有审批人的有效签名，要人批准的阶段都批准过"}


def _timed(change: Change, stage: str, gid: str, fn, c: "Context") -> Result:
    """运行一个闸门：量用时，标明有没有复用的结果；git 查询超时或出错时结果是失败（不是通过，也不是跳过），说明写明是哪条查询。"""
    from . import checks, isolation  # 避免循环导入

    before, clock = len(checks.runs()), time.monotonic()
    try:
        r = fn(c)
    except GitFailure as e:
        msg = f"判定不了，按失败处理：{e}"
        r = Result(gid, getattr(fn, "title", None) or TITLES.get(gid, gid), "fail", [msg], owned={UNDETERMINED: [msg]})
    except isolation.NotIsolated as e:  # 隔离用不上（mode: required）：检查命令没有运行，失败、归人，不退回成不隔离地运行（第 26 节）
        msg = f"检查命令没有运行，按失败处理：{e}"
        r = Result(gid, getattr(fn, "title", None) or TITLES.get(gid, gid), "fail", [msg], owned={UNDETERMINED: [msg]})
    r.seconds = round(time.monotonic() - clock, 3)
    r.reused = any(x["reused"] for x in checks.runs()[before:])
    if any(x.get("isolation") == "unisolated" for x in checks.runs()[before:]):  # mode: warn 而隔离用不上：如实写明
        r.messages.append("没有隔离：这一项的检查命令照常运行了，但不在操作系统级的隔离里（isolation.mode: warn）")
    checks.timing(change.project, {"at": now(), "kind": "gate", "gate": r.id, "stage": stage, "change": change.id,
                                   "seconds": r.seconds, "status": r.status, "reused": r.reused,
                                   "purpose": _purpose_name()})
    return r


def _purpose_name() -> str | None:
    from . import history  # 避免循环导入
    return history._purpose()


def _context(change: Change) -> "Context | GitFailure":
    try:
        return Context(change)
    except GitFailure as e:
        return e


def run(change: Change, stage: str) -> list[Result]:
    c = _context(change)
    if isinstance(c, GitFailure):  # 连文档都读不出来（已关闭的变更从分支上读）：每个闸门都判定不了
        msg = f"判定不了，按失败处理：{c}"
        results = [Result(g, TITLES.get(g, g), "fail", [msg], owned={UNDETERMINED: [msg]})
                   for g in [*COMMON, *(gate_id(x) for x in stage_checks(change, stage))]]
        _record(change, stage, results)
        return results
    # 闸门是只读检查，期间仓库不变：分叉点、改动的文件这些查询各项检查共用一份结果
    with lanes.memoized():
        results = [_timed(change, stage, "G0", g0_structure, c), _timed(change, stage, "G1", g1_approved_unchanged, c)]
        structure_ok = results[0].status == "pass"
        if structure_ok:
            results.append(_timed(change, stage, "G3", g3_approvals_signed, c))
        if structure_ok:
            results.append(_timed(change, stage, "G2", g2_lane_fits, c))
        for check in stage_checks(change, stage):
            if structure_ok:
                results.append(_timed(change, stage, gate_id(check), check, c))
                c.results[results[-1].id] = results[-1]
            else:  # 结构不合法时，后面的检查读不到可靠的数据
                results.append(Result(gate_id(check), "（因 G0 失败未运行）", "skip"))
    _record(change, stage, results)
    return results


def _record(change: Change, stage: str, results: list[Result]) -> None:
    """引擎据以行动的闸门运行（调用方用 history.gate_purpose 标明）记进流转记录；只是看一眼的不记。
    同样只在这时，把运行中观察到的偶发失败记进状态、发给人（flaky.record）。
    调用方如果在运行之前读了 status.yaml、之后要保存，要在运行之后重新读：这里可能已经保存过一次。"""
    from . import flaky, history  # 避免循环导入
    history.gates(change, stage, results)
    if history.recording_gates():
        flaky.record(change, results)


def record_run(change: Change, stage: str, results: list[Result]) -> None:
    """先运行、后决定要不要据以行动的（aipm approve 先核对、签名之后才记）：在 history.gate_purpose 里调用。"""
    _record(change, stage, results)


def run_stage(change: Change, stage: str) -> list[Result]:
    """只运行某个阶段自己的检查（不含 G1）。用于变更请求落实时重新核对上游文档。"""
    c = _context(change)
    if isinstance(c, GitFailure):
        msg = f"判定不了，按失败处理：{c}"
        results = [Result("G0", TITLES["G0"], "fail", [msg], owned={UNDETERMINED: [msg]})]
        _record(change, stage, results)
        return results
    structure = _timed(change, stage, "G0", g0_structure, c)
    results = [structure] if structure.status == "fail" else []
    for check in stage_checks(change, stage) if structure.status != "fail" else []:
        results.append(_timed(change, stage, gate_id(check), check, c))
        c.results[results[-1].id] = results[-1]
    _record(change, stage, results)
    return results


def passed(results: list[Result]) -> bool:
    return all(r.status != "fail" for r in results)
