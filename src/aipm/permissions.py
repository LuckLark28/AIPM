"""路径权限：某个角色在某个变更的当前阶段，能不能写某个文件。

同一套判定被两处使用：hook（aipm guard write，写之前拦截）和 CI（V4/V5，提交之后核对）。
拒绝时一定给出出路，告诉 agent 正确的做法是什么。
"""
from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import units
from .repo import STATE_DIR, Project

# 角色只在对应的阶段工作
ROLE_STAGE = {
    "planner": "plan", "designer": "design", "architect": "architect", "reviewer": "architect",
    "dev": "develop", "test": "develop", "e2e": "develop", "arbiter": "develop", "releaser": "deploy",
}
STAGELESS_ROLES = {"triager"}
# 项目初始化的会话（03-workbench.md 9.15）。这个角色只有这一种会话，所以角色名就是标记；能写什么由引擎写死，不看 aipm.yaml 的 roles
SURVEYOR = "surveyor"
ONBOARD_WORK = ".aipm/onboard/work"  # 它的工作目录，相对主检出
TASK_ROLES = units.TASK_ROLES  # develop 的任务只由这三种角色做；按任务、组件分的工作单元见 units.py


@dataclass
class Decision:
    allowed: bool
    reason: str = ""


@lru_cache(maxsize=512)
def _compile(glob: str) -> re.Pattern:
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(path: str, globs) -> bool:
    return any(_compile(g).match(path) for g in globs or [])


def expand(globs, paths_cfg: dict) -> list[str]:
    """把 @名字 展开成 aipm.yaml 的 paths 里对应的 glob 列表。"""
    out: list[str] = []
    for g in globs or []:
        out += list(paths_cfg.get(g[1:], [])) if g.startswith("@") else [g]
    return out


def named(config: dict, name: str) -> list[str]:
    return list((config.get("paths") or {}).get(name, []))


def is_test(config: dict, rel: str) -> bool:
    return matches(rel, named(config, "unit_tests") + named(config, "e2e_tests"))


def is_source(config: dict, rel: str) -> bool:
    """实现代码：在 paths.src 里，而且不是测试。测试目录放在源码目录里的项目（pkg/tests），两边都对得上的算测试。"""
    return matches(rel, named(config, "src")) and not is_test(config, rel)


def task_scopes(trace: dict, role: str, task_id: str | None = None, unit: str | None = None) -> list[str] | None:
    """这个会话（角色加单元，单元没写时按旧写法就是角色）的任务、或指定任务允许修改的文件范围。
    单元不存在、和角色对不上，或任务不属于这个单元时返回 None：只能写自己单元的任务的范围（审查报告 G1）。"""
    found = units.session_unit(trace, role, unit)
    if found is None:
        return None
    tasks = units.tasks(trace, found.id)
    if task_id:
        tasks = [t for t in tasks if t.get("id") == task_id]
        if not tasks:
            return None
    return [g for t in tasks for g in t.get("scope") or []]


# 不管 aipm.yaml 怎么写，人也不能用“允许”放开给开发角色的：引擎的状态、配置、提示词、会话的权限、CI、变更的文档
NEVER_GRANT = ("aipm.yaml", "lanes.yaml", "prompts/**", "CLAUDE.md", ".claude/**", ".mcp.json", ".git/**", ".aipm/**", "changes/**",
               "signals/**", "candidates/**")
_WILD = re.compile(r"[*?\[\]{}]")


def role_writes(config: dict, role: str) -> list[str]:
    """aipm.yaml 里这个角色的可写范围，@名字 展开。"""
    return expand(((config.get("roles") or {}).get(role) or {}).get("write"), config.get("paths") or {})


def _samples(glob: str) -> list[str]:
    """一个范围里有代表性的几个路径：每个都写得进去，就当整个范围写得进去。"""
    return list(dict.fromkeys(re.sub(r"\*", "x", glob.replace("**", deep)).replace("?", "x") for deep in ("x", "x/y")))


def _no_grant(config: dict, role: str, path: str) -> str | None:
    """这个文件为什么不能由人放开给 role；能放开时 None。"""
    parts = path.split("/")
    if _WILD.search(path):
        return "范围带通配符：要放开就写成具体的文件"
    if not path or path[0] in "/-@~" or any(p in ("", ".", "..") for p in parts) or any(ord(c) < 32 for c in path) or "\\" in path:
        return "不是仓库里的一个文件路径"
    if len(parts) > 1 and parts[0].startswith("."):
        return "在点开头的目录里（CI、工具的配置），只能由人改"
    if matches(path, [*NEVER_GRANT, *named(config, "migrations"), *expand(config.get("always_deny"), config.get("paths") or {})]):
        return "对所有 AI 只读（配置、CI、迁移文件或引擎的文件），只能由人改"
    if matches(path, named(config, "contracts")):
        return "是契约，只由 architect 改"
    if role == "dev" and is_test(config, path):
        return "是测试，dev 不能改：放进 test 或 e2e 的任务"
    if role != "dev" and is_source(config, path):
        return f"是实现代码，{role} 不能改：放进 dev 的任务"
    return None


def scope_gaps(config: dict, trace: dict | None) -> list[dict]:
    """追溯链里分给某个角色、而它按 aipm.yaml 写不进去的文件范围。每一项：role、path、tasks、why_not（人也不能放开的原因，能放开是 None）。
    守卫要两边都允许才放行（任务的 scope 和角色的 write），只有一边的在 develop 一定会被拦住。"""
    trace, found = trace or {}, {}
    config_paths = config.get("paths") or {}
    denied = [*NEVER_GRANT, *named(config, "migrations"), *named(config, "contracts"), *expand(config.get("always_deny"), config_paths)]
    for t in trace.get("tasks") or []:
        if not isinstance(t, dict):
            continue
        u = units.unit(trace, units.task_unit_id(trace, t))
        if u is None:
            continue  # 单元写错了，A1 报告
        allowed = role_writes(config, u.role)
        for path in t.get("scope") or []:
            ok = all(matches(s, allowed) and not matches(s, denied) and not (u.role == "dev" and is_test(config, s)) for s in _samples(str(path)))
            if not ok:
                gap = found.setdefault((u.role, str(path)), {"role": u.role, "path": str(path), "tasks": [],
                                                             "why_not": _no_grant(config, u.role, str(path))})
                gap["tasks"].append(t.get("id"))
    return list(found.values())


def _candidate_doc(project: Project, role: str, change_id: str | None, candidate: str, target: Path) -> Decision:
    """起草候选需求文档的会话：没有变更，只写这一个候选的两份文件。别的候选的、草稿、变更的文件和主检出都不行。"""
    if role != "planner" or change_id:
        return Decision(False, f"只有起草候选需求文档的 planner 带着候选（AIPM_CANDIDATE={candidate}）工作；{role} 不能这样写文件。")
    folder = (project.root / CANDIDATE_WORK / candidate).resolve()
    if target in {folder / name for name in CANDIDATE_DOCS}:
        return Decision(True)
    if _in_temp(target) and not _is_under(target, project.root.resolve()):  # 临时文件不属于项目（项目自己碰巧在临时目录下面的不算）
        return Decision(True)
    return Decision(False, f"你在起草 {candidate} 的需求文档，只能写 {folder}/intent.md 和 trace.yaml（templates/ 里的模板只读）。"
                           "主检出的代码和文档只读；别的候选、草稿和变更的文件都不归你。写好后运行 aipm candidate draft "
                           f"{candidate} --lane <通道> --reason <理由> 交给引擎。")


def _survey(project: Project, target: Path) -> Decision:
    """项目初始化的会话：主检出只读，只写工作目录里的 proposal.json。引擎核对、真的运行之后才写 aipm.yaml。"""
    proposal = project.root.resolve() / ONBOARD_WORK / "proposal.json"
    if target == proposal or (_in_temp(target) and not _is_under(target, project.root.resolve())):
        return Decision(True)
    return Decision(False, f"你在了解这个项目，只能写 {proposal}（临时文件写到系统临时目录）。主检出只读，aipm.yaml 由引擎在核对之后写。")


def _draft_doc(project: Project, role: str, change_id: str | None, draft: str, target: Path) -> Decision:
    """讨论人的草稿的会话（02-engine.md 第 30 节）：没有变更，只写这份草稿的 intent.md、trace.yaml。
    draft.yaml（标题、建议的通道、交给引擎的记录）由人改；别的草稿、候选、变更的文件和主检出都不行。"""
    if role != "planner" or change_id or not DRAFT_ID.match(draft or ""):
        return Decision(False, f"只有讨论草稿的 planner 带着草稿（AIPM_DRAFT）工作；{role} 不能这样写文件。")
    folder = (project.root / DRAFTS / draft).resolve()
    if target in {folder / name for name in CANDIDATE_DOCS}:
        return Decision(True)
    if _in_temp(target) and not _is_under(target, project.root.resolve()):
        return Decision(True)
    return Decision(False, f"你在和人讨论草稿 {draft}，只能写 {folder}/intent.md 和 trace.yaml。draft.yaml（标题、建议的通道）由人改，"
                           "你的建议直接告诉人。主检出的代码和文档只读；别的草稿、候选和变更的文件都不归你。")


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _in_temp(path: Path) -> bool:
    roots = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
    return any(_is_under(path, r) for r in roots)


CANDIDATE_WORK = ".aipm/candidates"  # 起草候选需求文档的目录，相对主检出（和 reqdoc.CANDIDATE_WORK 一样）
CANDIDATE_DOCS = ("intent.md", "trace.yaml")
DRAFTS = ".aipm/drafts"  # 人的草稿，相对主检出（和 reqdoc.DRAFTS 一样）
DRAFT_ID = re.compile(r"^D-\d{4,}$")
DISCUSSION_ROLES = {"plan": "planner", "design": "designer", "architect": "architect"}  # 讨论用的阶段的角色（和 discuss.STAGE_ROLE 一样）


def read_only_discussion(project: Project, change_id: str | None, discussion: bool | None) -> bool:
    """这是一次只读的讨论：讨论开着，而变更不在 plan、design、architect（develop、deploy 暂停时的讨论，02-engine.md 30.5）。
    会话能读、能运行只读的命令，任何写入都拒绝（临时目录除外）。读不到变更的状态时按只读算。"""
    if not discussion or not change_id:
        return False
    try:
        return project.change(change_id).status["stage"] not in DISCUSSION_ROLES
    except Exception:  # noqa: BLE001  状态读不了：取更严的一边
        return True


def _stage_discussion(status: dict, role: str) -> bool:
    """讨论里这个阶段的角色能不能改这个阶段的文档（唯一放开的一处，第 30 节）：plan、design、architect 等审批，或暂停着
    （交给人处理的暂停；人主动暂缓、因为费用上限暂停的不算），而且不在“已签名、等重新审查”中。"""
    from . import handoff  # 避免循环导入
    if DISCUSSION_ROLES.get(status["stage"]) != role or (status.get("rereview") or {}).get("state") == "waiting":
        return False
    if status["state"] == "awaiting_approval":
        return True
    return status["state"] == "blocked" and not handoff.suspended(status) and not handoff.paused_by(status, handoff.COST)


def decide(project: Project, work_root: Path, role: str | None, change_id: str | None,
           task_id: str | None, target: Path, unit: str | None = None, candidate: str | None = None,
           draft: str | None = None, discussion: bool | None = None) -> Decision:
    """project.root 是主检出（状态和配置的来源），work_root 是 agent 所在的工作区：变更的工作区、单元的工作区或仲裁材料目录。
    unit：develop 的会话属于哪个工作单元（AIPM_UNIT），没有时按旧写法就是角色。
    candidate：起草候选需求文档的 planner（AIPM_CANDIDATE）：只能写这个候选的起草目录里的 intent.md、trace.yaml（第 28 节）。
    draft：讨论人的草稿的 planner（AIPM_DRAFT）：只能写这份草稿的 intent.md、trace.yaml（第 30 节）。
    discussion：讨论的会话（第 30 节）。None 不是讨论；False 讨论已经结束或过期，一律拒绝；True 讨论开着：
    只多一处放开——plan、design、architect 这个阶段的角色可以改等审批（awaiting_approval）或暂停着（blocked，不是暂缓）
    的文档，已签名、在等重新审查时仍不行。别的规则一条不少。develop、deploy 暂停时的讨论只读：除了临时目录，什么都不能写。"""
    if not role:
        return Decision(True)  # 不是引擎启动的 agent 会话，不归这里管
    if discussion is False:
        return Decision(False, "这次讨论已经结束或过期了，讨论的会话不能再写文件。人要接着讨论就重新打开。")

    if role == SURVEYOR:  # 在看 roles 之前：旧项目的 aipm.yaml 里没有这个角色，也不能靠配置放宽
        return _survey(project, (target if target.is_absolute() else work_root / target).resolve())

    config = project.config
    paths_cfg = config.get("paths") or {}
    roles = config.get("roles") or {}
    if role not in roles:
        return Decision(False, f"aipm.yaml 里没有角色 {role}。")

    state_root = project.root.resolve()
    work_root = work_root.resolve()
    target = (target if target.is_absolute() else work_root / target).resolve()
    in_worktree = work_root != state_root

    # 0. 引擎状态（状态分支的工作区）：引擎拥有，不看配置，对所有角色都不能写
    if _is_under(target, project.state_root.resolve()):
        return Decision(False, f"{target} 是引擎状态（状态分支的工作区 {STATE_DIR}/），只由引擎写。"
                               "任务状态用 aipm task start / done，变更请求用 aipm cr，信号和候选用 aipm signal / aipm candidate。")

    if candidate:
        return _candidate_doc(project, role, change_id, candidate, target)
    if draft:
        return _draft_doc(project, role, change_id, draft, target)
    if read_only_discussion(project, change_id, discussion):
        # 先看项目的地盘（主检出、变更的工作区、各单元的工作区），再看临时目录：项目本身可能就放在临时目录下面
        if any(_is_under(target, r) for r in (work_root, state_root, project.worktrees_root.resolve())) or not _in_temp(target):
            return Decision(False, f"这次讨论只读（{change_id} 在 {project.change(change_id).status['stage']} 阶段暂停着，"
                                   f"02-engine.md 30.5）：不能写 {target}。只能读文件、运行只读的命令；临时文件写到系统临时目录。"
                                   "要改什么，告诉人，由人决定恢复、退回还是别的")
        return Decision(True)

    if _is_under(target, work_root):
        rel, area = target.relative_to(work_root).as_posix(), "work"
    elif _is_under(target, state_root):
        rel, area = target.relative_to(state_root).as_posix(), "state"
    elif _in_temp(target):
        return Decision(True)  # 临时文件不属于项目
    else:
        return Decision(False, f"{target} 在项目目录之外。临时文件请写到系统临时目录。")

    # 1. 对所有角色都禁止的路径。旧版本放引擎状态的位置也一样：第一次建立状态目录时会从那里导入，不能让 agent 先写进去。
    # engine_state、change_requests 是旧配置里的名字，配置了就照样拦，旧配置的项目不会因为升级放开权限
    if matches(rel, ["changes/*/status.yaml"] + named(config, "engine_state")):
        return Decision(False, f"{rel} 只由引擎写（引擎状态在 {STATE_DIR}/）。更新任务状态请用 aipm task start / aipm task done。")
    if matches(rel, ["changes/*/change-requests/**"] + named(config, "change_requests")):
        return Decision(False, "变更请求文件只由引擎写。提出用 aipm cr new，仲裁用 aipm cr arbitrate，"
                               "裁决用 aipm cr resolve，落实用 aipm cr apply。")
    if matches(rel, [".claude/settings.json", ".claude/settings.local.json", ".mcp.json"]):
        # 会话的 hook、权限和 MCP 配置：能改它们，前面的规则就都形同虚设。不看配置，放不开
        return Decision(False, f"{rel} 是 agent 会话的权限和 hook 配置，对所有 agent 只读。需要修改请交给人处理。")
    if matches(rel, ["signals/**", "candidates/**"]):
        return Decision(False, "信号和候选只由引擎写。记录信号用 aipm signal ingest，整理候选用 aipm candidate new / merge。")
    if matches(rel, named(config, "migrations")):
        return Decision(False, f"{rel} 是迁移文件，由工具根据 contracts/schema.sql 生成，不能手写或修改。")
    if matches(rel, expand(config.get("always_deny"), paths_cfg)):
        return Decision(False, f"{rel} 对所有 agent 只读（权限配置、hook 或 CI 配置）。需要修改请交给人处理。")

    # 2. 只能动自己的变更
    m = re.match(r"changes/([^/]+)/", rel)
    if role not in STAGELESS_ROLES:
        if not change_id:
            return Decision(False, "没有设置 AIPM_CHANGE，无法判断你在处理哪个变更。")
        if m and m.group(1) != change_id:
            return Decision(False, f"你在处理 {change_id}，不能修改 {m.group(1)} 的文件。")

    # 3. 阶段和状态
    change = None
    if role not in STAGELESS_ROLES:
        change = project.change(change_id)
        status = change.status
        expected = ROLE_STAGE.get(role)
        if role == "architect" and status["stage"] == "develop":
            # 只有在落实已采纳的变更请求时，architect 才能在 develop 阶段改上游文档，在变更的工作区里改
            from . import cr  # 避免循环导入
            level = cr.accepted_level(change)
            kind = cr.classify(change, rel)
            if level == 0:
                return Decision(False, f"{change_id} 在 develop 阶段，没有已采纳、待落实的变更请求，上游文档不能修改。")
            if kind not in ("tech-plan", "contract") or cr.RANK[cr.TARGET_LEVEL[kind]] > level:
                return Decision(False, f"已采纳的变更请求最高是 L{level}，不能修改 {rel}。")
            if in_worktree and area == "state":
                return Decision(False, f"{rel} 在主检出里。请在变更的工作区 {work_root} 里修改。")
            return Decision(True)
        if expected and status["stage"] != expected:
            return Decision(False, f"{change_id} 当前在 {status['stage']} 阶段，{role} 只在 {expected} 阶段工作。")
        talking = bool(discussion) and _stage_discussion(status, role)
        if status["state"] != "in_progress" and not talking:
            return Decision(False, f"{change_id} 当前状态是 {status['state']}，文档已冻结，不能修改。")

    allowed = expand(roles[role].get("write"), paths_cfg)

    # 4. 在 worktree 里工作的角色只能写自己的工作区
    if in_worktree and area == "state":
        return Decision(False, f"{rel} 在主检出里。请在你的工作区 {work_root} 里修改。")

    # 5. 契约只有 architect 能改（审查报告 G2）：每种契约的文件都在 paths.contracts 里（repo.with_contract_files），
    # 哪怕它落在别的角色的可写范围里（例如实现目录里的 .proto、SDK 的接口声明），也不放开，不看配置
    if matches(rel, named(config, "contracts")) and role != "architect":
        if ROLE_STAGE.get(role) == "develop":
            return Decision(False, f"{rel} 是契约，在 develop 阶段只读。认为它有问题，请提变更请求："
                                   f"aipm cr new --target contract --task <被阻塞的任务> --touches {rel} --claim ... --evidence '出处::原文' --proposed ...")
        return Decision(False, f"{rel} 是契约，只由 architect 在 architect 阶段修改。")

    # 6. 角色的可写范围。测试目录在源码目录里时，dev 的范围也不包括测试
    if not matches(rel, allowed) or (role == "dev" and is_test(config, rel)):
        upstream = matches(rel, named(config, "contracts")) or matches(rel, named(config, "upstream_docs"))
        # 变更请求是 develop 阶段的机制；更早的阶段只是各写各的文档
        if upstream and ROLE_STAGE.get(role) == "develop":
            hint = (f"{rel} 在当前阶段对 {role} 只读。认为它有问题，请提变更请求："
                    f"aipm cr new --target <tech-plan|contract|spec|intent> --task <被阻塞的任务> "
                    f"--touches {rel} --claim ... --evidence '出处::原文' --proposed ...")
        elif role == "dev" and is_test(config, rel):
            hint = (f"dev 不能修改测试（{rel}）。认为测试本身有错，请提 target: test 的变更请求："
                    f"aipm cr new --target test --test <测试 ID> --task <被阻塞的任务> "
                    f"--claim ... --evidence '出处::原文' --proposed ...，证据要引用 spec 或契约的具体条款。")
        elif role in ("test", "e2e") and is_source(config, rel):
            hint = f"{role} 不能修改实现代码（{rel}）。测试只依据 spec 和契约编写。"
        else:
            hint = f"{role} 不能写 {rel}。可写范围：{', '.join(allowed) or '无'}。"
            if role in TASK_ROLES and any(g["role"] == role and g["path"] == rel and g["why_not"] is None for g in scope_gaps(config, change.trace)):
                hint += (f"方案把它分给了你，但项目的权限没有放开，变更请求解决不了。运行 aipm escalate 交给人，问题里写明文件 {rel} 和为什么要改：人可以直接允许。")
        return Decision(False, hint)

    # 7. 开发角色还要落在自己单元的任务的文件范围内
    if role in TASK_ROLES:
        scopes = task_scopes(change.trace or {}, role, task_id, unit)
        who = unit or role
        if scopes is None:
            return Decision(False, f"任务 {task_id} 不存在，或不是 {who} 的任务（只能做自己单元的任务）。" if task_id else
                                   f"{rel} 不在任何任务的文件范围内：追溯链里没有角色是 {role} 的工作单元 {who}，它没有任务，也就没有可写的范围。")
        if not matches(rel, scopes):
            which = f"任务 {task_id}" if task_id else f"单元 {who} 的全部任务"
            return Decision(False, f"{rel} 不在{which}的文件范围内（{', '.join(scopes) or '无'}）。"
                                   f"范围不够用，请提 target: tech-plan 的变更请求（aipm cr new --target tech-plan ...）。")
    return Decision(True)
