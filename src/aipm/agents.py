"""调度器：根据仓库状态决定现在该启动哪个角色，并启动它。

分两部分：
- plan()：只读状态，按固定的对应关系得出要做的事。确定性的，不用模型。
- launch()：用配置的命令起一个无头的 agent 会话，带锁、时限和无进展检测。

调度器自己也会做几件确定性的事（建工作区、合并、提交出阶段），不需要 agent。
规则见 docs/design/02-engine.md 第 11 节。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import cr as crs
from . import develop, gates, maintain, md
from .repo import AipmError, Change, Project, git, now, resource_root

STATE_DIR = ".aipm/agents"
GATED_STAGES = ("plan", "design", "architect", "deploy")  # 这些阶段把未通过的闸门写进任务说明


@dataclass
class Job:
    key: str                      # 同一件事的稳定标识，用于加锁和统计无进展次数
    kind: str                     # agent：启动一个会话；engine：调度器自己执行的确定性动作
    role: str | None
    change_id: str | None
    cwd: Path
    reason: str                   # 为什么现在要做这件事
    details: list[str] = field(default_factory=list)
    action: str | None = None     # engine 动作：start | merge_submit
    task: str | None = None

    def as_dict(self) -> dict:
        return {"key": self.key, "kind": self.kind, "role": self.role, "change_id": self.change_id,
                "cwd": str(self.cwd), "reason": self.reason, "details": self.details, "action": self.action}


@dataclass
class Waiting:
    """不由调度器推进的情况：等人，或等外部事件。"""
    change_id: str | None
    reason: str


# ---------- 判定：现在该做什么 ----------

def _review_state(change: Change) -> tuple[str, list[str]]:
    text = change.read("tech-plan.md") or ""
    section = md.find_section(md.sections(md.split_front_matter(text)[1]), "审查结论") or ""
    blockers = [r[2] for r in md.table_rows(section) if len(r) >= 4 and r[2] and "阻断" in r[1] and r[3] != "已解决"]
    return md.fields(section).get("审查状态") or "未开始", blockers


def _gate_failures(change: Change, stage: str) -> list[str]:
    out = []
    for r in gates.run(change, stage):
        if r.status == "fail":
            out += [f"{r.id} {r.title}：{m}" for m in r.messages]
    return out


def plan_change(project: Project, change: Change) -> tuple[list[Job], list[Waiting]]:
    status = change.status
    cid, stage, state, root = change.id, status["stage"], status["state"], project.root
    if state in ("done", "cancelled"):
        return [], []
    if state == "awaiting_approval":
        return [], [Waiting(cid, f"等人审批 {stage} 阶段（aipm approve / aipm reject）")]
    if state == "awaiting_evaluation":
        return [], [Waiting(cid, "等人评估不可度量的成功标准（aipm outcome show）")]
    if state == "blocked":
        return [], [Waiting(cid, f"已暂停，等人处理：{status['blocked_reason']}")]

    def agent(role: str, reason: str, code: str, cwd: Path = root, details: list[str] | None = None) -> Job:
        return Job(f"{cid}:{role}:{code}", "agent", role, cid, cwd, reason, details or [])

    if stage == "plan":
        if status["origin"]["type"] == "human":
            return [], [Waiting(cid, "plan 阶段需要和提需求的人对话，不自动启动")]
        return [agent("planner", "根据来源信号和候选起草 intent", "draft", details=_gate_failures(change, stage))], []
    if stage == "design":
        return [agent("designer", "根据 intent 编写 spec", "draft", details=_gate_failures(change, stage))], []
    if stage == "architect":
        review, blockers = _review_state(change)
        if review == "待审查":
            return [agent("reviewer", "审查技术方案", "review")], []
        details = [f"未解决的阻断意见：{b}" for b in blockers] + _gate_failures(change, stage)
        reason = "根据审查意见和闸门结果修改技术方案" if review == "已完成" else "编写技术方案、契约和追溯链"
        return [agent("architect", reason, "draft", details=details)], []
    if stage == "deploy":
        return [agent("releaser", "编写发布方案和发布、回滚脚本", "plan", details=_gate_failures(change, stage))], []
    if stage == "maintain":
        return [], [Waiting(cid, "线上观察中，由 aipm monitor run 定时检查")]
    if stage != "develop":
        return [], []

    # ---- develop ----
    tasks = (change.trace or {}).get("tasks") or []
    if not tasks:
        return [agent("architect", "这是引擎自动发起的紧急修复，需要先划定范围（aipm hotfix scope）", "scope",
                      details=[f"来源：{', '.join(status['origin']['refs'])}"])], []
    jobs: list[Job] = []
    waiting: list[Waiting] = []
    requests = [c for c in crs.all_crs(change) if c["status"] in crs.UNRESOLVED]
    for c in requests:
        line = f"{c['id']}（{c['level']}）：{c['claim']}"
        if c["status"] == "accepted" and c["level"] in ("L1", "L2"):
            jobs.append(agent("architect", f"落实已采纳的变更请求 {c['id']}", f"apply-{c['id']}", details=[line, f"建议：{c['proposed_change']}"]))
        elif c["status"] == "accepted" and c["level"] == "dispute":
            pass  # 测试错：写测试的任务已重新打开，由下面的任务分派处理
        elif c["requires_human"]:
            waiting.append(Waiting(cid, f"变更请求 {c['id']} 等人裁决"))
        elif c["level"] == "dispute":
            jobs.append(Job(f"{cid}:arbiter:{c['id']}", "agent", "arbiter", cid, root / ".aipm" / "arbitration" / cid / c["id"],
                            f"仲裁测试争议 {c['id']}", [line], action="brief", task=c["id"]))
        else:
            jobs.append(agent("reviewer", f"裁决变更请求 {c['id']}", f"resolve-{c['id']}", details=[line, f"建议：{c['proposed_change']}"]))

    missing = [r for r in develop.roles_with_tasks(change) if not develop.wt_path(change, r).exists()]
    if missing:
        return [Job(f"{cid}:engine:start", "engine", None, cid, root, "为各角色创建工作区", action="start")] + jobs, waiting

    by_id = {t["id"]: t for t in tasks}
    for role in develop.roles_with_tasks(change):
        open_tasks = [t for t, s in status["tasks"].items() if by_id.get(t, {}).get("role") == role and s["status"] in ("pending", "in_progress")]
        if open_tasks:
            details = [f"{t}：允许修改 {', '.join(by_id[t]['scope'])}" for t in sorted(open_tasks)]
            jobs.append(agent(role, f"完成任务 {', '.join(sorted(open_tasks))}", "tasks", cwd=develop.wt_path(change, role), details=details))
    all_done = all(s["status"] == "done" for s in status["tasks"].values())
    if all_done and not requests:
        jobs.append(Job(f"{cid}:engine:merge", "engine", None, cid, root, "全部任务完成：合并各角色的产出并提交出阶段", action="merge_submit"))
    return jobs, waiting


def plan(project: Project, only_change: str | None = None, only_role: str | None = None) -> tuple[list[Job], list[Waiting]]:
    jobs: list[Job] = []
    waiting: list[Waiting] = []
    for change_id in project.change_ids():
        if only_change in (None, change_id):
            j, w = plan_change(project, project.change(change_id))
            jobs, waiting = jobs + j, waiting + w
    # 事故和提醒是给人看的，不交给 triager 整理成候选
    fresh = [s for s in maintain.signals(project) if s["status"] == "new" and s["type"] not in ("incident", "reminder")]
    if fresh and only_change is None:
        jobs.append(Job("project:triager:signals", "agent", "triager", None, project.root, "整理未处理的信号",
                        [f"{s['id']}（{s['type']}）：{s['summary']}" for s in fresh]))
    for s in (s for s in maintain.signals(project) if s["status"] == "new" and s["type"] == "incident"):
        waiting.append(Waiting(s["change"], f"事故信号 {s['id']} 未处理：先回滚，回滚解决不了再开 hotfix"))
    for s in (s for s in maintain.signals(project) if s["status"] == "new" and s["type"] == "reminder"):
        waiting.append(Waiting(s["change"], f"提醒 {s['id']}：{s['summary']}（处理后用 aipm signal dismiss 关闭）"))
    if only_role:
        jobs = [j for j in jobs if j.role == only_role]
    return jobs, waiting


# ---------- 启动 ----------

def settings(project: Project) -> dict:
    return project.config.get("agents") or {}


def _state_file(project: Project) -> Path:
    return project.root / STATE_DIR / "state.json"


def load_state(project: Project) -> dict:
    path = _state_file(project)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def save_state(project: Project, state: dict) -> None:
    path = _state_file(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def forget(project: Project, change_id: str) -> None:
    """人解除暂停后，这个变更的无进展计数清零。"""
    state = {k: v for k, v in load_state(project).items() if not k.startswith(change_id + ":")}
    save_state(project, state)


def prompt_for(project: Project, job: Job) -> str:
    """角色的提示词加上这一次的任务说明。项目的 prompts/ 优先，没有就用引擎自带的。"""
    local = project.root / "prompts" / f"{job.role}.md"
    base = local if local.is_file() else resource_root() / "templates" / "prompts" / f"{job.role}.md"
    if not base.is_file():
        raise AipmError(f"没有角色 {job.role} 的提示词（{local}）。")
    lines = [base.read_text(encoding="utf-8").rstrip(), "", "## 这一次的任务", ""]
    if job.change_id:
        status = project.change(job.change_id).status
        lines.append(f"变更：{job.change_id}《{status['title']}》，通道 {status['lane']}，阶段 {status['stage']}。")
    lines += [f"要做的事：{job.reason}。", ""]
    if job.details:
        lines += ["相关信息：", *[f"- {d}" for d in job.details], ""]
    lines.append(f"工作目录：{job.cwd}")
    return "\n".join(lines) + "\n"


def fingerprint(project: Project, job: Job) -> str:
    """这件事相关的仓库内容的指纹。会话前后指纹不变，说明这次会话没有任何进展。"""
    digest = hashlib.sha256()
    roots = [project.root / "signals", project.root / "candidates", project.root / "contracts", project.root / "scripts"]
    if job.change_id:
        roots.append(project.root / "changes" / job.change_id)
    for base in roots:
        for path in sorted(p for p in base.rglob("*") if p.is_file()) if base.is_dir() else []:
            digest.update(str(path.relative_to(project.root)).encode() + b"\0" + path.read_bytes() + b"\0")
    for where in {project.root, job.cwd}:
        if where.is_dir():
            digest.update((git(where, "rev-parse", "HEAD") or "").encode() + b"\0")
            digest.update((git(where, "status", "--porcelain") or "").encode() + b"\0")
    return digest.hexdigest()


def launch(project: Project, job: Job) -> dict:
    """启动一个 agent 会话并等它结束。同一件事已经有会话在跑时跳过。"""
    conf = settings(project)
    command = conf.get("command")
    if not command:
        raise AipmError("aipm.yaml 没有配置 agents.command（用来启动 agent 会话的命令）。")
    base = project.root / STATE_DIR
    slug = job.key.replace(":", "_")
    for d in ("locks", "prompts", "logs"):
        (base / d).mkdir(parents=True, exist_ok=True)
    with (base / "locks" / f"{slug}.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"key": job.key, "skipped": "已有会话在处理这件事"}
        if job.action == "brief":  # 仲裁：先准备只含规格和测试的材料目录
            crs.brief(project.change(job.change_id), job.task)
        prompt = prompt_for(project, job)
        prompt_file = base / "prompts" / f"{slug}.md"
        prompt_file.write_text(prompt, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("AIPM_TASK", "AIPM_CHANGE")}
        env.update(AIPM_ROLE=job.role, AIPM_STATE_ROOT=str(project.root), AIPM_PROMPT_FILE=str(prompt_file), AIPM_PROMPT=prompt)
        if job.change_id:
            env["AIPM_CHANGE"] = job.change_id
        minutes = conf.get("max_minutes", 30)
        before = fingerprint(project, job)
        started = now()
        try:
            r = subprocess.run(command, shell=True, cwd=job.cwd, env=env, capture_output=True, text=True, timeout=minutes * 60)
            code, output = r.returncode, r.stdout + r.stderr
        except subprocess.TimeoutExpired as e:
            code, output = None, f"{e.stdout or ''}{e.stderr or ''}\n会话超过 {minutes} 分钟，已终止。"
        log = base / "logs" / f"{slug}-{started.replace(':', '')}.log"
        log.write_text(output if isinstance(output, str) else str(output), encoding="utf-8")
        progressed = fingerprint(project, job) != before
    return {"key": job.key, "role": job.role, "change_id": job.change_id, "exit": code, "timed_out": code is None,
            "ok": code == 0, "progressed": progressed, "log": str(log), "started_at": started}


def record(project: Project, job: Job, result: dict) -> tuple[int, bool]:
    """统计连续无进展的次数。返回 (次数, 是否达到上限)。失败和超时即使改了东西也算一次。"""
    limit = settings(project).get("max_no_progress", 2)
    with maintain.project_lock(project):
        state = load_state(project)
        entry = state.setdefault(job.key, {"runs": 0, "no_progress": 0})
        entry["runs"] += 1
        entry["no_progress"] = 0 if (result["ok"] and result["progressed"]) else entry["no_progress"] + 1
        entry["last"] = {k: result[k] for k in ("exit", "timed_out", "progressed", "log", "started_at")}
        save_state(project, state)
    return entry["no_progress"], entry["no_progress"] >= limit


def stall(project: Project, job: Job, count: int) -> str:
    """同一件事连续几次没有进展：停下来交给人，不再反复启动。"""
    why = f"连续 {count} 次没有进展：{job.role or '引擎'}（{job.reason}）"
    if job.change_id:
        with project.change(job.change_id).locked_status() as status:
            if status["state"] == "in_progress":
                status["state"], status["blocked_reason"] = "blocked", why
    sig = maintain.ingest(project, type="reminder", source="engine", change=job.change_id, severity="high",
                          summary=f"{job.change_id or '项目'}：{why}。看日志后用 aipm resume 继续，或 aipm regress / aipm cancel")
    return sig["id"]
