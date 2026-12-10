"""aipm 命令行入口。

M1：init / new / status / check / submit / approve / reject
M2：guard write / develop start / develop merge / task start / task done
调度器：dispatch
项目初始化：onboard start / show（03-workbench.md 9.15）
讨论：discuss（人和当前阶段的角色讨论变更、草稿、需求候选，02-engine.md 第 30 节）
发布方案：deploy run / rollback run / hotfix scope；人工评估：outcome show / outcome set
M6：signal ingest / list / dismiss，candidate new / list / show / brief / merge / approve / reject，monitor run
M5：deploy 阶段的闸门和发布确认，deploy ready，contract diff，eval run
M4：lane verify / lane set，new 支持 hotfix 和 minor 通道
M3：cr new / list / show / brief / arbitrate / resolve / apply，test result，develop sync，regress / resume / cancel
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

import contextlib
import copy
import errno
import fcntl
import hashlib
import io
import re
from datetime import timezone

from concurrent.futures import ThreadPoolExecutor

from . import agents, checks, contracts, evals, flaky, forge, handoff, health, history, incident, maintain, owners, policy, release, remote, steps, workspace
from . import state as store
from . import cr as crs
from . import broker, configedit, develop, discuss, docs, gates, guard, inbox, isolation, lanes, md, metrics, onboard, permissions, quality, questions, reqdoc, rereview, review, signing, units
from .repo import (ENGINE_COMMIT, STAGES, AipmError, Change, Project, dump_yaml, find_project_root, find_work_root, git, git_run,
                   load_yaml, now, resource_root, sha256)

IMPLEMENTED_STAGES = ("plan", "design", "architect", "develop", "deploy")
# 退出码（docs/design/02-engine.md 25.6）。定时任务和 CI 据此告警：
EXIT_OK = 0         # 做完了
EXIT_NO = 1         # 做完了，结果是否定的（闸门没过、服务不可用、有事故、还不能发布……，各命令写明）
EXIT_ERROR = 2      # 命令出错，没做完（参数不对、找不到项目、引擎状态写不了、git 判定不了而中止……）
EXIT_UNPUSHED = 4   # 加在 0、1 上：做完了，状态和代码已在本地提交，但没推到远端（之后的命令会补推）。4 = 做完了没推上去，5 = 结果否定、没推上去
MARK = {"pass": "通过", "fail": "失败", "skip": "跳过"}


# ---------- 输出 ----------

def emit(args, data: dict, text: str) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else text)


def render_results(results: list[gates.Result]) -> str:
    lines = []
    for r in results:
        lines.append(f"[{MARK[r.status]}] {r.id} {r.title}")
        lines += [f"         {m}" for m in r.messages]
    return "\n".join(lines)


# ---------- 状态推进 ----------

def _from_template(name: str, project: Project | None = None) -> str:
    """变更文档的模板：aipm.yaml 的 docs.templates 指定的那一套（内置中文、内置英文或项目自己的，审查报告 G7）。"""
    return docs.template(project, name)


def _enter_stage(change: Change, status: dict, stage: str) -> list[str]:
    """进入新阶段时的准备工作。返回给用户看的说明。"""
    notes = []
    title = status["title"]
    if stage == "design" and not change.path("spec.md").exists():
        text = docs.fill_title(_from_template("spec.md", change.project), title)
        text = md.set_front_matter(text, "change_id", change.id)
        text = md.set_front_matter(text, "intent_sha256", sha256(change.path("intent.md")))
        change.path("spec.md").write_text(text, encoding="utf-8")
        notes.append("已创建 spec.md")
    if stage == "architect" and not change.path("tech-plan.md").exists():
        text = docs.fill_title(_from_template("tech-plan.md", change.project), title)
        text = md.set_front_matter(text, "change_id", change.id)
        if change.path("spec.md").is_file():
            text = md.set_front_matter(text, "spec_sha256", sha256(change.path("spec.md")))
        change.path("tech-plan.md").write_text(text, encoding="utf-8")
        notes.append("已创建 tech-plan.md")
    if stage == "deploy" and not release.plan_path(change).exists():
        text = _from_template(release.PLAN, change.project).replace("change_id: CHG-0000", f"change_id: {change.id}")
        release.plan_path(change).write_text(text, encoding="utf-8")
        notes.append(f"已创建 {release.PLAN}：由 releaser 填写发布和回滚方案")
    if stage == "develop":
        dirty = develop.dirty_files(change)
        if dirty:
            shown = "、".join(dirty[:8]) + (f" 等 {len(dirty)} 个文件" if len(dirty) > 8 else "")
            raise AipmError("进入 develop 前，上游文档和契约必须已提交：三个开发工作区都从变更工作区的这个提交检出，"
                            f"未提交的内容它们看不到。\n  在 {change.workspace} 里未提交：{shown}")
        previous = status.get("baseline_commit")
        status["baseline_commit"] = git(change.workspace, "rev-parse", "HEAD") if change.project.uses_git else None
        # 起点（“没有这次变更的代码”）：第一次进入 develop 时记下，退回再进入时不变（02-engine.md 第 6 节“起点和基准”）。
        # 没有这个字段、又进入过 develop 的旧状态文件，取上一轮的 baseline_commit：那时还没有上一轮的实现
        if not status.get("origin_commit"):
            status["origin_commit"] = previous or status["baseline_commit"]
        moved = workspace.follow_trunk(change, status)  # 退回期间合进来的主干（引擎跟上的，或人解决冲突时自己合并的）
        if moved:
            notes.append(moved)
        status.pop("rework", None)
        status.pop("merged", None)
        status.pop("merges", None)
        trace = change.trace or {}
        # 因变更请求退回后重新进入时，保留没有被作废的任务和测试的状态
        old_tasks, old_tests = status["tasks"], status["tests"]
        status["tasks"] = {t["id"]: old_tasks.get(t["id"], {"status": "pending", "blocked_by": None})
                           for t in trace.get("tasks") or []}
        status["tests"] = {t["id"]: old_tests.get(t["id"], {"status": "pending", "fix_attempts": 0, "disputes": 0})
                           for t in trace.get("tests") or []}
        notes += crs.on_reenter_develop(change, status)
        notes.append(f"已登记 {len(status['tasks'])} 个任务、{len(status['tests'])} 个测试")
        if status["baseline_commit"] is None:
            notes.append("当前目录不是 git 仓库或没有提交，baseline_commit 为空，无法使用 aipm develop")
        else:
            notes.append("下一步：aipm develop start（已有工作区时运行 aipm develop sync）")
    return notes


def _advance(change: Change, status: dict) -> list[str]:
    status.pop("rework", None)  # 返工只是 develop 阶段内的事
    if status["stage"] == "deploy":
        # 确认发布不等于已发布：发布命令成功、发布后检查通过之后（_mark_released）才离开 deploy
        status["state"] = "awaiting_release"
        return ["发布已确认，等发布命令执行：CI 的发布作业用 aipm deploy ready 核对后运行 aipm deploy run"
                "（按策略确认的由调度器执行）。发布命令成功、发布后检查通过之后才算已发布"]
    stages = change.lane["stages"]
    i = stages.index(status["stage"])
    if i == len(stages) - 1:
        status["state"] = "done"
        return ["已是最后一个阶段，变更完成"]
    status["stage"], status["state"] = stages[i + 1], "in_progress"
    return [f"进入 {stages[i + 1]} 阶段", *_enter_stage(change, status, stages[i + 1])]


def _mark_released(change: Change) -> list[str]:
    """发布命令成功、发布后检查通过：离开 deploy。有 maintain 阶段的进入观察，没有的完成。所有通道一样。"""
    with history.because("发布命令成功、发布后检查通过"), change.locked_status() as status:
        if status["stage"] != "deploy" or status["state"] != "awaiting_release":
            return []
        stages = change.lane["stages"]
        i = stages.index("deploy")
        if i == len(stages) - 1:
            status["state"] = "done"
            notes = ["已发布，变更完成"]
        else:
            status["stage"], status["state"] = stages[i + 1], "in_progress"
            notes = [f"已发布，进入 {stages[i + 1]} 阶段", *_enter_stage(change, status, stages[i + 1])]
        status["approval_reasons"] = []
    return notes


def _require_m1_stage(stage: str) -> None:
    if stage not in IMPLEMENTED_STAGES:
        raise AipmError(f"{stage} 阶段的闸门尚未实现（目前覆盖 {' / '.join(IMPLEMENTED_STAGES)}）。")


def _actor(args) -> str:
    who = args.by or git(Path.cwd(), "config", "user.name") or os.environ.get("USER")
    if not who:
        raise AipmError("无法确定审批人，请用 --by 指定。")
    return who


def _refuse_agents() -> None:
    """agent 会话里直接给出明确的拒绝。这只是提示，不是判断“是不是人”的依据：人的身份只认签名（signing.human）。"""
    role = os.environ.get("AIPM_ROLE")
    if role:
        raise AipmError(f"当前会话的角色是 {role}。这个操作只能由人执行，要用审批人自己的密钥签名。")


def _role_or_human(args, project: Project, action: str, payload: dict) -> tuple[str, dict | None]:
    """角色和人都能做、但人能做得更多的命令：有角色时按角色办；没有角色就是在以人的身份行事，要签名。返回（谁，签名）。"""
    role = os.environ.get("AIPM_ROLE")
    return (role, None) if role else signing.human(project, args, action, payload)


# ---------- 命令 ----------

def init_check(root: Path) -> dict:
    """aipm init --check：只看不改，说明这个目录能不能接入、接入时会怎样（03-workbench.md 第 2 节“接入一个项目”）。
    项目是一个有提交的 Git 仓库的根目录：AI 的工作从主干上的提交切出变更分支（没有提交时 baseline_commit 为空，develop 用不了），
    状态在同一个仓库的状态分支上。主检出里没提交的改动不影响接入（引擎只在变更自己的工作区里判断），只提示。
    aipm init 自己不因为这些拒绝（不在 git 仓库里也能初始化，旧的用法和测试靠它）；客户端照这里的 problems 先说明再动手。"""
    problems, notes = [], []
    info = {"available": shutil.which("git") is not None, "version": None, "repo": False, "toplevel": None, "branch": None,
            "commits": False, "dirty": 0}
    initialized = (root / "aipm.yaml").is_file()
    inside = next((str(p) for p in root.parents if (p / "aipm.yaml").is_file()), None) if not initialized else None
    if not info["available"]:
        problems.append("没有找到 git 命令。先装好 Git（macOS 上在终端运行 xcode-select --install），再来接入。")
    else:
        try:
            info["version"] = git(root, "--version")
            top = git(root, "rev-parse", "--show-toplevel")
            if top:
                info["repo"], info["toplevel"] = True, top
                info["branch"] = git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
                info["commits"] = git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}") is not None
                info["dirty"] = len([x for x in (git(root, "status", "--porcelain") or "").splitlines() if x.strip()])
        except AipmError as e:
            problems.append(f"读不了这个目录的 Git 信息：{e}")
    if info["available"] and not info["repo"] and not problems:
        problems.append("这个目录不是 Git 仓库。AIPM 的项目就是一个 Git 仓库：在这个目录里运行 git init，提交一次（哪怕只有一个 README），再来接入。")
    elif info["repo"] and Path(info["toplevel"]).resolve() != root.resolve():
        problems.append(f"这个目录在 Git 仓库 {info['toplevel']} 里面，不是仓库的根目录。项目是整个仓库：选 {info['toplevel']}。")
    elif info["repo"] and not info["commits"]:
        problems.append("这个仓库还没有提交。AI 从主干上已经提交的内容开始工作，先提交一次（哪怕只有一个 README），再来接入。")
    if inside:
        problems.append(f"这个目录在 AIPM 项目 {inside} 里面。打开那个项目，不要在它里面再接入一个。")
    base = None
    if initialized:
        base = (Project(root).config or {}).get("base_branch")
    elif info["repo"]:
        base = info["branch"] or "main"
    if info["repo"] and info["commits"] and not info["branch"]:
        notes.append("现在没有检出任何分支（detached HEAD）。接入时主干按 main 写，不是的话在项目配置里改成真正的主干。")
    if info["dirty"]:
        notes.append(f"主检出里有 {info['dirty']} 个文件的改动还没有提交。不影响接入；AI 从主干上已经提交的内容开始工作，没提交的改动它看不到。")
    return {"root": str(root), "initialized": initialized, "inside_project": inside, "git": info, "base_branch": base,
            "ok": not problems, "problems": problems, "notes": notes,
            "creates": [] if initialized else ["aipm.yaml", "lanes.yaml", "prompts/", "changes/", "contracts/",
                                               "状态分支 aipm-state（检出在 .aipm/state/）"]}


def cmd_init(args) -> int:
    root = Path.cwd()
    if args.check:
        data = init_check(root)
        lines = [f"{root}：" + ("已经接入了 AIPM" if data["initialized"] else ("可以接入" if data["ok"] else "还不能接入"))]
        lines += [f"  {p}" for p in data["problems"]] + [f"  注意：{n}" for n in data["notes"]]
        if data["base_branch"]:
            lines.append(f"  主干：{data['base_branch']}")
        emit(args, data, "\n".join(lines))
        return EXIT_OK if data["ok"] else EXIT_NO
    created = []
    for name in ("aipm.yaml", "lanes.yaml"):
        if not (root / name).exists():
            shutil.copyfile(resource_root() / "templates" / "config" / name, root / name)
            created.append(name)
    for d in ("changes", "contracts"):
        if not (root / d).exists():
            (root / d).mkdir()
            created.append(d + "/")
    if not (root / "prompts").exists():
        shutil.copytree(resource_root() / "templates" / "prompts", root / "prompts",
                        ignore=shutil.ignore_patterns(f"{permissions.SURVEYOR}.md"))  # 它只用引擎自带的（agents.prompt_for）
        created.append("prompts/")
    git_repo = (root / ".git").exists()
    if "aipm.yaml" in created and git_repo:
        # 已有的仓库，主干不一定叫 main：用现在检出的分支（在主干上运行 init），并说出来。仓库里另有一个 main 也一样：
        # 它可能是早就不用的旧分支，从它切出变更会悄悄丢掉主干上后来的提交（演练里实测过：发布脚本都“不存在”）
        branch = git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
        if branch and branch != "main":
            text = (root / "aipm.yaml").read_text(encoding="utf-8")
            (root / "aipm.yaml").write_text(text.replace("base_branch: main\n", f"base_branch: {branch}\n", 1), encoding="utf-8")
            created.append(f"aipm.yaml 的 base_branch 设为现在检出的分支 {branch}（主干不是它的话，改 base_branch）")
    warnings = _ignored_engine_paths(root) if git_repo else []
    notes = store.ensure(Project(root))  # 建状态分支，让 git 在本机忽略 .aipm/（不改项目的 .gitignore）
    notes += warnings
    text = ("已创建：" + "、".join(created) if created else "项目已初始化，无需改动。") + "".join(f"\n{n}" for n in notes)
    emit(args, {"created": created, "notes": notes}, text)
    return 0


def _ignored_engine_paths(root: Path) -> list[str]:
    """仓库自己的 .gitignore（或全局的忽略规则）会不会把引擎和角色要提交的文件忽略掉。忽略了的话 git add -A 加不进去，
    文档、方案、发布方案就只在一个工作区里，别的工作区、主干、审批核对都看不到。只提示，不改项目的 .gitignore。"""
    probes = ["aipm.yaml", "lanes.yaml", "prompts/dev.md", "changes/CHG-0001/intent.md", "changes/CHG-0001/trace.yaml",
              "changes/CHG-0001/deploy-plan.yaml", "contracts/api.openapi.yaml"]
    r = git_run(root, "check-ignore", "--no-index", "-v", "--", *probes)
    hit = [line for line in r.stdout.splitlines() if line.strip()]
    if not hit:
        return []
    return [f"注意：仓库的忽略规则会忽略引擎要提交的文件（{'；'.join(h.split(chr(9))[-1] + ' ← ' + h.split(chr(9))[0] for h in hit)}）。"
            "这些文件提交不进去，别的工作区和审批核对都看不到它们：改 .gitignore 放开它们（例如加一行 !changes/）"]


def cmd_new(args) -> int:
    if args.draft:
        return _new_from_draft(args)
    if not args.title:
        raise AipmError("aipm new 要有 --title。已经写好需求文档的，用 aipm new --draft <草稿> 交给引擎（aipm draft list 列出草稿）。")
    if args.comment:
        raise AipmError("--comment 只和 --draft 一起用（它是交给引擎时那一次批准的意见）。")
    args.lane, args.origin = args.lane or "feature", args.origin or "human"
    created = _create_change(args)
    emit(args, {"change_id": created["change_id"], "dir": created["dir"], "notes": created["notes"]}, created["text"])
    return 0


# ---------- 交给引擎的需求文档：一次签名建变更、放文档、提交、批准（02-engine.md 第 28 节） ----------

def _doc_signer(project: Project, args, created_from: dict, candidate: str | None):
    """需求阶段那一次批准的签名：除了平常的内容，还签下需求文档从哪里来（created_from）；候选的还签下候选的编号。"""
    def sign(action: str, payload: dict, stage: str) -> tuple[str, dict]:
        extra = {"created_from": created_from, **({"candidate": candidate} if candidate else {})}
        by, signed = signing.human(project, args, action, {**payload, **extra}, stage)
        return by, {**({"signed": signed} if signed else {}), "created_from": created_from}
    return sign


def _partial(change_id: str, step: str, why: str) -> dict:
    """建了变更之后某一步没做完：变更留着（编号已经用掉），说清楚停在哪里、接下来怎么做。"""
    project = Project(find_project_root())
    status = project.change(change_id).status
    stage, state = status["stage"], status["state"]
    if state == "awaiting_approval":
        nxt = [f"aipm approve --change {change_id}", f"aipm reject --change {change_id} --reason \"<理由>\""]
    else:
        nxt = [f"aipm check --change {change_id}（看闸门）", f"aipm submit --change {change_id}", f"aipm approve --change {change_id}",
               f"aipm cancel --change {change_id} --reason \"<理由>\"（不要这个变更了）"]
        if step == "commit":
            nxt.insert(0, f"在 {project.change(change_id).workspace} 里提交 changes/{change_id}/")
    text = {"commit": "提交需求文档", "submit": "提交需求阶段", "approve": "批准需求阶段", "decide": "把候选记为已批准"}[step]
    return {"ok": False, "partial": True, "change_id": change_id, "stage": stage, "state": state, "failed_step": step,
            "reason": f"已经建了 {change_id}（{stage} / {state}），{text}这一步没有做完：{why}", "next": nxt}


def _create_and_approve(project: Project, args, who: str, *, kind: str, source: str, title: str, origin: str, refs: list[str],
                        lane: str, reason: str, intent: str, sc: list, comment: str) -> dict:
    """aipm new --draft 和 aipm candidate approve 共用：建变更，放进需求文档（intent.md、trace.yaml 的成功标准），在变更的工作区里
    提交，提交需求阶段，签名批准。调用方已经核对过文档（P1–P3、待定问题、通道）和签名的权限（signing.preflight）。

    建变更之前出错：什么都没建（抛出 AipmError）。建了之后出错：变更留着，返回 _partial 的结果（ok 是 False，partial 是 True）。"""
    created = _create_change(argparse.Namespace(title=title, origin=origin, ref=refs, lane=lane, reason=reason, by=who,
                                                rollback=None, scope=None, test_path=None))
    cid = created["change_id"]
    change = project.change(cid)
    step = "commit"
    try:
        text, trace = reqdoc.change_docs(intent, sc, cid, title, origin, refs)
        change.path("intent.md").write_text(text, encoding="utf-8")
        dump_yaml(trace, change.path("trace.yaml"))
        created_from = {"kind": kind, "id": source, "trace_sha256": sha256(change.path("trace.yaml"))}
        if project.uses_git:
            rel = f"changes/{cid}"
            r = git_run(change.workspace, "add", "--", rel)
            if r.returncode == 0:
                r = git_run(change.workspace, *ENGINE_COMMIT, "commit", "-q", "--no-verify", "-m",
                            f"aipm: {who} 交给引擎的需求文档（{'草稿' if kind == 'draft' else '候选'} {source}）", "--", rel)
            if r.returncode != 0:
                return _partial(cid, step, (r.stderr or r.stdout).strip()[:300])
        step = "submit"
        code, data, out = _submit(change)
        status = change.status
        if code != 0 or (status["stage"], status["state"]) != ("plan", "awaiting_approval"):
            failed = [f"{c['id']} {'；'.join(c.get('messages') or [])}" for c in data.get("checks") or [] if c.get("status") == "fail"]
            return _partial(cid, step, "需求阶段的闸门没有通过：" + ("；".join(failed) or out)[:600] if code != 0
                            else f"提交之后是 {status['stage']} / {status['state']}，不在等需求阶段的批准")
        step = "approve"
        code, data, out = _approve(change, status, argparse.Namespace(comment=comment, by=getattr(args, "by", None),
                                                                      key=getattr(args, "key", None), json=False),
                                   _doc_signer(project, args, created_from, source if kind == "candidate" else None))
        if code != 0:
            failed = [f"{c['id']} {'；'.join(c.get('messages') or [])}" for c in data.get("checks") or [] if c.get("status") == "fail"]
            return _partial(cid, step, "批准时重新运行的闸门没有通过：" + "；".join(failed)[:600])
    except AipmError as e:
        return _partial(cid, step, str(e))
    status = change.status
    by = next((a["by"] for a in reversed(status["approvals"]) if a.get("stage") == "plan"), who)
    return {"ok": True, "change_id": cid, "stage": status["stage"], "state": status["state"], "lane": status["lane"],
            "approved_by": by, "created_from": created_from, "notes": data.get("notes") or [], "dir": created["dir"],
            "workspace": created["workspace"]}


def _check_text(problems: list[str]) -> str:
    return "\n  ".join(problems)


def _new_from_draft(args) -> int:
    """aipm new --draft <草稿>：把本机的一份草稿交给引擎（人，要签名）。草稿核对不过、签名不行时什么都不建。"""
    _refuse_agents()
    project = Project(find_project_root())
    extra = [flag for flag, value in (("--title", args.title), ("--origin", args.origin), ("--ref", args.ref), ("--rollback", args.rollback),
                                       ("--scope", args.scope), ("--test-path", args.test_path)) if value]
    if extra:
        raise AipmError(f"--draft 不能和 {'、'.join(extra)} 一起用：标题、来源取自草稿（来源是人），草稿只能建从需求阶段开始的变更。什么都没有建")
    discuss.refuse_if_open(project, args.draft, "交给引擎")
    loaded = reqdoc.load_draft(project, args.draft)
    meta = loaded["meta"]
    lane = args.lane or meta["lane"]
    result = reqdoc.draft_check(project, loaded, lane)
    if not result["ready"]:
        raise AipmError(f"草稿 {args.draft} 还不能交给引擎，什么都没有建：\n  {_check_text(result['problems'])}\n"
                        f"改好草稿（{loaded['dir']}）后用 aipm draft check {args.draft} 核对，再交")
    who = signing.preflight(project, args, [("approve", "plan")])
    if args.lane and args.lane != meta["lane"]:
        reason = f"人指定（草稿建议 {meta['lane']}）" + (f"：{args.reason}" if args.reason else "")
    else:
        reason = args.reason or meta.get("lane_reason") or "草稿里建议的通道"
    with history.because(f"交给引擎的草稿 {args.draft}"):
        out = _create_and_approve(project, args, who, kind="draft", source=args.draft, title=meta["title"], origin="human", refs=[],
                                  lane=lane, reason=reason, intent=loaded["intent"], sc=reqdoc.success_criteria(loaded["trace"]),
                                  comment=args.comment or "")
    out["draft"] = args.draft
    moved = agents.move_draft_cost(project, discuss.draft_key(meta), out["change_id"])  # 讨论这份草稿的费用转到变更上（第 30 节）
    out["cost_moved_usd"] = round(moved["usd"] + moved.get("unmetered_usd", 0.0), 4) if moved else 0.0
    if out["ok"]:
        reqdoc.discard_draft(project, args.draft)
        emit(args, out, f"已从草稿 {args.draft} 建立 {out['change_id']} 并批准需求（{out['approved_by']}）：现在是 {out['stage']} / {out['state']}。"
                        f"草稿已删除。" + "；".join(out["notes"]))
        return 0
    reqdoc.mark_handed_in(project, args.draft, out["change_id"], who, partial=True)
    emit(args, out, f"错误：{out['reason']}。草稿 {args.draft} 留着，记下了它成了 {out['change_id']}，不能再交一次。接下来：\n  "
                    + "\n  ".join(out["next"]))
    return EXIT_ERROR


# ---------- 草稿（03-workbench.md 9.6）：本机的需求文档草稿，不是引擎状态 ----------

def _draft_line(meta: dict) -> str:
    handed = f"  已交给引擎，成了 {meta['handed_in'].get('change_id')}" if meta.get("handed_in") else ""
    talking = "  讨论中" if meta.get("discussion") else ""
    return f"{meta['id']}  {meta.get('lane') or '?':<8} {meta.get('title') or '（没有标题）'}  最后修改 {meta.get('updated_at')}{handed}{talking}"


def _check_lines(result: dict) -> list[str]:
    lines = [f"  [{MARK.get(g['status'], g['status'])}] {g['id']} {g['title']}" + "".join(f"\n           {m}" for m in g.get("messages") or [])
             for g in result["gates"]]
    advice = result["lane"]
    lines.append(f"  通道 {advice['lane']}：" + ("成立" if advice["holds"] else f"不成立（{advice['why']}）"))
    lines.append(f"  待定问题：没回答的 {result['open_questions']['count']} 个")
    lines += [f"  结构：{x}" for x in result["structure"]]
    lines.append("  可以交给引擎" if result["ready"] else "  还不能交给引擎：\n    " + "\n    ".join(result["problems"]))
    return lines


def _draft_extra(project: Project, meta: dict) -> dict:
    """草稿上开着的讨论（没有时 null）和讨论这份草稿已经花的钱（交给引擎时转到变更上，第 30 节）。"""
    cost = (agents.load_state(project).get("_draft_cost") or {}).get(discuss.draft_key(meta)) or {}
    return {"discussion": discuss.active(project, meta.get("id")),
            "cost_usd": round(float(cost.get("usd") or 0.0) + float(cost.get("unmetered_usd") or 0.0), 4)}


def cmd_draft_new(args) -> int:
    """建一份草稿（人）：放这个通道的模板，之后人和 AI 直接改 .aipm/drafts/<草稿>/ 里的文件。"""
    _refuse_agents()
    project = Project(find_project_root())
    who = args.by or git(Path.cwd(), "config", "user.name") or os.environ.get("USER") or "unknown"
    loaded = reqdoc.new_draft(project, args.title, args.lane, args.reason, who)
    emit(args, {"draft": loaded["meta"], "dir": loaded["dir"], "files": [f"{loaded['dir']}/{n}" for n in (*reqdoc.DOC_FILES, reqdoc.DRAFT_META)]},
         f"已建草稿 {loaded['meta']['id']}：{loaded['dir']}/\n写好 intent.md 和 trace.yaml 的 success_criteria，"
         f"aipm draft check {loaded['meta']['id']} 核对，通过后 aipm new --draft {loaded['meta']['id']} 交给引擎")
    return 0


def cmd_draft_list(args) -> int:
    project = Project(find_project_root())
    metas = []
    for did in reqdoc.draft_ids(project):
        loaded = reqdoc.load_draft(project, did)
        metas.append({**loaded["meta"], "dir": loaded["dir"], "problems": loaded["problems"], **_draft_extra(project, loaded["meta"])})
    emit(args, {"drafts": metas}, "\n".join(_draft_line(m) for m in metas) if metas else "没有草稿。")
    return 0


def cmd_draft_show(args) -> int:
    project = Project(find_project_root())
    loaded = reqdoc.load_draft(project, args.draft)
    result = reqdoc.draft_check(project, loaded)
    data = {"draft": loaded["meta"], "dir": loaded["dir"], "intent": loaded["intent"],
            "success_criteria": reqdoc.success_criteria(loaded["trace"]), "check": result, **_draft_extra(project, loaded["meta"])}
    emit(args, data, "\n".join([_draft_line(loaded["meta"]), f"  目录：{loaded['dir']}",
                                 f"  建议的通道 {loaded['meta'].get('lane')}：{loaded['meta'].get('lane_reason') or '没有写理由'}",
                                 f"  成功标准 {len(data['success_criteria'])} 条", *_check_lines(result)]))
    return 0


def cmd_draft_check(args) -> int:
    """只读：在草稿上运行 P1–P3，核对成功标准的结构、通道的建议和待定问题。能交给引擎时退出码 0，不能时 1。"""
    project = Project(find_project_root())
    loaded = reqdoc.load_draft(project, args.draft)
    result = reqdoc.draft_check(project, loaded, args.lane)
    emit(args, {"draft": args.draft, **result}, "\n".join([f"草稿 {args.draft}（按通道 {args.lane or loaded['meta'].get('lane')}）：", *_check_lines(result)]))
    return 0 if result["ready"] else EXIT_NO


def cmd_draft_discard(args) -> int:
    _refuse_agents()
    project = Project(find_project_root())
    discuss.refuse_if_open(project, args.draft, "丢弃")
    where = reqdoc.discard_draft(project, args.draft)
    emit(args, {"draft": args.draft, "discarded": True, "dir": where}, f"已丢弃草稿 {args.draft}（删除了 {where}）")
    return 0


def _create_change(args) -> dict:
    project = Project(find_project_root())
    if args.lane not in project.lanes:
        raise AipmError(f"lanes.yaml 里没有通道 {args.lane}。")
    lane = project.lanes[args.lane]
    entry = lane.get("entry") or {}
    if entry.get("origin") and args.origin not in entry["origin"]:
        raise AipmError(f"{args.lane} 通道只接受来源为 {' / '.join(entry['origin'])} 的变更，当前来源是 {args.origin}。")
    first_stage = lane["stages"][0]
    hotfix = first_stage == "develop"  # 没有规划阶段的通道：创建时就要给出范围
    auto = getattr(args, "auto", False)  # 引擎在回滚失败时自动发起：范围稍后由 aipm hotfix scope 划定
    if hotfix and not auto:
        missing = [flag for flag, value in (("--rollback", args.rollback), ("--scope", args.scope), ("--test-path", args.test_path)) if not value]
        if missing:
            raise AipmError(f"{args.lane} 通道直接进入 develop，创建时必须提供：{'、'.join(missing)}。\n"
                            "  --rollback 说明回滚的情况；--scope 是允许修改的实现文件；--test-path 是回归测试的路径。")
        overdue = maintain.overdue_postmortems(project)
        if overdue:
            raise AipmError("有 hotfix 的复盘超过时限还没处理，不能再开新的 hotfix：" +
                            "、".join(f"{c['id']}（{c['title']}，截止 {c['due_at']}）" for c in overdue) +
                            "。\n  用 aipm candidate approve 或 aipm candidate reject 处理它们。")
    change_id = project.next_change_id()
    change = Change(project, change_id)
    found = getattr(args, "incident", None)  # 引擎在事故回滚之后自动建立的修复：带着证据，可能从出问题的提交切出
    if project.uses_git:  # 从主干建变更分支和它的工作区。主检出不动
        workspace.create(project, change_id, found["start_commit"] if found else None)
    change.dir.mkdir(parents=True, exist_ok=True)

    template = lane.get("intent_template") or ("intent-lite.md" if hotfix else "intent.md")
    text = docs.fill_title(_from_template(template, project), args.title)
    for key, value in (("change_id", change_id), ("title", args.title), ("origin", args.origin),
                       ("origin_refs", args.ref or [])):
        text = md.set_front_matter(text, key, value)
    trace = {"change_id": change_id, "success_criteria": []}
    if hotfix:
        rollback = {"attempted": "已尝试回滚，没有解决", "inapplicable": "回滚不适用",
                    "rolled_back": "已自动回滚，线上已退回发布之前的版本；修复之后重新发布"}[args.rollback]
        evidence = "".join(f"\n- {line}" for line in incident.evidence_lines({"incident": found})) if found else ""
        # 按小节和字段的标识填（G7）：模板是哪种语言都填得进去
        text = docs.append_to_section(text, "intent.md", "problem", f"线上故障：{args.title}。{rollback}。\n{evidence}")
        text = docs.append_to_section(text, "intent.md", "basis", "线上故障，走 hotfix 通道。")
        text = docs.fill_block_field(docs.fill_block_title(text, "SC-1", "故障不再发生"), "SC-1", "statement", "故障场景不再复现")
        trace = {
            "change_id": change_id,
            "success_criteria": [{"id": "SC-1", "statement": "故障场景不再复现", "measurable": False,
                                  "reason": "以回归测试通过和事故信号消失为准"}],
            "acceptance_criteria": [{"id": "AC-1", "satisfies": ["SC-1"], "statement": "故障场景不再复现", "invariant": True}],
            "tasks": [] if auto else [
                {"id": "T-01", "role": "dev", "covers": ["AC-1"], "scope": args.scope, "depends_on": []},
                {"id": "T-02", "role": "test", "covers": ["AC-1"], "scope": [args.test_path], "depends_on": []}],
            "tests": [] if auto else [
                {"id": "TS-01", "kind": "unit", "verifies": ["AC-1"], "task": "T-02", "path": args.test_path, "baseline": "fail"}],
        }
    change.path("intent.md").write_text(text, encoding="utf-8")
    dump_yaml(trace, change.path("trace.yaml"))

    ts = now()
    branch = f"chg/{change_id}"
    status = {
        "change_id": change_id, "title": args.title, "branch": branch,
        "origin": {"type": args.origin, "refs": args.ref or []},
        "lane": args.lane,
        "lane_history": [{"lane": args.lane, "at": ts, "by": _actor(args),
                          "reason": args.reason or ("线上故障，" + rollback if hotfix else "创建时指定")}],
        "stage": first_stage, "state": "in_progress", "blocked_reason": None, "baseline_commit": None,
        "approvals": [],
        "tasks": {t["id"]: {"status": "pending", "blocked_by": None} for t in trace.get("tasks", [])},
        "tests": {t["id"]: {"status": "pending", "fix_attempts": 0, "disputes": 0} for t in trace.get("tests", [])},
        "change_requests": {"open": [], "l2_plus_count": 0},
        "outcome": None, "created_at": ts, "updated_at": ts,
    }
    if found:
        status["incident"] = found
    change.save_status(status)
    # 信号由这个变更处理了。事故的修复：信号仍然指向引起它的那个变更，修复记在事故的后续记录和修复变更的 incident 里
    maintain.mark_handled(project, args.ref or [], found["responsible"]["change"] if found else change_id)

    notes, doc_dir = [], f"changes/{change_id}"
    if project.uses_git:
        notes.append(f"变更的工作区：{change.workspace}（分支 {branch}，从 {project.base} 切出）。文档、代码和提交都在那里，主检出不用切换分支")
    else:
        notes.append("当前目录不是 git 仓库：没有变更分支，也没有单独的工作区，文档就在项目目录里")
    where = f"在 {change.workspace} 里"
    text = "\n".join([f"已创建 {change_id}：{change.dir}/",
                      f"下一步：{where}提交这些文件，然后运行 aipm develop start --change {change_id}" if hotfix else
                      f"下一步：{where}填写 {doc_dir}/intent.md 和 trace.yaml 的 success_criteria，提交后运行 aipm submit --change {change_id}",
                      *notes])
    return {"change_id": change_id, "dir": str(change.dir), "workspace": str(change.workspace), "notes": notes, "text": text}


def _stage_docs(change: Change, status: dict) -> dict:
    """status --json 里给客户端的两项（只在输出里，不写进状态）：
    - lane_stages：这个变更的通道走哪些阶段（lanes.yaml 的 lanes.<通道>.stages）；通道定义读不到时 null；
    - docs：每个阶段的文档文件名（gates.STAGE_ARTIFACTS，只列这条通道走的阶段）和文档目录（相对项目根目录）：
      变更的工作区里的 changes/<变更>/；工作区已经收掉的（结束了的）看主检出里的 changes/<变更>/；都没有时 null
      （文档只在变更分支上，例如取消了的变更）。"""
    try:
        stages = list(change.project.lanes.get(status["lane"], {}).get("stages") or []) or None
    except AipmError:
        stages = None
    files = {st: list(names) for st, names in gates.STAGE_ARTIFACTS.items() if stages is None or st in stages}
    root = change.project.root
    found = next((d for d in (change.dir, root / "changes" / change.id) if d.is_dir()), None)
    rel = None
    if found is not None:
        try:
            rel = found.relative_to(root).as_posix()
        except ValueError:  # 工作区不在项目目录下（另配了 worktrees 的位置）：给绝对路径
            rel = str(found)
    return {"lane_stages": stages, "docs": {"dir": rel, "files": files}}


def cmd_status(args) -> int:
    project = Project(find_project_root())
    if args.change is None and not args.all:
        try:
            changes = [project.resolve_change(None)]
        except AipmError:
            changes = [project.change(c) for c in project.change_ids()]
    elif args.all:
        changes = [project.change(c) for c in project.change_ids()]
    else:
        changes = [project.change(args.change)]
    rows = [c.status for c in changes]
    # 状态文件之外的两项（只在输出里，不写进状态）：是不是被人主动暂缓着，这个变更现在还有哪些会话在本机运行（暂缓之后的“收尾中”）
    running = {c.id: agents.running_sessions(project, c.id) for c in changes}
    talking = {c.id: discuss.active(project, c.id) for c in changes}  # 讨论开着（第 30 节）：本机的标记，过期了不算
    # 现在能不能开讨论、和哪个角色、是不是只读（30.2，暂停着时也能讨论）：和 aipm discuss --check 同一套判断
    offers = {c.id: discuss.offer(project, c.id) if s["state"] not in ("done", "cancelled") else None for c, s in zip(changes, rows)}
    out_rows = [{**s, "suspended": handoff.suspended(s) is not None, "running_sessions": running[c.id], "discussion": talking[c.id],
                 "discuss": offers[c.id],
                 "release_run": release.progress(c, s),  # 正在执行的、或中断了的发布和回滚（这台机器上）
                 **_stage_docs(c, s)} for c, s in zip(changes, rows)]
    lines = []
    for c, s in zip(changes, rows):
        line = f"{s['change_id']}  {s['lane']:<8} {s['stage']:<9} {s['state']:<17} {s['title']}"
        for r in s.get("approval_reasons") or []:
            line += f"\n          需要审批的原因：{r}"
        line += "".join(f"\n          {x}" for x in rereview.status_lines(s))  # 已签名、等重新审查，或上一次签名作废了（9.4）
        if s["blocked_reason"]:
            line += f"\n          阻塞原因：{s['blocked_reason']}"
        paused = handoff.paused_by(s)
        held = None
        if paused and handoff.suspended(s):
            line += (f"\n          已暂缓：{paused.get('by')} 在 {paused['at']} 叫停，暂缓之前是 {paused.get('from')}。"
                     f"恢复用 aipm resume --change {s['change_id']} --reason \"<理由>\"（回到暂缓之前的状态，计数都不清）")
            line += (f"\n          收尾中：还有 {len(running[c.id])} 个会话在运行（"
                     + "、".join(f"{r['role'] or r['key']}，{r['started_at'] or '开始时间不详'} 开始" for r in running[c.id])
                     + "），跑完当前这一次就停" if running[c.id] else "\n          没有会话在运行")
            held = (paused.get("held") or {}).get("paused")
            if held:
                line += f"\n          暂缓之前的暂停（恢复后照旧等人处理）：{held['gate']}。原话：{held['quote'][:300]}"
            paused = None
        elif running[c.id]:
            line += "\n          正在运行的会话：" + "、".join(r["role"] or r["key"] for r in running[c.id])
        if talking[c.id]:
            d = talking[c.id]
            line += (f"\n          讨论中：人在和 {d.get('role') or '角色'} 讨论（{d.get('started_at') or '刚开始'} 开始，"
                     f"{d.get('expires_at') or '马上'} 之前没有动静就过期）。讨论开着时调度器不动这个变更，审批要先结束讨论")
        if paused:
            line += f"\n          交给人：{paused['gate']}（提醒 {paused['signal']}）" + (f"。原话：{paused['quote'][:300]}" if paused["quote"] else "")
            line += "".join(f"\n            可以运行：{c}" for c in paused["commands"])
            offer = offers[c.id] or {}
            if offer.get("allowed"):
                line += (f"\n            先和 AI 讨论再决定：aipm discuss {c.id}（{offer['role']}"
                         + ("，只读" if offer["read_only"] else "，可以改这个阶段的文档") + "）")
        for q in s.get("questions") or []:
            a = q.get("answer")
            line += (f"\n          上报 {q['id']}（{q['role']}，{q['stage']} 阶段，{q['at']}）：{q['text'][:300]}"
                     + (f"\n            {a['by']} 答（{a['at']}）：{a['text'][:300]}" if a else "\n            还没有回答"))
        line += "".join(f"\n          偶发失败：{x}" for x in flaky.lines(s))
        if s["state"] == "awaiting_release" and release.confirmation(s):
            conf = release.confirmation(s)
            who = "引擎按 auto_release 策略" if conf.get("via") == "policy" else conf["by"]
            line += (f"\n          发布已确认（{who}，{conf['at']}，提交 {conf['commit'][:10]}），等发布命令执行；"
                     "撤回用 aipm reject --reason")
        if s.get("incident"):
            inc = s["incident"]
            line += (f"\n          事故 {inc['signal']} 的修复：出问题的是 {inc['responsible']['change']} 发布的 {inc['responsible']['commit'][:10]}，"
                     f"从{'主干' if inc['trunk_had_bad_commit'] else '出问题的提交'}切出")
        viewer = os.environ.get("AIPM_ROLE")
        mine = None
        if viewer in ("test", "e2e"):  # 单元和角色对不上时谁的返工原因都不显示（不按它报的名字来）
            found = units.session_unit(c.trace, viewer, os.environ.get("AIPM_UNIT") or None)
            mine = found.id if found else "\0"
        for role, entry in (s.get("rework") or {}).items():
            if not entry["attempts"]:  # 第一次启动（起草），还没有被退回过
                continue
            if mine and role != mine:  # 验证类的单元只看自己的：别的单元被退回的原因里可能有实现的内容（测试输出、审查意见）
                continue
            first = (entry["reasons"] or [""])[0].splitlines()[0] if entry["reasons"] else ""
            line += f"\n          {role} 被退回返工 {entry['attempts']} 次：{first[:120]}"
        if s["tasks"]:
            done = sum(1 for t in s["tasks"].values() if t["status"] == "done")
            line += f"\n          任务 {done}/{len(s['tasks'])} 完成：" + "，".join(
                f"{t} {v['status']}" for t, v in sorted(s["tasks"].items()))
        problems, bad = gates.approval_problems(c, s)
        for i, a in enumerate(s["approvals"]):
            verdict = {"approved": "批准", "rejected": "驳回"}.get(a["decision"], "作废")
            mark = "（不算数，见 aipm verify）" if i in bad else ""
            who = "引擎按 auto_release 策略" if a.get("via") == "policy" else a["by"]
            line += f"\n          {a['at']} {who} {verdict} {a['artifact']}{mark}"
        line += "".join(f"\n          审批核对不过：{p}" for p in problems if "不算数" not in p)
        line += review_lines(c, s)
        lines.append(line)
    # 操作系统级的隔离（第 26 节）：没有隔离时写明（只看缓存的自检结果，不运行任何东西）
    unboxed = isolation.describe(project)
    notice = None if args.json else isolation.legacy_notice(project)
    data = {"changes": out_rows, **({"isolation": unboxed} if unboxed else {})}
    text = "\n".join(lines) if lines else "还没有任何变更。"
    text += "".join(f"\n注意：{x}" for x in unboxed) + (f"\n{notice}" if notice else "")
    emit(args, data, text)
    return 0


def cmd_check(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    stage = args.stage or change.status["stage"]
    _require_m1_stage(stage)
    results = gates.run(change, stage)
    ok = gates.passed(results)
    if os.environ.get("AIPM_ROLE") in ("test", "e2e"):  # 代码审查的说明里可能有实现的内容：test、e2e 只看到结论
        for r in results:
            if r.id == "V10" and r.status == "fail":
                r.messages, r.owned = ["代码审查没有通过（说明对 test、e2e 不显示：里面可能有实现的内容）。要你做的事在任务说明里"], None
    # 现在批准会不会走“先签名、重新审查通过后生效”（9.4）：客户端据此在批准按钮旁写明，不自己重复 _rereview_kind 的规则
    status = change.status
    after_review = (_rereview_kind(change, stage, results)
                    if not ok and stage == status["stage"] and status["state"] == "awaiting_approval" and not rereview.waiting(status)
                    else None)
    emit(args, {"change_id": change.id, "stage": stage, "passed": ok, "checks": [r.as_dict() for r in results],
                "approve_after_review": after_review},
         f"{change.id} · {stage} 阶段闸门\n{render_results(results)}\n结论：{'通过' if ok else '未通过'}")
    return 0 if ok else 1


def cmd_submit(args) -> int:
    code, data, text = _submit(Project(find_project_root()).resolve_change(args.change))
    emit(args, data, text)
    return code


def _submit(change: Change) -> tuple[int, dict, str]:
    status = change.status
    if handoff.suspended(status):
        raise AipmError(handoff.suspended_hint(change.id, status))
    if status["state"] != "in_progress":
        raise AipmError(f"{change.id} 当前状态是 {status['state']}，只有 in_progress 才能提交。")
    stage = status["stage"]
    if stage == "maintain":
        raise AipmError(f"{change.id} 在 maintain 阶段。这个阶段由 aipm monitor run（调度器也会定时检查）在观察期结束时给出结论并关闭，不用提交。")
    _require_m1_stage(stage)
    with history.gate_purpose("submit"):  # 出阶段的闸门结果记进流转记录
        results = gates.run(change, stage)
    status = change.status  # 闸门运行可能已经保存过一次（记下了偶发失败）：重新读，不盖掉它
    # 待定问题归人回答：只剩它没过时照常提交，转给人；其他闸门没过才退回给角色
    if any(r.status == "fail" and r.id != "D3" for r in results):
        return (1, {"change_id": change.id, "stage": stage, "passed": False, "checks": [r.as_dict() for r in results]},
                f"{change.id} · {stage} 阶段闸门未通过，未提交。\n{render_results(results)}")
    questions = gates.open_questions(change) if stage in ("plan", "design") else []
    if stage == "develop" and any(r.id == "V7" and r.status == "pass" for r in results):
        for entry in status["tests"].values():  # V7 逐个核对过：每个登记的测试都有通过的用例
            entry["status"] = "passing"
    # 发布总要有一条确认：人的签名，或引擎按主检出的策略做的决定。通道没把 deploy 列进 human_gates 也一样
    fixed = stage in change.lane.get("human_gates", []) or stage == "deploy"
    reasons = [] if fixed else lanes.triggered(change, stage)
    reasons += [f"待定问题要由人回答（{q}）" for q in questions]
    attended = None  # 事故的修复要人确认发布时，用 on_urgent 通知人
    if stage == "deploy" and policy.applies(change):
        decided, unmet = _policy_decision(change, status, results)
        if decided is not None:
            change.save_status(status)
            return (0, {"change_id": change.id, "passed": True, "stage": status["stage"], "state": status["state"], "notes": decided,
                        "checks": [r.as_dict() for r in results]},
                    f"{change.id}：" + "；".join(decided))
        reasons += unmet
        attended = "；".join(unmet)
    if fixed or reasons:
        status["state"] = "awaiting_approval"
        status["approval_reasons"] = reasons
        notes = [f"{stage} 阶段闸门通过，等待人工审批（aipm approve / aipm reject）"]
        notes += [f"需要审批的原因：{r}" for r in reasons]
        if stage in ("design", "architect"):  # 审批 spec、技术方案的人要看到独立审查的逐条结论、意见和回应
            notes += review.lines(change, "spec" if stage == "design" else "plan")
        if questions:
            notes.append(f"回答待定问题：aipm open-question list --change {change.id} 列出每个问题的编号和候选答案，"
                         f"aipm open-question resolve <编号> --text <答案>（或 --option <第几个候选>）逐个回答，答完再 aipm approve")
    else:
        notes = [f"{stage} 阶段闸门通过，本阶段无需人工审批", *_advance(change, status)]
    with history.because(f"{stage} 阶段闸门通过，提交"):
        change.save_status(status)
    if attended:
        sig = status["incident"]["signal"]
        ok = incident.notify_urgent(change.project, change.id, sig, f"事故 {sig} 的修复 {change.id} 等人确认发布：{attended}")
        notes.append({True: "已用 monitoring.on_urgent 通知人", None: "没有配置 monitoring.on_urgent：需要人主动来看",
                      False: "monitoring.on_urgent 执行失败：需要人主动来看"}[ok])
    return (0, {"change_id": change.id, "passed": True, "stage": status["stage"], "state": status["state"], "notes": notes,
                "checks": [r.as_dict() for r in results]}, f"{change.id}：" + "；".join(notes))


def _policy_decision(change: Change, status: dict, results: list[gates.Result]) -> tuple[list[str] | None, list[str]]:
    """事故修复的发布确认：主检出的 auto_release 策略开启、条件全部满足时，引擎记下决定（via: policy）、进入等待发布，
    由调度器执行。返回（决定了时给人看的说明，没满足的条件）。"""
    project = change.project
    sig = status["incident"]["signal"]
    if not policy.enabled(project):
        unmet = ["这是事故的修复，但主检出的 aipm.yaml 没有开启按策略自动发布（auto_release.incident_hotfix），要人确认发布"]
        agents.log_event(project, "release_decision", change=change.id, incident=sig, via="human", ok=False, why=unmet[0])
        return None, unmet
    conditions = policy.evaluate(change, results)
    ok = all(c["ok"] for c in conditions)
    agents.log_event(project, "release_decision", change=change.id, incident=sig, via="policy" if ok else "human", ok=ok,
                     conditions={c["id"]: c["ok"] for c in conditions})
    if not ok:
        unmet = [c for c in conditions if not c["ok"] and c["detail"] != policy.SKIPPED]
        skipped = [c["id"] for c in conditions if not c["ok"] and c["detail"] == policy.SKIPPED]
        return None, [f"按策略自动发布的条件 {c['id']} 没有满足，要人确认发布：{c['detail'][:400]}" for c in unmet] + (
            [f"{'、'.join(skipped)} 没有判定：前面不需要运行任何东西的条件没有满足，不运行闸门和测试"] if skipped else [])
    policy.record(change, status, conditions, workspace.head(change))
    status["approval_reasons"] = []
    loose = ([] if policy.requires_isolation(change.project) else
             ["注意：auto_release.require_isolation 是 false，这次按策略的发布没有要求检查命令和会话在隔离里运行"
              "（只用于演练；没有隔离时事故的记录可能被 agent 写的代码伪造）"])
    return [f"deploy 阶段闸门通过；事故修复，按 auto_release 策略的 {len(conditions)} 个条件全部满足，引擎确认发布"
            f"（不是人的批准，依据记在审批记录里）", *loose, *_advance(change, status), "调度器下一轮执行发布"], []


def _approval_artifacts(change: Change, stage: str) -> dict[str, str]:
    """审批这个阶段时签名绑定的文档和它们现在的 sha256。"""
    names = list(gates.STAGE_ARTIFACTS.get(stage, []))
    lane = change.lane
    if stage == "architect" and "plan" in lane["stages"] and "plan" not in lane.get("human_gates", []):
        names.insert(0, "intent.md")  # plan 没有单独审批的通道，intent 在这里一并审
    return {name: sha256(change.path(name)) for name in names if change.path(name).is_file()}


def _record(change: Change, status: dict, stage: str, decision: str, comment: str, args, signer=None) -> str:
    """记一次审批。审批人对“哪个变更、哪个阶段、哪些文档的哪个版本（或哪个提交）、什么决定”签名，签名随每条记录保存。返回审批人。

    signer：代码托管平台上的决定经桥接回流时（aipm forge sync）由它签名，返回（审批人，记录里另加的字段：签名、via、依据）；
    不给时是人在本机用自己的密钥签名。两条路记下的内容和核对的事一样（第 21 节）。"""
    artifacts = _approval_artifacts(change, stage)
    head = None
    if stage == "deploy":
        # 发布确认针对的是一个提交：变更工作区现在的提交。CI 只发布被批准的那个提交
        head = workspace.head(change) if change.project.uses_git else None
        if head is None:
            raise AipmError("发布确认需要 git 仓库：批准的是一个具体的提交。")
        if decision == "approved":
            dirty = develop.dirty_files(change)
            if dirty:
                raise AipmError(f"确认发布之前，变更工作区 {change.workspace} 里的改动必须已提交：" + "、".join(dirty[:8]))
            if workspace.behind(change):
                raise AipmError(f"主干 {change.project.base} 在这个变更切出之后又前进了，现在的提交发布不了（会盖掉先发布的变更）。"
                                f"运行 aipm dispatch --change {change.id}：引擎会把主干合进变更的工作区并重新过 deploy 闸门，之后再批准")
    action = "approve" if decision == "approved" else "reject"
    payload = {"change": change.id, "stage": stage, "decision": decision, "artifacts": artifacts, "commit": head, "comment": comment}
    if signer is None:
        by, signed = signing.human(change.project, args, action, payload, stage)
        extra = {"signed": signed} if signed else {}
    else:
        by, extra = signer(action, payload, stage)
    for artifact, digest in artifacts.items():
        status["approvals"].append({"stage": stage, "artifact": artifact, "sha256": digest,
                                    "decision": decision, "by": by, "at": now(), "comment": comment, **extra})
    if head:
        status["approvals"].append({"stage": stage, "artifact": "release", "commit": head,
                                    "sha256": hashlib.sha256(head.encode()).hexdigest(),
                                    "decision": decision, "by": by, "at": now(), "comment": comment, **extra})
    return by


def _awaiting(args, withdraw: bool = False) -> tuple[Change, dict]:
    """withdraw：驳回也能用来撤回一次已经确认、还没执行的发布（人确认的和引擎按策略确认的都一样）。"""
    _refuse_agents()
    change = Project(find_project_root()).resolve_change(args.change)
    status = change.status
    if status["state"] == "awaiting_release" and status["stage"] == "deploy" and withdraw:
        _refuse_while_releasing(change)
        return change, status
    if handoff.suspended(status):
        raise AipmError(handoff.suspended_hint(change.id, status))
    discuss.refuse_if_open(change.project, change.id, "批准或驳回")
    if status["state"] != "awaiting_approval":
        raise AipmError(f"{change.id} 当前状态是 {status['state']}，没有等待审批的内容。"
                        + ("已经确认、还没执行的发布用 aipm reject --reason 撤回" if status["state"] == "awaiting_release" else ""))
    return change, status


def cmd_approve(args) -> int:
    if getattr(args, "withdraw", False):
        return _withdraw_signature(args)
    if getattr(args, "reason", None) is not None:
        raise AipmError("aipm approve 的 --reason 只和 --withdraw 一起用（撤回签名的理由）。批准时的说明用 --comment")
    change, status = _awaiting(args)
    code, data, text = _approve(change, status, args)
    emit(args, data, text)
    return code


def _waiting_hint(change: Change, r: dict) -> str:
    return (f"{change.id} 的 {r['stage']} 已经由 {r['by']} 在 {r['signed_at']} 签名批准，正在等重新审查：审查通过后按那次签名生效，"
            "不用再批准。要撤回签名用 aipm approve --withdraw --reason \"<理由>\"（回到等审批）；"
            "撤回并退回修改用 aipm reject --reason \"<理由>\"")


def _rereview_kind(change: Change, stage: str, results: list[gates.Result]) -> str | None:
    """能不能先签名、重新审查通过后再生效（03-workbench.md 9.4）：这个阶段有独立审查（design、architect），
    唯一没通过的闸门是这个阶段的审查（D4、A4），它的失败只归 review（不是不满足的条目、未解决的阻断意见、轮数用完、记录被改过），
    而且原因是“审查之后内容变了”：审查完成过、现在的内容和那时不同；或者之前的签名作废时引擎请的重新审查还没结束。
    能就返回审查的种类，否则 None（照旧拒绝批准）。"""
    kind = rereview.kind_for(stage)
    if kind is None:
        return None
    failed = [r for r in results if r.status == "fail"]
    if len(failed) != 1 or failed[0].id != rereview.GATES[stage] or set(failed[0].owned or {}) != {"review"}:
        return None
    data = review.load(change, kind)
    if not data["rounds"]:
        return None  # 从来没有审查过：不是“审查之后又改了”，照旧等引擎请审查、审查通过之后再批准
    if data["status"] == "已完成" and review.stale(change, data, kind):
        return kind
    if data["status"] == "待审查" and (data.get("requested") or {}).get("rereview"):
        return kind
    return None


def _approve_after_review(change: Change, args, results: list[gates.Result], kind: str) -> tuple[int, dict, str]:
    """先签名、重新审查通过后再生效（03-workbench.md 9.4，02-engine.md 16.1）。签名绑定这时文档的内容（哈希）和被审内容的指纹；
    状态仍是 awaiting_approval，记一条 rereview（waiting）；引擎请 reviewer 重新审查，有结论之后由调度器核对、处理。"""
    stage = change.status["stage"]
    artifacts = _approval_artifacts(change, stage)
    fp = review.fingerprint(change, kind)
    comment = args.comment or ""
    payload = {"change": change.id, "stage": stage, "decision": "approved", "artifacts": artifacts, "commit": None,
               "comment": comment, "after_review": {"review": kind, "fingerprint": fp}}
    by, signed = signing.human(change.project, args, "approve", payload, stage)
    next_round = len(review.load(change, kind)["rounds"]) + 1
    with history.because("已签名，等重新审查"), change.locked_status() as status:
        # 签名期间（输入密钥口令时）变更或文档又变了：不记这次签名，让人重新批准
        if status["state"] != "awaiting_approval" or status["stage"] != stage:
            raise AipmError(f"{change.id} 在签名期间变成了 {status['stage']} / {status['state']}，没有记下这次签名。")
        if rereview.waiting(status):
            raise AipmError(_waiting_hint(change, rereview.waiting(status)))
        if _approval_artifacts(change, stage) != artifacts or review.fingerprint(change, kind) != fp:
            raise AipmError(f"{change.id} 的文档在签名期间又改了，签名绑定的不是现在的内容，没有记下。重新运行 aipm approve")
        record = rereview.new_record(status, kind, by, signed, artifacts, fp, comment, next_round)
        status["rereview"] = record
    with history.gate_purpose("approve"):  # 签名之后再记：据以先签名后审查的这次闸门运行记在审批人名下
        gates.record_run(change, stage, results)
    try:
        with history.engine("人已签名，引擎请审查者重新审查"):
            asked = review.request(change, None, "engine", kind, rereview=True)
    except AipmError as e:  # 请求没记下：调度器处理这条记录时会补请（_settle_rereview）
        asked = [f"请求重新审查没有记下（{e}），调度器下一轮会补请"]
    what = review.KINDS[kind]["what"]
    notes = [f"{by} 已签名批准 {stage}：{what}在审查之后改过，审查者会再看一遍", *asked,
             "审查通过后按这次签名进入下一阶段；不通过这次签名作废，带着审查意见回到等你处理。签名之后到审查有结论之前，文档只读",
             f"撤回签名：aipm approve --withdraw --change {change.id} --reason \"<理由>\"；"
             f"撤回并退回修改：aipm reject --change {change.id} --reason \"<理由>\""]
    status = change.status
    return (0, {"change_id": change.id, "stage": stage, "state": status["state"], "rereview": rereview.public(status.get("rereview")),
                "notes": notes, "checks": [r.as_dict() for r in results]},
            f"{change.id}：" + "；".join(notes))


def _withdraw_signature(args) -> int:
    """aipm approve --withdraw：撤回已签名、在等重新审查的批准，回到等审批（继续讨论）。要签名，和批准是同一项权限。"""
    reason = " ".join((args.reason or "").split())
    if not reason:
        raise AipmError("撤回签名要写理由（--reason）：为什么撤回，接下来打算怎么办。")
    change, status = _awaiting(args)
    r = rereview.waiting(status)
    if r is None:
        last = status.get("rereview")
        raise AipmError(f"{change.id} 没有已签名、在等重新审查的批准，没有可撤回的"
                        + (f"（上一次签名已经作废：{rereview.VOID_REASONS.get(last.get('void_reason'), '')}）" if last else "")
                        + "。驳回用 aipm reject --reason")
    stage = status["stage"]
    by = signing.human(change.project, args, "approve", {"change": change.id, "stage": stage, "decision": "withdrawn",
                                                         "signed_at": r["signed_at"], "reason": reason}, stage)[0]
    with change.locked_status() as current:
        r = rereview.waiting(current)
        if r is None:
            raise AipmError(f"{change.id} 在签名期间已经不在等重新审查了，没有撤回。用 aipm status --change {change.id} 看现在的状态")
        rereview.void(r, "withdrawn", f"{by} 撤回：{reason}")
        kind = r["review"]
    with history.engine("签名撤回了，撤回引擎请的重新审查"):
        notes = review.withdraw_request(change, kind)
    record = rereview.public(change.status.get("rereview"))
    emit(args, {"change_id": change.id, "stage": stage, "state": change.status["state"], "withdrawn": True, "rereview": record,
                "notes": notes},
         f"{change.id}：{by} 撤回了 {r['by']} 在 {r['signed_at']} 的签名，回到等审批。理由：{reason}"
         + (f"。{'；'.join(notes)}" if notes else ""))
    return 0


def _settle_rereview(change: Change) -> dict:
    """调度器的 rereview 动作：人签名之后的重新审查有了结论（或签名已经用不了），由引擎核对、处理（03-workbench.md 9.4）。
    审查者只给结论，批准不由它触发；这里逐条核对之后才用记下的签名批准：
    - 文档和签名时逐字节相同（sha256），被审内容的指纹和签名时相同；签名仍然有效、签名人仍然有权批准这个阶段；
    - 审查记录里最后一轮是签名之后对这份内容做的；没有请过审查（请求没记下）就补请；
    - 在现在的内容上重新运行这个阶段的全部闸门：都通过 → 批准、进入下一阶段；审查没通过 → 签名作废，回到等人处理，
      不启动起草的角色，审查意见留着；别的闸门没通过 → 签名作废，回到等人处理。"""
    status = change.status
    r = rereview.waiting(status)
    if r is None or status["state"] != "awaiting_approval":
        return {"ok": True, "note": "没有在等重新审查的签名"}
    kind, stage = r["review"], r["stage"]

    def voided(reason: str, detail: str) -> dict:
        with change.locked_status() as s:
            w = rereview.waiting(s)
            if w is not None and w.get("signed_at") == r.get("signed_at"):
                rereview.void(w, reason, detail)
        with history.engine("签名作废了，撤回引擎请的重新审查"):
            review.withdraw_request(change, kind)
        return {"ok": True, "voided": reason,
                "note": f"{r['by']} 的签名作废（{rereview.VOID_REASONS[reason]}）：{detail[:300]}。回到等人处理，不启动起草的角色"}

    now_artifacts = _approval_artifacts(change, stage)
    if now_artifacts != r["artifacts"]:
        changed = sorted(n for n in set(now_artifacts) | set(r["artifacts"]) if now_artifacts.get(n) != r["artifacts"].get(n))
        return voided("content_changed", f"签名之后 {'、'.join(changed)} 又变了，签名绑定的不是现在的内容")
    if review.fingerprint(change, kind) != r["fingerprint"]:
        return voided("content_changed", f"签名之后被审的内容（{review.KINDS[kind]['what']}）又变了")
    records = rereview.approval_records(r, 1, now())
    for a in records:
        why = signing.approval_problem(change.project, change.id, a)
        if why:
            return voided("signature_invalid", f"{a['artifact']}：{why}")
    data = review.load(change, kind)
    if data["status"] == "待审查":
        return {"ok": True, "note": "还在等审查者重新审查"}
    finished = [x for x in data["rounds"] if str(x.get("at") or "") >= str(r["signed_at"])]
    if not finished:  # 签名之后还没有请过（请求没记下，或被撤回过）：补请
        with history.engine("人已签名，引擎请审查者重新审查"):
            notes = review.request(change, None, "engine", kind, rereview=True)
        return {"ok": True, "note": "；".join(notes)}
    if data["rounds"][-1].get("fingerprint") != r["fingerprint"]:
        return voided("content_changed", "重新审查看到的内容和签名时的不同")
    with history.gate_purpose("rereview"):  # 据以生效或作废的那次闸门运行记进流转记录
        results = gates.run(change, stage)
    failed = [x for x in results if x.status == "fail"]
    gate_id = rereview.GATES[stage]
    if any(x.id == gate_id for x in failed):
        lines = [m for x in failed if x.id == gate_id for m in x.messages]
        return voided("review_failed", "；".join(lines) or "重新审查没有通过")
    if failed:
        return voided("gates_failed", "；".join(f"{x.id} {'；'.join(x.messages)}" for x in failed))
    round_no, why = rereview.passing_round(review.load(change, kind), r["fingerprint"], r["signed_at"])
    if why:  # 闸门通过了而这一轮核对不过（不该发生）：不批准
        return voided("review_failed", why)
    effective = now()
    with history.because("签名之后经重新审查生效"), change.locked_status() as s:
        w = rereview.waiting(s)
        if w is None or w.get("signed_at") != r.get("signed_at") or s["state"] != "awaiting_approval" or s["stage"] != stage:
            raise AipmError(f"{change.id} 在核对期间变了，这次没有批准")
        s["approvals"] += rereview.approval_records(w, round_no, effective)
        s.pop("rereview")
        notes = _advance(change, s)
        s["approval_reasons"] = []
    notes += workspace.close(change)
    return {"ok": True, "effective": True,
            "note": f"{r['by']} 在 {r['signed_at']} 的签名经重新审查（第 {round_no} 轮）生效，已批准 {stage}；" + "；".join(notes)}


def _approve(change: Change, status: dict, args, signer=None) -> tuple[int, dict, str]:
    """批准当前阶段：人在本机签名（aipm approve），或平台上的批准经桥接回流（aipm forge sync，signer）。同一段代码：
    待定问题要答完；在现在的内容上重新运行闸门，不通过就不批准；通过了才记下签名的批准、推进阶段。
    例外（03-workbench.md 9.4）：唯一没通过的是“独立审查之后内容变了”时，人在本机的批准先记下签名，重新审查通过后才生效
    （_approve_after_review、_settle_rereview）。平台上的批准（signer）不走这条路，照旧拒绝。"""
    stage = status["stage"]
    pending = rereview.waiting(status)
    if pending:  # 已经签名、在等重新审查：再批准一次没有意义，也不能拿新的签名盖掉等着的那一次
        raise AipmError(_waiting_hint(change, pending))
    questions = gates.open_questions(change) if stage in ("plan", "design") else []
    if questions:  # 批准之后文档不能再改，所以要先答完
        raise AipmError(f"{change.id} 还有 {len(questions)} 个待定问题没有回答，不能批准：\n  " + "\n  ".join(questions)
                        + f"\n用 aipm open-question resolve <编号> --text <答案> 逐个回答（编号见 aipm open-question list --change {change.id}），"
                        "再运行 aipm approve。答不了、需要重写时用 aipm reject。")
    results = gates.run(change, stage)  # 提交之后文档可能又被改过
    kind = None if gates.passed(results) or signer is not None else _rereview_kind(change, stage, results)
    if kind:
        return _approve_after_review(change, args, results, kind)
    if not gates.passed(results):
        with history.gate_purpose("approve"):  # 据此拒绝批准：记进流转记录（没有签名，记为没有签名的命令）
            gates.record_run(change, stage, results)
        return (1, {"change_id": change.id, "passed": False, "checks": [r.as_dict() for r in results]},
                f"{change.id} 的 {stage} 阶段闸门现在不通过，无法批准。请驳回后修正。\n{render_results(results)}")
    _record(change, status, stage, "approved", args.comment or "", args, signer)
    with history.gate_purpose("approve"):  # 签名之后再记：批准所依据的这次闸门运行记在审批人名下
        gates.record_run(change, stage, results)
    status["flaky"] = change.status.get("flaky") or status.get("flaky") or []  # 刚记下的偶发失败（record_run 保存过一次），不盖掉
    if not status["flaky"]:
        status.pop("flaky")
    notes = _advance(change, status)
    status["approval_reasons"] = []
    change.save_status(status)
    if stage == "deploy" and status.get("incident"):
        agents.log_event(change.project, "release_decision", change=change.id, incident=status["incident"]["signal"],
                         via="human", ok=True, by=status["approvals"][-1]["by"])
    notes += workspace.close(change)
    return (0, {"change_id": change.id, "stage": status["stage"], "state": status["state"], "notes": notes},
            f"{change.id}：已批准 {stage}；" + "；".join(notes))


def cmd_reject(args) -> int:
    change, status = _awaiting(args, withdraw=True)
    data, text = _reject(change, status, args.reason, args)
    emit(args, data, text)
    return 0


def _reject(change: Change, status: dict, reason: str, args, signer=None) -> tuple[dict, str]:
    """驳回当前阶段，或撤回一次已经确认、还没执行的发布。signer 同 _approve。"""
    stage = status["stage"]
    withdrawn = status["state"] == "awaiting_release"
    pending = rereview.waiting(status)
    by = _record(change, status, stage, "rejected", reason, args, signer)
    if pending:  # 已签名、在等重新审查：驳回就是撤回那次签名并退回修改（03-workbench.md 9.4），起草的角色带着理由重新开工
        rereview.void(pending, "rejected", f"{by} 驳回：{reason}")
    status["state"] = "in_progress"
    status["approval_reasons"] = []
    change.save_status(status)
    if pending:
        with history.engine("签名撤回了，撤回引擎请的重新审查"):
            review.withdraw_request(change, pending["review"])
    if stage == "deploy" and status.get("incident"):  # 事故的修复：人介入了，之后的发布只能由人确认（policy 的 first_attempt）
        agents.log_event(change.project, "release_decision", change=change.id, incident=status["incident"]["signal"],
                         via="human", ok=False, why=("撤回确认：" if withdrawn else "驳回：") + reason[:200])
    text = (f"{change.id}：已撤回发布确认，没有发布，回到 deploy 的进行中。理由：{reason}" if withdrawn else
            f"{change.id}：已驳回 {stage}，退回修改。理由：{reason}")
    if pending:
        text += f"。{pending['by']} 在 {pending['signed_at']} 的签名（在等重新审查）已撤回"
    return {"change_id": change.id, "stage": stage, "state": "in_progress", "withdrawn": withdrawn,
            "withdrew_signature": bool(pending)}, text


# ---------- 代码托管平台：合并请求和批准回流（第 21 节） ----------

def _bridge_signer(project: Project, approver: str, evidence: dict):
    def sign(action: str, payload: dict, stage: str) -> tuple[str, dict]:
        bridge, signed = signing.bridge(project, approver, action, payload, evidence, stage)
        history.act_for(approver)  # 签名之后这次决定引起的状态变化记在他名下（调用方用 keep_actor 包着）
        return approver, {"signed": signed, "via": "forge", "bridge": bridge, "forge": evidence}
    return sign


def _forge_args(comment: str) -> argparse.Namespace:
    return argparse.Namespace(comment=comment, reason=comment, json=False, key=None, by=None)


def _forge_approve(change: Change, approver: str, evidence: dict) -> tuple[bool, str]:
    """平台上的批准：先核对（同 aipm approve：待定问题、闸门），再用桥接密钥代他签名记下。"""
    project, status = change.project, change.status
    if status["state"] != "awaiting_approval":
        return False, f"{change.id} 现在是 {status['state']}，不在等审批"
    if workspace.head(change) != evidence["commit"]:
        return False, f"{change.id} 的工作区不在评审的提交 {evidence['commit'][:10]} 上，没有记下批准"
    comment = f"经代码托管平台批准：请求 {evidence['request']} {evidence.get('url') or ''}（{evidence['reviewer']} 的评审 {evidence['review']}）".strip()
    try:
        with history.keep_actor():
            code, _, text = _approve(change, status, _forge_args(comment), _bridge_signer(project, approver, evidence))
    except AipmError as e:
        return False, f"{change.id}：平台上 {approver} 的批准没有记下：{e}"
    return code == 0, text if code == 0 else f"{change.id}：平台上 {approver} 的批准没有记下：{text}"


def _forge_reject(change: Change, approver: str, evidence: dict, reason: str) -> tuple[bool, str]:
    project, status = change.project, change.status
    if status["state"] not in ("awaiting_approval", "awaiting_release"):
        return False, f"{change.id} 现在是 {status['state']}，没有可驳回的"
    try:
        with history.keep_actor():
            _, text = _reject(change, status, reason, _forge_args(reason), _bridge_signer(project, approver, evidence))
    except AipmError as e:
        return False, f"{change.id}：平台上 {approver} 的要求修改没有记下：{e}"
    return True, text


def cmd_forge_sync(args) -> int:
    """在可信的地方（人的机器、CI 的专用作业）运行：为等人批准的变更开或更新请求，读平台上的评审，核对后用桥接密钥记下。"""
    role = os.environ.get("AIPM_ROLE")
    if role:
        raise AipmError(f"当前会话的角色是 {role}。aipm forge sync 把代码托管平台上人的批准记成签名的审批，只在人的机器或 CI 的专用作业里运行，"
                        "agent 会话不能运行")
    project = Project(find_project_root())
    if not forge.enabled(project):
        raise AipmError("没有配置代码托管平台：aipm.yaml 的 forge.open、forge.update、forge.reviews 三条命令都要写（见 templates/forge/）")
    if not remote.enabled(project):
        raise AipmError("aipm forge sync 要先配置 remote.name：请求开在推到远端的变更分支上")
    changes = [project.resolve_change(args.change)] if args.change else \
        [c for c in (project.change(cid) for cid in project.change_ids()) if c.live]
    withdraw = lambda change, why: _void_confirmation(project, change, why)
    results = [forge.sync_change(project, c, _forge_approve, _forge_reject, withdraw) for c in changes]
    lines = []
    for r in results:
        lines.append(f"{r['change']}：" + ({"approved": "记下了平台上的批准", "rejected": "记下了平台上的要求修改（驳回）",
                                           "withdrawn": "撤回了发布确认"}.get(r["decision"] or "", "没有新的决定")))
        lines += [f"  {n}" for n in r["notes"]]
    emit(args, {"changes": results}, "\n".join(lines) or "没有进行中的变更")
    return 1 if any(r["error"] for r in results) else 0


def _work_root() -> Path:
    """agent 所在的工作区。引擎启动会话时用 AIPM_WORK_ROOT 指定，不随会话里的 cd 改变；没有时按当前目录找。"""
    env = os.environ.get("AIPM_WORK_ROOT")
    return Path(env).resolve() if env else find_work_root()


def _hook_payload() -> dict:
    raw = sys.stdin.read()
    payload = json.loads(raw) if raw.strip() else {}
    return payload if isinstance(payload, dict) else {}


def _guard_who(role: str, payload: dict) -> guard.Who:
    work = _work_root()
    # 会话自己的临时文件（输出太长时 Claude Code 存成文件让模型读）在会话记录旁边以会话号命名的目录里
    extra = [Path(payload["transcript_path"]).parent / payload["session_id"]] \
        if payload.get("transcript_path") and payload.get("session_id") else []
    project = Project(find_project_root())
    return guard.Who(project, role, os.environ.get("AIPM_CHANGE"), os.environ.get("AIPM_TASK"),
                     work, Path(payload.get("cwd") or work), extra, os.environ.get("AIPM_UNIT") or None,
                     os.environ.get("AIPM_CANDIDATE") or None, os.environ.get("AIPM_DRAFT") or None, _discussion(project))


def _discussion(project: Project) -> bool | None:
    """这个会话是不是讨论（AIPM_DISCUSSION，第 30 节）：不是 None；是、而且讨论还开着（口令对得上、没过期）True；
    是、但讨论已经结束或过期了 False（守卫对它一律拒绝）。"""
    token = os.environ.get("AIPM_DISCUSSION")
    if not token:
        return None
    target = os.environ.get("AIPM_CHANGE") or os.environ.get("AIPM_CANDIDATE") or os.environ.get("AIPM_DRAFT")
    return discuss.live(project, target, token)


def _verdict(role: str, kind: str, target, reason: str | None) -> int:
    """hook 的退出码：放行 0；拒绝 2，原因和出路写到标准错误（Claude Code 把它交给模型）。"""
    if reason is None:
        return 0
    log = os.environ.get("AIPM_GUARD_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"{role} {kind} {' '.join(str(target).split())[:300]}: {reason}\n")
    print(reason, file=sys.stderr)
    return 2


def cmd_guard_write(args) -> int:
    """PreToolUse hook 的入口（Edit、Write、NotebookEdit）。放行返回 0；拒绝返回 2，并把原因和出路写到标准错误。"""
    role = os.environ.get("AIPM_ROLE")
    target = args.path
    try:
        if not target:
            tool_input = _hook_payload().get("tool_input") or {}
            target = tool_input.get("file_path") or tool_input.get("notebook_path")
        if not role or not target:
            return 0  # 不是引擎启动的 agent 会话，或这次调用不写文件
        project = Project(find_project_root())
        decision = permissions.decide(project, _work_root(), role,
                                      os.environ.get("AIPM_CHANGE"), os.environ.get("AIPM_TASK"), Path(target),
                                      os.environ.get("AIPM_UNIT") or None, os.environ.get("AIPM_CANDIDATE") or None,
                                      draft=os.environ.get("AIPM_DRAFT") or None, discussion=_discussion(project))
        reason = None if decision.allowed else decision.reason
    except Exception as e:  # 判定不了时，对 agent 会话一律拒绝
        if not role:
            return 0
        reason = f"aipm guard 无法判定这次写入，已拒绝：{e}"
    return _verdict(role, "write", target, reason)


def cmd_guard_bash(args) -> int:
    """PreToolUse hook 的入口（Bash）：每一条命令执行之前判定，默认拒绝。规则见 guard.py。"""
    role = os.environ.get("AIPM_ROLE")
    command = args.command
    try:
        payload = {} if command is not None else _hook_payload()
        if command is None:
            command = (payload.get("tool_input") or {}).get("command")
        if not role:
            return 0
        reason = guard.decide_bash(_guard_who(role, payload), command) if isinstance(command, str) \
            else "认不出要运行的命令，按拒绝处理。"
    except Exception as e:
        if not role:
            return 0
        reason = f"aipm guard 无法判定这条命令，已拒绝：{e}"
    return _verdict(role, "bash", command, reason)


def cmd_guard_read(args) -> int:
    """PreToolUse hook 的入口（Read、Glob、Grep）：只能读自己的工作区和系统临时目录。"""
    role = os.environ.get("AIPM_ROLE")
    tool_input: dict = {"file_path": args.path} if args.path else {}
    try:
        payload = {} if args.path else _hook_payload()
        tool_input = tool_input or payload.get("tool_input") or {}
        if not role:
            return 0
        reason = guard.decide_read(_guard_who(role, payload), str(payload.get("tool_name") or "Read"), tool_input)
    except Exception as e:
        if not role:
            return 0
        reason = f"aipm guard 无法判定这次读取，已拒绝：{e}"
    return _verdict(role, "read", tool_input, reason)


def review_lines(change: Change, status: dict) -> str:
    """aipm status 里的审查记录：当前阶段的那一种。代码审查对 test、e2e 不显示。"""
    kind = {"design": "spec", "architect": "plan", "develop": "code"}.get(status["stage"])
    return "".join(f"\n          {line}" for line in review.lines(change, kind, os.environ.get("AIPM_ROLE"))) if kind else ""


def _review_kind(args, change: Change) -> str:
    """不写 --kind 时按变更所在的阶段：design → spec，develop → code，其余 → plan（技术方案，原来唯一的一种）。"""
    if getattr(args, "kind", None):
        return args.kind
    return {"design": "spec", "develop": "code"}.get(change.status["stage"], "plan")


def cmd_review(args) -> int:
    """独立审查。逐条的结论、意见、回应都由引擎记录，谁能做什么由命令执行者的角色决定（第 16、22 节）。"""
    change = Project(find_project_root()).resolve_change(args.change)
    op, kind = args.review_command, _review_kind(args, change)
    role = os.environ.get("AIPM_ROLE")
    if kind == "code" and role in ("test", "e2e"):
        # 代码审查的记录里有审查者对实现的意见：test、e2e 看不到实现，也看不到它（第 22 节）。要它做的事在任务说明里
        raise AipmError(f"{role} 看不到代码审查的记录（里面可能有实现的内容）。审查要你补的测试已经写在你的任务说明里。")
    if op == "show":
        data = review.load(change, kind)
        emit(args, {"change_id": change.id, "kind": kind, **data, "stale": review.stale(change, data, kind),
                    "items": [{"id": i, "text": t} for i, t in review.items(change, kind)]},
             "\n".join(review.lines(change, kind, role)) or f"{change.id} 还没有{review.KINDS[kind]['what']}的审查记录。")
        return 0
    fields = {k: getattr(args, k, None) for k in ("id", "level", "text", "reason", "verdict", "evidence", "note", "owner", "to")}
    by = role or signing.human(change.project, args, "review", {"change": change.id, "op": op, "kind": kind, **fields})[0]
    if op == "request":
        notes = review.request(change, role, by, kind)
    elif op == "comment":
        notes = [f"已登记 {review.comment(change, role, by, args.level, args.text, kind, getattr(args, 'to', None))['id']}"]
    elif op == "respond":
        notes = [f"已回应 {review.respond(change, role, by, args.id, args.text, kind)['id']}"]
    elif op in ("resolve", "reopen"):
        item = review.resolve(change, role, by, args.id, args.reason, reopen=op == "reopen", kind=kind)
        notes = [f"{item['id']} → {item['status']}"]
    elif op == "verdict":
        v = review.verdict(change, role, by, args.id, args.verdict, args.evidence, args.note or "", kind, args.owner)
        notes = [f"{v['item']}：{review.VERDICTS[v['verdict']]}（依据 {v['evidence']}）"]
    else:
        notes = review.done(change, role, by, kind)
    emit(args, {"change_id": change.id, "kind": kind, "notes": notes, "review": review.load(change, kind)},
         f"{change.id}：" + "；".join(notes))
    return 0


def cmd_verify(args) -> int:
    """重新核对全部审批记录和人的动作日志的签名，以及流转记录（只追加、从记录重放的流转和状态一致）。
    供人和 CI 定期运行，发现被改动过的状态。"""
    project = Project(find_project_root())
    problems = [f"{cid}：{p}" for cid in project.change_ids() for p in gates.approval_problems(project.change(cid))[0]]
    problems += [f"人的动作日志 {p}" for p in signing.audit(project)]
    found, how = history.problems(project)
    problems += [f"流转记录 {p}" for p in found]
    mode = "已启用签名" if signing.enabled(project) else "未启用签名（approvals.signing: off），只核对了审批是否齐全"
    notes = [f"流转记录：{how}，并从记录重放了每个变更的流转、和 status.yaml 对照"]
    emit(args, {"signing": signing.enabled(project), "problems": problems, "history_problems": found, "history_checked": how},
         "\n".join([f"审批核对：{mode}", *notes, *problems] if problems else [f"审批核对：{mode}，没有发现问题", *notes]))
    return 1 if problems else 0


def cmd_archive(args) -> int:
    """把早于某个时间的只追加记录（流转记录、健康探测、事故、本机的用时记录）搬进只增不改的归档分段（第 25.5 节）。
    读的一方照样读得到，aipm verify 照样核对只追加。定时任务和人运行；角色会话不能运行。"""
    from . import archive
    _refuse_sessions("archive")
    project = Project(find_project_root())
    if args.before:
        try:
            maintain.parse_time(args.before)
        except ValueError:
            raise AipmError(f"--before 要写成 2026-01-01T00:00:00Z 这样的时间，现在是 {args.before}")
        before = args.before
    else:
        days = args.keep_days if args.keep_days is not None else ((project.config.get("archive") or {}).get("keep_days", 35))
        try:
            days = float(days)
        except (TypeError, ValueError):
            raise AipmError("aipm.yaml 的 archive.keep_days 要是天数")
        if days < 0:
            raise AipmError("保留的天数不能是负数")
        before = (maintain.parse_time(now()) - __import__("datetime").timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    done = archive.run(project, before)
    lines = [f"归档了 {before} 之前的记录：" + ("没有可以归档的" if not done else "")]
    lines += [f"  {d['name']}：{d['lines']} 行（{d['first_at']} 到 {d['last_at']}）→ {d['segment']}" for d in done]
    lines.append("aipm history、health report 照样读得到归档了的记录；aipm verify 照样核对只追加")
    emit(args, {"before": before, "archived": done}, "\n".join(lines))
    return 0


def cmd_doctor_isolation(args) -> int:
    """操作系统级的隔离的自检（第 26 节）：在当前配置的隔离里真的去读私钥、读写状态、写 aipm.yaml、读写别的工作区、连网络，
    逐项报告挡住了没有。结果写进 .aipm/isolation/selftest.json，mode: required 时它决定放不放行。角色会话不能运行。"""
    if os.environ.get("AIPM_ROLE"):
        raise AipmError(f"当前会话的角色是 {os.environ['AIPM_ROLE']}。aipm doctor isolation 是人的命令，agent 会话不能运行。")
    project = Project(find_project_root())
    conf = isolation.settings(project)
    preview = None if conf["configured"] else isolation.defaults(project)
    purposes = [args.purpose] if args.purpose else list(isolation.PURPOSES)
    results = [isolation.selftest(project, p, preview) for p in purposes]
    isolation.forget()
    head = []
    if preview is not None:
        head.append("aipm.yaml 没有 isolation 这一节：检查命令和会话现在都不在隔离里（行为和以前一样）。"
                    "下面按开启之后的默认规则（mode: warn、自动选机制）试了一遍，结果不写缓存。开启办法见 docs/design/isolation.md")
    else:
        head.append(f"isolation.mode: {conf['mode']}，mechanism: {conf['mechanism']}")
    ok = all(r["ok"] for r in results)
    notes = []
    if "session" in purposes:  # Claude Code 自己的命令沙箱和引擎的隔离套不到一起：不在自检的缓存里，每次都看
        fits, note = isolation.claude_sandbox_note(project, preview or conf)
        ok = ok and fits
        notes = [note] if note else []
        hint = isolation.claude_config_note()  # 配置目录里引擎不认识的条目：只提示
        notes += [hint] if hint else []
    tail = ("结论：通过，" + ("检查命令和会话会在隔离里运行" if preview is None else "开启之后能在隔离里运行")) if ok else (
        "结论：没通过。" + ("mode: required 时检查命令的闸门失败、归人，会话不启动；mode: warn 时照常运行，各处写明“没有隔离”"
                         if preview is None else "开启之后按 mode 处理"))
    emit(args, {"configured": preview is None, "mode": conf.get("mode"), "ok": ok, "results": results, "claude_sandbox": notes,
                "claude_config_unknown": isolation.claude_config_unknown() if "session" in purposes else []},
         "\n".join(head + [isolation.report(r) for r in results] + notes + [tail]))
    return 0 if ok else 1


def cmd_doctor_signing(args) -> int:
    """签名密钥能不能用（03-workbench.md 第 2 节的环境检查、第 7 节“签名密钥用不了”）：用 --key 或 AIPM_SIGNING_KEY 的密钥
    签一份不记录的内容（和 aipm new --draft 动手之前的核对一样，signing.preflight），看它登记的是谁、能做什么。
    只读：不写审计日志、不写流转记录、不改状态。签名不了、没登记时退出码 1，原因在 problem。"""
    if os.environ.get("AIPM_ROLE"):
        raise AipmError(f"当前会话的角色是 {os.environ['AIPM_ROLE']}。aipm doctor signing 是人的命令，agent 会话不能运行。")
    project = Project(find_project_root())
    enabled = signing.enabled(project)
    key = getattr(args, "key", None) or os.environ.get("AIPM_SIGNING_KEY") or None
    data = {"enabled": enabled, "approvers": [], "key": key, "ok": False, "name": None, "can": [], "problem": None}
    try:
        registered = signing.approvers(project)  # 名单写得不对时这里就报出来
        data["approvers"] = [a["name"] for a in registered]
        if enabled:
            who = signing.preflight(project, args, [])
            can = next((a.get("can") for a in registered if a.get("name") == who), None)
            data.update(ok=True, name=who, can=list(can) if isinstance(can, list) else ["all"])
        else:
            data.update(ok=True, problem=None)
    except AipmError as e:
        data["problem"] = str(e)
    if not enabled:
        text = "approvals.signing 是 off：人的操作不签名（只用于试用）。"
    elif data["ok"]:
        text = f"签名可以用：密钥 {key} 登记的是 {data['name']}（能做：{'、'.join(map(str, data['can']))}）。"
    else:
        text = f"签名用不了：{data['problem']}"
    emit(args, data, text)
    return EXIT_OK if data["ok"] else EXIT_NO


def cmd_upgrade(args) -> int:
    """新版本的引擎和这个项目差了什么（第 25.8 节）。只说明，不改项目的文件；新模板放进 .aipm/upgrade/ 让人合并。"""
    from . import upgrade
    _refuse_sessions("upgrade")
    project = Project(find_project_root())
    r = upgrade.report(project, args.gates)
    emit(args, r, upgrade.text(r))
    return 0


def cmd_history(args) -> int:
    """流转记录原样列出：一个变更，连同顺着引用串起来的来源信号、候选、变更请求、事故和修复变更；不给 --change 时是全部。
    只是把数据列出来供人和测试核对，不汇总。"""
    project = Project(find_project_root())
    rows = history.read(project)
    if args.change:
        if args.change not in project.change_ids() and not any(e.get("change") == args.change for e in rows):
            raise AipmError(f"变更 {args.change} 不存在。")
        data = history.chain(rows, args.change)
    else:
        unrecorded = {}
        for cid in project.change_ids():
            mine = [e for e in rows if e.get("change") == cid]
            if not any(e.get("type") == "created" and e.get("v") for e in mine):
                unrecorded[cid] = mine[0]["at"] if mine else None
        data = {"change": None, "changes": project.change_ids(), "objects": [], "unrecorded_before": unrecorded, "events": rows}
    lines = []
    if args.change:
        others = [c for c in data["changes"] if c != args.change]
        lines.append(f"{args.change} 的流转记录" + (f"，串起来的变更：{'、'.join(others)}" if others else "")
                     + (f"；信号、候选、变更请求：{'、'.join(data['objects'])}" if data["objects"] else ""))
    for cid, first in data["unrecorded_before"].items():
        lines.append(f"（{cid} 在 {first} 之前的流转没有记录：这个变更在引入流转记录之前就有了，之前的不补）" if first else
                     f"（{cid} 没有任何流转记录：这个变更在引入流转记录之前就有了，之后也没有变化）")
    for e in data["events"]:
        obj = e.get("subject") or e.get("change") or "项目"
        lines.append(f"{e.get('at')}  {obj:<16} {history.who_text(e):<14} {history.describe(e)}")
    emit(args, data, "\n".join(lines) if data["events"] or lines else "还没有任何流转记录。")
    return 0


def cmd_develop_start(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    infos = develop.start(change)
    lines = [f"{change.id}：develop 工作区"]
    for i in infos:
        env = " ".join(f"{k}={v}" for k, v in i["env"].items())
        label = i["unit"] if i["unit"] == i["role"] else f"{i['unit']}（{i['role']}，{units.CLASS_TEXT[i['class']]}）"
        lines += [f"  {label:<5} {'新建' if i['created'] else '已存在'}  {i['path']}",
                  f"        分支 {i['branch']}，任务 {', '.join(i['tasks'])}",
                  f"        启动 agent 时设置：{env}"]
    lines.append("每个 agent 在各自的工作区里工作，提交信息带任务 ID，完成后运行 aipm task done <任务>。")
    emit(args, {"change_id": change.id, "worktrees": infos}, "\n".join(lines))
    return 0


def cmd_develop_merge(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    notes = develop.merge(change)
    emit(args, {"change_id": change.id, "notes": notes},
         f"{change.id}：" + "；".join(notes) + "\n下一步：aipm check，通过后 aipm submit")
    return 0


def _set_task(args, new: str) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    develop.require_develop(change)
    task = next((t for t in (change.trace or {}).get("tasks") or [] if t["id"] == args.task), None)
    if task is None:
        raise AipmError(f"{change.id} 没有任务 {args.task}。")
    role = os.environ.get("AIPM_ROLE")
    owner = units.of_task(change.trace, args.task)
    if role:  # 会话只能改自己单元的任务（审查报告 G1）：角色要对得上，单元也要对得上（没写单元时按旧写法就是角色）
        mine = units.session_unit(change.trace, role, os.environ.get("AIPM_UNIT") or None)
        if owner is None:
            raise AipmError(f"{args.task} 不属于追溯链里的任何工作单元，没有会话能改它的状态。")
        if mine is None or mine.id != owner.id:
            raise AipmError(f"{args.task} 是 {owner.id} 的任务（工作单元 {owner.id}，角色 {owner.role}），当前会话的角色是 {role}"
                            + (f"、单元是 {os.environ.get('AIPM_UNIT')}" if os.environ.get("AIPM_UNIT") else "")
                            + "。只能改自己单元的任务。")
    if not role:  # 人可以改任何单元的任务：要签名
        signing.human(change.project, args, "task", {"change": change.id, "task": args.task, "status": new})
    with change.locked_status() as status:
        entry = status["tasks"].setdefault(args.task, {"status": "pending", "blocked_by": None})
        if entry["status"] == "blocked":
            raise AipmError(f"{args.task} 被 {entry.get('blocked_by')} 阻塞，不能改状态。")
        entry["status"] = new
        left = sorted(t for t, v in status["tasks"].items() if v["status"] != "done")
    text = f"{change.id}：{args.task} → {new}。" + (f"剩余：{', '.join(left)}" if left else "全部任务已完成，可以运行 aipm develop merge")
    emit(args, {"change_id": change.id, "task": args.task, "status": new, "remaining": left}, text)
    return 0


def cmd_task_start(args) -> int:
    return _set_task(args, "in_progress")


def cmd_task_done(args) -> int:
    return _set_task(args, "done")


def cmd_develop_sync(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    develop.require_develop(change)
    notes = develop.sync(change) or ["各工作区已是最新"]
    emit(args, {"change_id": change.id, "notes": notes}, f"{change.id}：" + "；".join(notes))
    return 0


def _who(args) -> str:
    """操作者：agent 会话用角色名，人用 --by 或 git 用户名。只用于不需要人的权威的命令。"""
    return os.environ.get("AIPM_ROLE") or _actor(args)


def _cr_line(c: dict) -> str:
    flag = "（需人裁决）" if c["requires_human"] and c["status"] in ("open", "under_review") else ""
    return f"{c['id']}  {c['level']:<7} {c['status']:<12} {c['target']:<9} {c['claim']}{flag}"


def _emit_cr(args, change, c: dict, notes: list[str]) -> None:
    emit(args, {"change_id": change.id, "cr": c, "notes": notes},
         "\n".join([f"{change.id}：{_cr_line(c)}", *[f"  {n}" for n in notes]]))


def cmd_cr_new(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    evidence = []
    for item in args.evidence or []:
        ref, sep, quote = item.partition("::")
        if not sep or not ref.strip() or not quote.strip():
            raise AipmError(f"证据的格式是 '出处::原文'，收到的是：{item}")
        evidence.append({"ref": ref.strip(), "quote": quote.strip()})
    c, notes = crs.new(change, raised_by=os.environ.get("AIPM_ROLE") or "human", target=args.target,
                       tasks=args.task or [], claim=args.claim, evidence=evidence, proposed=args.proposed,
                       touches=args.touches or [], test_id=args.test, compatible=args.compatible)
    if c["level"] == "dispute" and not c["requires_human"]:
        notes.append(f"下一步：aipm cr brief {c['id']} 准备仲裁材料")
    _emit_cr(args, change, c, notes)
    return 0


def cmd_cr_list(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    items = crs.all_crs(change)
    if not args.all:
        items = [c for c in items if c["status"] in crs.UNRESOLVED]
    emit(args, {"change_id": change.id, "change_requests": items},
         "\n".join(_cr_line(c) for c in items) if items else "没有未关闭的变更请求。")
    return 0


def cmd_cr_show(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    c = crs.load(change, args.cr)
    lines = [_cr_line(c), f"  提出：{c['raised_by']}，阻塞任务：{', '.join(c['blocking_tasks']) or '无'}",
             *[f"  证据 {e['ref']}：{e['quote']}" for e in c["evidence"]], f"  建议：{c['proposed_change']}"]
    if c.get("arbitration"):
        lines.append(f"  仲裁：{c['arbitration']['verdict']}，{c['arbitration']['reasoning']}")
    if c.get("resolution"):
        lines.append(f"  裁决：{c['resolution']['decision']}（{c['resolution']['decided_by']}）{c['resolution']['reason']}")
    emit(args, {"change_id": change.id, "cr": c}, "\n".join(lines))
    return 0


def cmd_cr_brief(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    path = crs.brief(change, args.cr)
    env = {"AIPM_ROLE": "arbiter", "AIPM_CHANGE": change.id, "AIPM_STATE_ROOT": str(change.project.root)}
    emit(args, {"change_id": change.id, "cr": args.cr, "path": str(path), "env": env},
         f"仲裁材料：{path}\n在这个目录里启动 arbiter，设置：" + " ".join(f"{k}={v}" for k, v in env.items()))
    return 0


def cmd_cr_arbitrate(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    discuss.refuse_if_open(change.project, change.id, "裁决测试争议")  # 裁决会让变更离开暂停（第 30 节）
    by, _ = _role_or_human(args, change.project, "cr", {"change": change.id, "cr": args.cr, "op": "arbitrate",
                                                        "verdict": args.verdict, "reasoning": args.reasoning})
    c, notes = crs.arbitrate(change, args.cr, verdict=args.verdict, cited=args.cite or [],
                             reasoning=args.reasoning, retarget=args.retarget, by=by)
    _emit_cr(args, change, c, notes)
    return 0


def cmd_cr_resolve(args) -> int:
    reason = " ".join((args.reason or "").split())
    if not reason:  # 同意和不同意都要写理由（03-workbench.md 9.13：界面上同意时客户端带一句固定的说明）
        raise AipmError(f"裁决变更请求要写理由（--reason \"<理由>\"），{'同意' if args.accept else '不同意'}都一样："
                        "理由随签名记下，提出的角色和以后看记录的人据此知道为什么。"
                        f"例如 aipm cr resolve {args.cr} {'--accept' if args.accept else '--reject'} --reason \"<理由>\"")
    args.reason = reason
    change = Project(find_project_root()).resolve_change(args.change)
    discuss.refuse_if_open(change.project, change.id, "裁决变更请求")  # 裁决会让变更离开暂停或退回上游（第 30 节）
    by, signed = _role_or_human(args, change.project, "cr", {"change": change.id, "cr": args.cr, "op": "resolve",
                                                             "accept": args.accept, "reason": args.reason})
    c, notes = crs.resolve(change, args.cr, accept=args.accept, reason=args.reason, by=by, signed=signed,
                           redo_tasks=args.redo_task or [], redo_tests=args.redo_test or [])
    _emit_cr(args, change, c, notes)
    return 0


def cmd_cr_apply(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    by, signed = _role_or_human(args, change.project, "cr", {"change": change.id, "cr": args.cr, "op": "apply"})
    c, notes = crs.apply(change, args.cr, by=by, signed=signed)
    _emit_cr(args, change, c, notes)
    return 0


def cmd_test_result(args) -> int:
    """记录一次测试结果。连续失败的次数超过上限后，dev 不能再继续改，只能提出争议或转人工。"""
    change = Project(find_project_root()).resolve_change(args.change)
    develop.require_develop(change)
    if args.test not in {t["id"] for t in (change.trace or {}).get("tests") or []}:
        raise AipmError(f"{change.id} 没有测试 {args.test}。")
    limit = (change.project.config.get("thresholds") or {}).get("test_fix_attempts", 3)
    exhausted, note = False, ""
    with change.locked_status() as status:
        entry = status["tests"].setdefault(args.test, {"status": "pending", "fix_attempts": 0, "disputes": 0})
        if entry["status"] == "disputed":
            raise AipmError(f"{args.test} 正在争议中，等仲裁结论。")
        if args.result == "pass":
            # “测试已核对通过”（passing）只由引擎在 V7 通过时写，V8 和报告都把它当真。这里只结束连续失败的计数
            if entry["status"] == "failing":
                entry["status"] = "pending"
            note = "记为一次通过，连续失败的计数中断。“已核对通过”只由引擎在出 develop 阶段、V7 逐个核对通过时记录"
        else:
            if entry["status"] == "failing":
                entry["fix_attempts"] += 1  # 第一次失败不算修复尝试
            entry["status"] = "failing"
            note = f"失败，已尝试修复 {entry['fix_attempts']}/{limit} 次"
            if entry["fix_attempts"] >= limit:
                exhausted = True
                if entry.get("reset_used"):
                    handoff.pause(change.project, change.id, f"{args.test} 的修复次数两次用完", gate=handoff.TEST_FIX, status=status,
                                  quote=f"{args.test} 连续失败，修复已尝试 {entry['fix_attempts']} 次（上限 {limit}）；仲裁已判过代码错，次数重置过一次")
                    note += "。仲裁已判过代码错，次数再次用完，变更暂停，等人处理（aipm resume / aipm regress / aipm cancel）"
                else:
                    note += f"。次数已用完：不要继续修改。认为测试有错就提出争议（aipm cr new --target test --test {args.test} ...），否则交给人处理"
        result = dict(entry)
    emit(args, {"change_id": change.id, "test": args.test, "exhausted": exhausted, **result}, f"{change.id}：{args.test} {note}")
    return 0


def _human_change(args, action: str, wait: str | None = None, **payload) -> tuple[Change, str]:
    """人的命令：拒绝 agent，确定变更，签名。wait：讨论开着时不做（先结束讨论，第 30 节），值是给人看的“现在不能 …”。"""
    _refuse_agents()
    change = Project(find_project_root()).resolve_change(args.change)
    if action in ("regress", "cancel"):
        _refuse_while_releasing(change)
    if wait:
        discuss.refuse_if_open(change.project, change.id, wait)
    return change, signing.human(change.project, args, action, {"change": change.id, **payload})[0]


def _reset_and_regress(change: Change, status: dict, to_stage: str, by: str, reason: str) -> list[str]:
    """退回到更早的阶段：关闭未决的变更请求，重置任务和测试，作废之后阶段的审批。"""
    closed = []
    for c in crs.all_crs(change):
        if c["status"] in crs.UNRESOLVED:
            c["status"] = "rejected"
            c["resolution"] = {"decision": "rejected", "decided_by": by, "decided_at": now(),
                               "reason": f"变更退回 {to_stage}：{reason}"}
            crs.save(change, c)
            closed.append(c["id"])
    for t in status["tasks"].values():
        t.update(status="pending", blocked_by=None)
    for t in status["tests"].values():
        t.update(status="pending", fix_attempts=0)
    status["change_requests"] = {"open": [], "l2_plus_count": 0}
    status.pop("rework", None)
    crs.regress(change, status, to_stage, by, reason)
    return closed


def _change_lane(change: Change, status: dict, new: str, by: str, reason: str) -> list[str]:
    if handoff.suspended(status):  # 暂缓期间只能恢复或废弃：改通道可能引起退回，退回会让角色重新开工
        raise AipmError(handoff.suspended_hint(change.id, status) + "。通道在恢复之后再改")
    old = status["lane"]
    target = lanes.stage_after_lane_change(change, status, old, new)
    status["lane"] = new
    status["lane_history"].append({"lane": new, "at": now(), "by": by, "reason": reason})
    notes = [f"通道 {old} → {new}"]
    if target != status["stage"]:
        _reset_and_regress(change, status, target, by, f"通道改为 {new}")
        notes.append(f"退回 {target} 阶段，任务重置")
        if old in lanes.LITE_LANES and change.project.lanes[new].get("intent_template") == "intent.md":
            notes.append("intent.md 是简版，需要按完整模板重写（templates/change/intent.md）")
    return notes


def cmd_deploy_ready(args) -> int:
    """供 CI 的发布作业调用：这个提交是否已被人确认发布。只有引擎状态和变更请求的后续提交不影响结论。"""
    project = Project(find_project_root())
    change = project.resolve_change(args.change)
    target = release.target(change, args.commit)
    if target is None:
        raise AipmError(f"找不到提交 {args.commit or change.status['branch']}。")
    ok, why, _ = release.ready(change, target)
    emit(args, {"change_id": change.id, "ready": ok, "commit": target, "reason": why},
         f"{change.id}：{'可以发布' if ok else '不能发布'}。{why}")
    return 0 if ok else 1


def cmd_deploy_show(args) -> int:
    """发布审核单：要发布（或发布了）的提交、那个提交里的发布方案、改动的大小、现在算不算在线上。只读。"""
    data = release.sheet(Project(find_project_root()).resolve_change(args.change))
    plan, conf = data["plan"] or {}, data["confirmation"]
    lines = [f"{data['change_id']}  {data['stage']} / {data['state']}  提交 {(data['commit'] or '—')[:10]}"
             + (f"（{conf['by']} 在 {conf['at']} 确认）" if conf else "（还没确认）")]
    lines += [f"  {name}：{plan[key]['command']}" for key, name in (("deploy", "发布"), ("verify", "发布后检查"), ("rollback", "回滚"))
              if (plan.get(key) or {}).get("command")]
    lines += [f"  {data['problem']}"] if data["problem"] else []
    emit(args, data, "\n".join(lines))
    return 0


def _refuse_while_releasing(change: Change) -> None:
    """发布命令正在执行：撤回、退回、暂缓、取消、回滚都等它有结果（它失败时会自己回滚）。"""
    if release.deploying(change):
        raise release.ReleaseBusy(release.busy_text(change))


def _escalate(project: Project, change: Change, reason: str, detail: str) -> dict:
    """回滚失败：线上仍然是坏的，又退不回去。记一条事故信号，立即建一个紧急 hotfix 交给 AI 处理。"""
    with history.engine(f"{change.id} 回滚失败，引擎自动发起紧急处理"):
        sig = maintain.ingest(project, type="incident", source="engine", change=change.id, severity="high",
                              summary=f"{change.id} 回滚失败，线上仍处于故障状态。回滚原因：{reason}。{detail.splitlines()[0]}")
        created = _create_change(argparse.Namespace(
            title=f"紧急：{change.status['title']} 回滚失败", origin="incident", ref=[sig["id"]], lane="hotfix",
            reason=f"{change.id} 回滚失败，引擎自动发起", by="engine",
            rollback="attempted", scope=None, test_path=None, auto=True))
    hook_ok = incident.notify_urgent(project, created["change_id"], sig["id"], f"{change.id} 回滚失败，线上仍处于故障状态")
    return {"signal": sig["id"], "hotfix": created["change_id"], "hook_ok": hook_ok}


def _rollback(project: Project, change: Change, by: str, reason: str, sig: str | None = None) -> tuple[bool, list[str], dict | None]:
    ok, detail = release.rollback(change, by, reason, sig)  # 事故引起的回滚：事故信号就是给人的提醒，不另发
    agents.log_event(project, "rollback", change=change.id, ok=ok, by=by, why=reason, incident=sig)
    if ok:
        return True, [f"{change.id} 已回滚：{detail}", f"{change.id} 回到 deploy 阶段并暂停，不再算已发布",
                      *incident.after_rollback(project, change, sig)], None
    urgent = _escalate(project, change, reason, detail)
    notes = [f"{change.id} 回滚失败：{detail}",
             f"已记录事故 {urgent['signal']}，并建立紧急变更 {urgent['hotfix']}（hotfix 通道）",
             f"下一步：aipm hotfix scope --change {urgent['hotfix']} --scope <实现文件> --test-path <回归测试>，然后 aipm develop start"]
    if urgent["hook_ok"] is None:
        notes.append("没有配置 monitoring.on_urgent，需要人来启动处理")
    elif not urgent["hook_ok"]:
        notes.append("monitoring.on_urgent 配置的命令执行失败，需要人来启动处理")
    return False, notes, urgent


def _release(project: Project, change: Change, by: str) -> tuple[bool, list[str], dict | None]:
    """拿着发布锁执行（release.executing）：同一个变更同时只有一次发布在执行。"""
    with release.executing(change, by):
        return _release_held(project, change, by)


def _release_held(project: Project, change: Change, by: str) -> tuple[bool, list[str], dict | None]:
    """执行被确认的发布方案（调用方已经核对过 release.ready）。发布命令成功、发布后检查通过才算已发布：
    这时才离开 deploy（_mark_released）。失败时立即回滚，变更停在 deploy 并暂停；回滚也失败则自动发起紧急处理。"""
    via = "policy" if (release.approved_release(change.status) or {}).get("via") == "policy" else "human"
    ok, notes = release.deploy(change, by)
    sig = (change.status.get("incident") or {}).get("signal")
    agents.log_event(project, "release", change=change.id, ok=ok, by=by, via=via, incident=sig)
    urgent = None
    if ok:
        notes += _mark_released(change)
        # 发布命令成功之后才推主干，只推被发布的提交、只能快进；推不上去如实写在这里，之后的命令会再推（第 21 节）
        try:
            notes += remote.push_trunk(project) if remote.enabled(project) else []
        except AipmError as e:  # 已经发布了：推不上去不改变发布的结果
            notes.append(f"主干没推上去：{e}。之后的引擎命令会再推")
        if (change.lane.get("followup") or {}).get("postmortem_candidate"):
            cand = maintain.open_postmortem(project, change, by="engine")
            notes.append(f"已起草复盘 {cand['id']}，需要在 {cand['due_at']} 之前处理，否则不能再开新的 hotfix")
        if sig:  # 事故的修复：记下上线时间，马上探测一次，正常就算确认可用
            deployed = release.last_deploy(change.status)
            incident.released(project, change, deployed["at"] if deployed else now(), via)
            notes += _confirm_fix(project, change)
    else:
        rolled, more, urgent = _rollback(project, change, by, "发布失败")
        notes += more
    notes += workspace.sweep(project)  # 完成了的变更（没有 maintain 阶段的通道）发布进了主干：现在可以清理
    return ok, notes, urgent


def _confirm_fix(project: Project, change: Change) -> list[str]:
    """修复刚发布：探测一次。正常就确认可用；不正常不在这里判定事故，交给定时的健康探测（连续失败到阈值时回滚并交给人）。"""
    if not (health.settings(project).get("command") or "").strip():
        return ["没有配置健康探测（monitoring.health.command）：确认不了修复上线后可用，事故的结局停在“修复中”，"
                "aipm health report 里超过目标就算超时。配好探测之后，第一次探测正常、线上是这个修复时确认"]
    item = health.probe(project)
    if item["ok"]:
        return incident.confirm(project, change.id, item["at"])
    return [f"修复发布之后探测不通过（{item['detail']}）：由定时的健康探测判定，连续失败到阈值时回滚并交给人"]


def cmd_deploy_run(args) -> int:
    """执行被确认的发布方案。发布或发布后检查失败时立即回滚；回滚也失败则自动发起紧急处理。"""
    _refuse_agents()
    project = Project(find_project_root())
    change = project.resolve_change(args.change)
    status = change.status
    if handoff.suspended(status):
        raise AipmError(handoff.suspended_hint(change.id, status) + "。发布确认在恢复时重新核对，仍然有效才回到等待发布")
    if (status["stage"], status["state"]) != ("deploy", "awaiting_release"):
        hint = "被回滚后暂停的变更先 aipm resume（发布确认仍然有效时回到等待发布）" if status["state"] == "blocked" else \
            "发布确认之后（aipm approve，或按策略确认）才能发布"
        raise AipmError(f"{change.id} 当前是 {status['stage']} / {status['state']}，不在等待发布的状态。{hint}")
    _refuse_while_releasing(change)  # 在核对之前：核对不过会作废确认，不能作废正在执行的那一次的
    target = release.target(change) if project.uses_git else None
    with history.gate_purpose("release_recheck"):  # 按策略确认的：发布之前在这个提交上重新运行的闸门记进流转记录
        ok, why, _ = release.ready(change, target) if target else (False, "不在 git 仓库里，或找不到要发布的提交", None)
    if not ok:
        if target and release.confirmation(status):  # 确认本身用不了了：不只是报错，把状态改对
            raise AipmError(f"{change.id} 不能发布：{why}\n" + _void_confirmation(project, change, why))
        raise AipmError(f"{change.id} 不能发布：{why}")
    by = signing.human(project, args, "deploy", {"change": change.id, "commit": target})[0]
    ok, notes, urgent = _release(project, change, by)
    emit(args, {"change_id": change.id, "deployed": ok, "notes": notes, "urgent": urgent}, "\n".join(notes))
    return 0 if ok else 1


def _auto_release(project: Project, change: Change) -> dict:
    """调度器执行引擎按策略确认的发布。发布之前在要发布的提交上把条件重新判定一遍；不满足就转给人确认，用 on_urgent 通知。"""
    if release.deploying(change):
        return {"ok": False, "skipped": release.busy_text(change)}
    target = release.target(change)
    with history.gate_purpose("release_recheck"):
        ok, why, _ = release.ready(change, target) if target else (False, "找不到要发布的提交", None)
    if not ok:
        return {"ok": False, "handed_off": True, "note": _void_confirmation(project, change, f"按策略自动发布之前的核对不通过：{why}")}
    ok, notes, _ = _release(project, change, "engine")
    return {"ok": ok, "handed_off": True, "note": "\n".join(notes)}


def _void_confirmation(project: Project, change: Change, why: str) -> str:
    """发布确认再也用不了（等下去也不会好）：作废它，回到 deploy 的进行中，之后照常跟上主干、重新过闸门、重新确认。
    事故的修复：之后的确认只能由人做（policy 的 first_attempt），通知人。返回说明。"""
    with history.engine(f"发布确认作废：{why}"):  # 引擎的决定，不论是在谁的命令里发现的
        release.void(change, why)
    sig = (change.status.get("incident") or {}).get("signal")
    agents.log_event(project, "release_voided", change=change.id, incident=sig, why=why[:300])
    note = f"{change.id} 的发布确认作废，回到 deploy 的进行中，跟上主干、重新过闸门之后重新确认：{why}"
    if sig:
        incident.notify_urgent(project, change.id, sig, note + "。这是事故的修复，之后的发布要人确认")
        note += "。这是事故的修复，之后的发布要人确认，已运行 on_urgent"
    return note


def cmd_rollback_run(args) -> int:
    """执行被确认的发布方案里的回滚命令。回滚失败时自动发起紧急处理。"""
    _refuse_agents()
    project = Project(find_project_root())
    change = project.resolve_change(args.change)
    _refuse_while_releasing(change)
    by = signing.human(project, args, "rollback", {"change": change.id, "reason": args.reason})[0]
    ok, notes, urgent = _rollback(project, change, by, args.reason)
    emit(args, {"change_id": change.id, "rolled_back": ok, "notes": notes, "urgent": urgent}, "\n".join(notes))
    return 0 if ok else 1


def cmd_hotfix_scope(args) -> int:
    """给引擎自动发起的紧急 hotfix 划定范围：允许改哪些实现文件，回归测试放在哪里。"""
    role = os.environ.get("AIPM_ROLE")
    if role and role != "architect":
        raise AipmError(f"范围由 architect 或人划定，当前会话的角色是 {role}。")
    change = Project(find_project_root()).resolve_change(args.change)
    if not role:
        signing.human(change.project, args, "hotfix", {"change": change.id, "scope": args.scope, "test_path": args.test_path})
    with change.locked_status() as status:
        trace = change.trace or {}
        if change.lane["stages"][0] != "develop" or status["stage"] != "develop":
            raise AipmError(f"{change.id} 不是处于 develop 阶段的 hotfix。")
        if trace.get("tasks"):
            raise AipmError(f"{change.id} 已经划定过范围。需要调整请提变更请求。")
        trace["tasks"] = [{"id": "T-01", "role": "dev", "covers": ["AC-1"], "scope": args.scope, "depends_on": []},
                          {"id": "T-02", "role": "test", "covers": ["AC-1"], "scope": [args.test_path], "depends_on": []}]
        trace["tests"] = [{"id": "TS-01", "kind": "unit", "verifies": ["AC-1"], "task": "T-02", "path": args.test_path, "baseline": "fail"}]
        dump_yaml(trace, change.path("trace.yaml"))
        status["tasks"] = {t["id"]: {"status": "pending", "blocked_by": None} for t in trace["tasks"]}
        status["tests"] = {"TS-01": {"status": "pending", "fix_attempts": 0, "disputes": 0}}
    emit(args, {"change_id": change.id, "scope": args.scope, "test_path": args.test_path},
         f"{change.id}：范围已划定。下一步：在 {change.workspace} 里提交 changes/{change.id}/trace.yaml，然后运行 aipm develop start --change {change.id}")
    return 0


def cmd_outcome_set(args) -> int:
    """人记录一条不可度量的成功标准是否达成。"""
    _refuse_agents()
    project = Project(find_project_root())
    change = project.resolve_change(args.change)
    by = signing.human(project, args, "outcome", {"change": change.id, "criterion": args.criterion, "verdict": args.verdict, "note": args.note})[0]
    status, signal_id = maintain.set_outcome(project, change, args.criterion, args.verdict, args.note, by)
    left = [w["id"] for w in maintain.pending_evaluations(change)]
    text = f"{change.id}：{args.criterion} 记为 {args.verdict}。"
    if signal_id:
        text += f"已生成信号 {signal_id}，进入候选池。"
    text += f"还在等待评估：{', '.join(left)}" if left else "全部成功标准都有结论，变更已关闭。"
    text += "".join(f"\n{n}" for n in workspace.close(change))
    emit(args, {"change_id": change.id, "outcome": status["outcome"], "state": status["state"], "signal": signal_id}, text)
    return 0


def cmd_outcome_show(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    status = change.status
    outcome = status.get("outcome")
    if not outcome:
        raise AipmError(f"{change.id} 的观察期还没有结束，没有结论。")
    lines = [f"{change.id}：{status['state']}"] + [f"  {k}  {v}" for k, v in outcome["criteria"].items()]
    waiting = maintain.pending_evaluations(change)
    if waiting:
        lines.append(f"等待人工评估（时限 {outcome.get('evaluate_by')}）：")
        for w in waiting:
            lines += [f"  {w['id']}  {w['statement']}", f"      判断方式：{w['how']}", f"      评估人：{w['by']}，评估时间：{w['when']}",
                      f"      记录结论：aipm outcome set {w['id']} met|not_met --note \"...\""]
    emit(args, {"change_id": change.id, "state": status["state"], "outcome": outcome, "awaiting": waiting}, "\n".join(lines))
    return 0


def cmd_contract_diff(args) -> int:
    """契约相对某个提交的不兼容改动，以及实现与契约是否一致。"""
    project = Project(find_project_root())
    change = project.resolve_change(args.change)
    rev = args.base or lanes.fork_point(change)
    if rev is None:
        raise AipmError("找不到对比的起点。用 --base 指定一个提交，或确认主干分支存在。")
    found = contracts.compare(change, rev)
    breaking = {f.label: f.problems for f in found}
    known, _ = contracts.kinds(project)
    lines = [f"{change.id}：契约相对 {rev[:8]} 的改动（契约种类：" +
             "、".join(k.name + ("" if k.checked else "［没有兼容性核对，改动一律按不兼容处理］") for k in known) + "）"]
    lines += [f"  {'判定不了，按不兼容处理' if f.undetermined else '不向后兼容'} {f.label}：{item}" for f in found for item in f.problems] \
        or ["  没有不向后兼容的改动"]
    problems, notes = ([], [])
    if args.conformance:
        problems, notes = contracts.conformance(change)
        lines += [f"  不一致：{p}" for p in problems] + [f"  {n}" for n in notes]
    emit(args, {"change_id": change.id, "base": rev, "breaking": breaking,
                "undetermined": [f.label for f in found if f.undetermined], "kinds": [k.name for k in known],
                "conformance_problems": problems, "notes": notes}, "\n".join(lines))
    return 1 if problems else 0


def _config_root(project: Project, change_id: str | None) -> Path | None:
    """回归针对哪一份 AI 配置：指定了变更就是它工作区里的那份（它要发布的），否则是主检出里的。"""
    return project.change(change_id).workspace if change_id else None


def cmd_eval_run(args) -> int:
    project = Project(find_project_root())
    tasks = evals.load_tasks(project, smoke=args.smoke, only=args.task)
    if args.smoke and not tasks:
        raise AipmError("aipm.yaml 的 evals.smoke 里没有列出任何任务。")
    result = evals.run(project, tasks, args.runs, smoke=args.smoke, root=_config_root(project, args.change))
    lines = [f"AI 配置回归：{len(result['tasks'])} 个任务，每个 {result['runs_per_task']} 次"]
    for task_id, r in result["tasks"].items():
        base = f"，基线 {r['baseline']}" if r["baseline"] is not None else ""
        lines.append(f"  {task_id}  {r['pass_count']}/{result['runs_per_task']}{base}")
        seen = []
        for run in r["runs"]:
            seen += [f for f in run["failures"] if f not in seen]
        lines += [f"      {f}" for f in seen]
    lines.append(f"通过率 {result['pass_rate']}（要求 {result['min_pass_rate']}）")
    lines += [f"退步：{x}" for x in result["regressions"]]
    lines.append("结论：" + ("达标" if result["passed"] else "未达标"))
    emit(args, result, "\n".join(lines))
    return 0 if result["passed"] else 1


def cmd_eval_status(args) -> int:
    """当前的 AI 配置是否已有达标的回归结果。供 CI 判断要不要重跑。"""
    project = Project(find_project_root())
    current, latest = evals.config_hash(project, _config_root(project, args.change)), evals.latest(project)
    fresh = bool(latest) and latest["config_hash"] == current
    ok = fresh and latest["passed"]
    why = "还没有运行过" if latest is None else ("结果对应的是旧的配置" if not fresh else ("达标" if ok else "未达标"))
    emit(args, {"config_hash": current, "fresh": fresh, "passed": ok, "tasks": len(evals.load_tasks(project))},
         f"AI 配置回归：{why}（任务 {len(evals.load_tasks(project))} 个）")
    return 0 if ok else 1


# ---------- maintain：信号、候选、监控 ----------

def _signal_line(s: dict) -> str:
    where = f" {s['change']}" if s["change"] else ""
    return f"{s['id']}  {s['type']:<10} {s['severity']:<6} {s['status']:<9}{where}  {s['summary']}"


def _cand_line(c: dict) -> str:
    due = f"  截止 {c['due_at']}" if c.get("due_at") and c["status"] == "pending" else ""
    doc = c.get("doc") if isinstance(c.get("doc"), dict) and "ready" in c["doc"] else None  # 带了需求文档的摘要（reqdoc.summary）时
    state = f"  需求文档 {DOC_STATE_TEXT.get(doc['state'], doc['state'])}" + ("，可以批准" if doc["ready"] else "") if doc and c["status"] == "pending" else ""
    return f"{c['id']}  {c['priority']['score']:>3}  {c['suggested_lane']:<8} {c['status']:<8} {c['title']}（{len(c['sources'])} 条信号）{due}{state}"


DOC_STATE_TEXT = {"not_started": "还没开始起草", "drafting": "AI 正在起草", "drafted": "已起草好", "failed": "起草失败",
                  "stopped": "不再起草", "discarded": "已丢弃"}


def _with_doc(project: Project, c: dict, full: bool = False) -> dict:
    """候选，doc 换成需求文档的摘要（状态、通道、P1–P3、待定问题、能不能批准，reqdoc.summary）。"""
    return {**c, "doc": reqdoc.summary(project, c, full)}


def cmd_signal_ingest(args) -> int:
    project = Project(find_project_root())
    if args.change and args.change not in project.change_ids():
        raise AipmError(f"变更 {args.change} 不存在。")
    s = maintain.ingest(project, type=args.type, summary=args.summary, source=args.source,
                        change=args.change, severity=args.severity)
    emit(args, s, f"已记录 {_signal_line(s)}")
    return 0


def cmd_signal_list(args) -> int:
    items = maintain.signals(Project(find_project_root()))
    if not args.all:
        items = [s for s in items if s["status"] == "new"]
    emit(args, {"signals": items}, "\n".join(_signal_line(s) for s in items) if items else "没有未处理的信号。")
    return 0


def cmd_signal_report(args) -> int:
    """一个变更最近一次的监控报告（planner 起草需求时要看，它读不到状态目录）。"""
    project = Project(find_project_root())
    path = project.state_root / "signals" / "reports" / f"{args.change_id}.yaml"
    if not path.is_file():
        raise AipmError(f"{args.change_id} 没有监控报告。")
    text = path.read_text(encoding="utf-8")
    emit(args, {"change_id": args.change_id, "report": load_yaml(path)}, text.rstrip())
    return 0


def cmd_signal_dismiss(args) -> int:
    project = Project(find_project_root())
    found = maintain.signal(project, args.signal)
    if found["type"] in ("incident", "postmortem"):
        if os.environ.get("AIPM_ROLE"):
            raise AipmError("事故和复盘信号只能由人忽略。")
        by = signing.human(project, args, "signal", {"signal": args.signal, "reason": args.reason})[0]
    else:
        by = _who(args)
    with maintain.project_lock(project):
        s = maintain.signal(project, args.signal)
        if s["status"] != "new":
            raise AipmError(f"{args.signal} 的状态是 {s['status']}，不能忽略。")
        s.update(status="dismissed", dismissed={"by": by, "at": now(), "reason": args.reason})
        maintain._save(project, "signal", s)
    emit(args, s, f"已忽略 {args.signal}。理由：{args.reason}")
    return 0


def _triage_actor(args) -> str:
    role = os.environ.get("AIPM_ROLE")
    if role and role != "triager":
        raise AipmError(f"候选由 triager 或人整理，当前会话的角色是 {role}。")
    return role or _actor(args)


def cmd_candidate_brief(args) -> int:
    """给 triager 的整理材料：未处理的信号、待处理的候选、被否决过的候选、进行中的变更。"""
    project = Project(find_project_root())
    new_signals = [s for s in maintain.signals(project) if s["status"] == "new" and s["type"] != "reminder"]  # 提醒是给人看的
    pending = maintain.pending(project)
    rejected = [c for c in maintain.candidates(project) if c["status"] == "rejected"]
    active = [project.change(c).status for c in project.change_ids()]
    active = [s for s in active if s["state"] not in ("done", "cancelled")]
    def section(title: str, rows: list[str]) -> list[str]:
        return [title, *(rows or ["  无"])]

    lines = (section("未处理的信号：", [f"  {_signal_line(s)}" for s in new_signals])
             + section("待处理的候选（同一个问题请合并进去，不要重复建）：", [f"  {_cand_line(c)}" for c in pending])
             + section("被否决过的候选（相似的问题请在新候选里注明）：",
                       [f"  {c['id']}  {c['title']}  否决理由：{c['decision']['reason']}" for c in rejected])
             + section("进行中的变更（已经在做的问题不需要再建候选）：",
                       [f"  {s['change_id']}  {s['stage']:<9} {s['title']}" for s in active]))
    emit(args, {"signals": new_signals, "pending": pending, "rejected": rejected, "active_changes": active}, "\n".join(lines))
    return 0


def cmd_candidate_new(args) -> int:
    project = Project(find_project_root())
    c = maintain.new_candidate(
        project, title=args.title, signal_ids=args.signal or [], problem=args.problem, proposal=args.proposal,
        lane=args.lane, users=args.users_affected, severity=args.severity, confidence=args.confidence,
        related_changes=args.related_change or [], previously_rejected=args.previously_rejected or [],
        created_by=_triage_actor(args))
    emit(args, c, f"已创建 {_cand_line(c)}")
    return 0


def cmd_candidate_list(args) -> int:
    project = Project(find_project_root())
    items = [_with_doc(project, c) for c in (maintain.candidates(project) if args.all else maintain.pending(project))]
    emit(args, {"candidates": items}, "\n".join(_cand_line(c) for c in items) if items else "候选池是空的。")
    return 0


def cmd_candidate_show(args) -> int:
    project = Project(find_project_root())
    c = _with_doc(project, maintain.candidate(project, args.candidate), full=True)
    doc = c["doc"]
    lines = [_cand_line(c), f"  问题：{c['problem']}", f"  建议：{c['proposal']}",
             f"  影响面 {c['priority']['users_affected']}，严重程度 {c['priority']['severity']}，证据 {c['priority']['confidence']}",
             *[f"  信号 {s['signal']}（{s['type']}）：{s['summary']}" for s in c["sources"]]]
    if c["related"]["previously_rejected"]:
        lines.append(f"  相似的候选曾被否决：{', '.join(c['related']['previously_rejected'])}")
    if c["decision"]:
        lines.append(f"  处理：{c['status']}（{c['decision']['by']}）{c['decision']['reason']}")
    lines.append(f"  需求文档：{DOC_STATE_TEXT.get(doc['state'], doc['state'])}" + (f"，通道 {doc['lane']}（{doc['lane_reason']}）" if doc["lane"] else "")
                 + (f"，{doc['reason']}" if doc["reason"] else ""))
    if doc["gates"]:
        lines.append("  闸门：" + " ".join(f"{k} {MARK.get(v, v)}" for k, v in doc["gates"].items()) + f"，没回答的待定问题 {doc['open_questions']} 个")
    lines.append("  可以批准：aipm candidate approve " + c["id"] if doc["ready"] else f"  还不能批准：{doc['why_not']}")
    emit(args, c, "\n".join(lines))
    return 0


def cmd_candidate_merge(args) -> int:
    _triage_actor(args)
    project = Project(find_project_root())
    c = maintain.merge(project, args.keep, args.absorb)
    for cid in (args.keep, args.absorb):  # 留下的按合并后的来源重写（从存下的文档开始），被合并的不再起草
        reqdoc.clear_work_dir(project, cid)
    emit(args, c, f"已把 {args.absorb} 合并进 {_cand_line(c)}。{args.keep} 的需求文档会按合并后的来源重写，{args.absorb} 的丢弃")
    return 0


def cmd_candidate_draft(args) -> int:
    """planner 把起草好的候选需求文档交给引擎（02-engine.md 第 28 节）。只由引擎为这个候选启动的 planner 运行：
    引擎从它的起草目录读 intent.md、trace.yaml，核对 P1–P3、成功标准的结构、通道，通过了存到状态分支上候选的旁边。"""
    role, mine = os.environ.get("AIPM_ROLE"), os.environ.get("AIPM_CANDIDATE")
    if role != "planner" or mine != args.candidate or os.environ.get("AIPM_CHANGE"):
        raise AipmError(f"aipm candidate draft 只由引擎为 {args.candidate} 启动的 planner 运行（AIPM_ROLE=planner、AIPM_CANDIDATE={args.candidate}）。"
                        "人要改候选的需求文档：在评审页上和 AI 讨论，或者回答其中的待定问题（aipm open-question resolve --candidate）")
    project = Project(find_project_root())
    if not args.reason or not args.reason.strip():
        raise AipmError("--reason 要写为什么是这个通道（人在评审页上看得到）。")
    item, result = reqdoc.store(project, args.candidate, args.lane, args.reason.strip(), role)
    if item is None:
        emit(args, {"candidate": args.candidate, "stored": False, "check": result},
             f"{args.candidate} 的需求文档没有存下（引擎核对没过），改好之后再运行一次：\n  " + "\n  ".join(result["problems"]))
        return EXIT_NO
    doc = reqdoc.summary(project, item)
    left = result["open_questions"]["count"]
    emit(args, {"candidate": args.candidate, "stored": True, "doc": doc, "check": result},
         f"已存下 {args.candidate} 的需求文档（通道 {args.lane}）。" + (f"还有 {left} 个待定问题等人回答" if left else "等人批准"))
    return 0


def cmd_candidate_approve(args) -> int:
    """批准候选（人，要签名）：批准的是它的需求文档。每个候选一次签名，建变更、放文档、提交、批准需求一次做完，
    feature、critical 进入功能方案，minor 进入技术方案（02-engine.md 第 28 节）。几个候选各自独立：一个不行不影响别的。"""
    _refuse_agents()
    project = Project(find_project_root())
    results = []
    for cid in dict.fromkeys(args.candidate):
        with history.keep_actor():  # 每个候选的签名只算它自己的：下一个候选的核对不记在上一个审批人名下
            try:
                results.append(_approve_candidate(project, args, cid))
            except AipmError as e:
                results.append({"candidate": cid, "ok": False, "error": str(e)})
    ok = [r for r in results if r["ok"]]
    lines = []
    for r in results:
        if r["ok"]:
            lines.append(f"{r['candidate']}：已批准，建立 {r['change_id']}（{r['lane']}），现在是 {r['stage']} / {r['state']}")
        elif r.get("partial"):
            lines.append(f"{r['candidate']}：{r['reason']}。接下来：" + "；".join(r["next"]))
        else:
            lines.append(f"{r['candidate']}：没有批准，什么都没有建。{r['error']}")
    emit(args, {"results": results, "approved": len(ok), "failed": len(results) - len(ok)}, "\n".join(lines))
    if len(ok) == len(results):
        return 0
    return EXIT_ERROR if any(r.get("partial") for r in results) else EXIT_NO


def _approve_candidate(project: Project, args, cid: str) -> dict:
    discuss.refuse_if_open(project, cid, "批准")
    c = maintain.candidate(project, cid)
    if c["status"] != "pending":
        raise AipmError(f"{cid} 的状态是 {c['status']}，不能再处理。")
    meta = reqdoc.doc_meta(c)
    if meta["state"] != "drafted":
        raise AipmError(reqdoc.not_drafted_text(cid, meta))
    problem = reqdoc.stored_problem(project, c)
    if problem:
        raise AipmError(f"{problem}，不能批准。aipm dispatch --retry project:planner:{cid} 让 AI 重新起草")
    d = reqdoc.candidate_docset(project, c, args.lane)
    result = reqdoc.check(d)
    if not result["ready"]:
        return {"candidate": cid, "ok": False, "check": result,
                "error": f"需求文档（按通道 {d.lane_name}）还不能批准：\n  {_check_text(result['problems'])}"
                         + (f"\n回答待定问题：aipm open-question list --candidate {cid}" if result["open_questions"]["count"] else "")}
    who = signing.preflight(project, args, [("candidate", None), ("approve", "plan")])
    lane = d.lane_name
    reason = f"来自候选 {cid}" + (f"，人指定 {lane}（建议 {meta['lane']}）" + (f"：{args.reason}" if args.reason else "")
                                   if args.lane and args.lane != meta["lane"] else f"：{meta['lane_reason']}" if meta.get("lane_reason") else "")
    with history.because(f"批准候选 {cid} 的需求文档"):
        out = _create_and_approve(project, args, who, kind="candidate", source=cid, title=c["title"].removeprefix("复盘："),
                                  origin=reqdoc.origin_of(c), refs=[s["signal"] for s in c["sources"]], lane=lane, reason=reason,
                                  intent=d.read("intent.md"), sc=reqdoc.success_criteria(d.trace), comment=args.comment or "")
    out = {"candidate": cid, **out}
    try:  # 建了变更（做完了或做了一半）：候选记为已批准、成了这个变更，同一个候选不会建出两个变更
        maintain.decide(project, cid, approved=True, by=out.get("approved_by") or who, reason=args.reason or "", change_id=out["change_id"])
    except AipmError as e:
        if out["ok"]:
            out = {"candidate": cid, **_partial(out["change_id"], "decide", str(e))}
    reqdoc.clear_work_dir(project, cid)
    moved = agents.move_candidate_cost(project, cid, out["change_id"])
    out["cost_moved_usd"] = round(moved["usd"] + moved.get("unmetered_usd", 0.0), 4) if moved else 0.0
    return out


def cmd_candidate_reject(args) -> int:
    _refuse_agents()
    project = Project(find_project_root())
    by = signing.human(project, args, "candidate", {"candidate": args.candidate, "decision": "reject", "reason": args.reason})[0]
    c = maintain.decide(project, args.candidate, approved=False, by=by, reason=args.reason)
    reqdoc.clear_work_dir(project, args.candidate)  # 不再起草；起草好了的文档留在状态分支上，是当时的记录
    emit(args, c, f"已否决 {c['id']}。理由：{args.reason}")
    return 0


@contextlib.contextmanager
def _incident_lock(project: Project, wait: bool = False):
    """同一台机器上同一时间只有一个 health check / monitor run 在判定和处理事故（第 25.1 节）：另一个进程正在回滚时，
    不会被当成“回滚中断了”，也不会对同一次故障判定两次事故。拿不到时（wait=False）给出 False：这次只记探测结果。"""
    path = project.root / ".aipm" / "locks" / "incident.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def _health_check(project: Project, at: str | None = None) -> dict:
    """探测一次。连续失败到阈值时判定事故：是最近的发布引起的就自动回滚，然后马上再探测一次确认恢复；
    没恢复就按 monitoring.attribution 逐个回滚更早的发布（第 25.2 节）；恢复了就由引擎建立修复变更（第 17 节）。
    探测正常时，确认已经发布、还没确认的修复。开始之前先把上一次中断了的事故处理接着做完，或交给人（第 25.1 节）。"""
    conf = health.settings(project)
    health.attribution(project)  # 配置写错了现在就报（ValueError），不要等到出事故的那一刻
    with _incident_lock(project) as mine:
        notes = _resume_incidents(project, at) if mine else []
        item = health.probe(project, at)
        out = {"probe": item, "incident": None, "notes": notes}
        current = health.open_incident(project)
        if not mine:
            out["incident"] = current
            out["notes"].append("另一个 aipm health check 或 monitor run 正在处理事故：这次只记下探测结果，判定和处理留给它")
            return out
        if item["ok"]:
            if current:
                closed = health.close_incident(project, item["at"])
                took = health.seconds_between(closed["detected_at"], closed["recovered_at"])
                out["incident"] = closed
                out["notes"].append(f"服务恢复可用。事故 {closed['signal']} 结束：从发现到恢复 {took:.0f} 秒")
                incident.update(project, closed["signal"], recovered_at=closed["recovered_at"])
            out["notes"] += incident.confirm_pending(project, item["at"])
            return out
        if current:  # 这次事故已经处置过：不重复回滚，等恢复
            out["incident"] = current
            out["notes"].append(f"服务仍不可用（{item['detail']}）。事故 {current['signal']} 还没有恢复")
            return out
        streak = health.failing_streak(project)
        if len(streak) < conf["failures_to_alarm"]:
            out["notes"].append(f"探测失败（{item['detail']}），连续 {len(streak)} 次；满 {conf['failures_to_alarm']} 次判定为事故")
            return out

        rule = health.attribution(project)
        released, why = health.next_suspect(project, item["at"], [], rule)
        common = dict(source="health", detected_at=item["at"], first_failure_at=streak[0]["at"], detail=item["detail"], rule=rule)
        if released is None:
            rec = incident.begin(project, kind="infrastructure", change=None, commit=None, released_at=None, why=why,
                                 summary=f"服务不可用：{item['detail']}。{why}，按基础设施故障记录，不自动回滚，需要人处理", **common)
            out["incident"] = health.open_incident(project)
            out["notes"].append(f"判定为事故 {rec['signal']}：{why}，按基础设施故障记录，不自动回滚，不自动修复，交给人")
            return out
        change_id = released["change_id"]
        rec = incident.begin(project, kind="change", change=change_id, commit=released["commit"], released_at=released["at"],
                             summary=f"服务不可用：{item['detail']}。线上的版本是 {change_id} 在 {released['at']} 发布的，按这次发布引起处理",
                             **common)
        out["notes"].append(f"判定为事故 {rec['signal']}：线上的版本是 {change_id} 在 {released['at']} 发布的")
        more, closed = _drive_incident(project, rec["signal"], at)
        out["notes"] += more
        out["incident"] = closed or health.open_incident(project)
        return out


# ---------- 事故的处理：每一步记下进度，中断之后接着做（第 25.1、25.2 节） ----------

def _resume_incidents(project: Project, at: str | None = None) -> list[str]:
    """上一次 health check / monitor run 中断了留下的事：判定写到一半的、回滚开始了没有结果的、回滚之后没做完的。
    能接着做的做完；回滚命令执行过没有说不清的，不再执行，按回滚失败交给人并发提醒。"""
    notes = []
    for j in incident.starting(project):
        notes.append(f"接着写完上一次中断的事故判定 {j['signal']}")
        incident.finish_begin(project, j)
    open_sigs = {r["signal"] for r in incident.records(project) if r["outcome"] == "pending"}
    for cid in project.change_ids():
        change = project.change(cid)
        marker = release.interrupted(change)
        if marker is not None and marker.get("signal") not in open_sigs:
            notes += _abandoned_rollback(project, change, marker)
    for r in incident.records(project):
        if r["outcome"] == "pending" and r["kind"] == "change" and not r.get("fix_change") and r["source"] in ("health", "monitor"):
            more, _ = _drive_incident(project, r["signal"], at)
            if more:
                notes += [f"接着处理上一次没做完的事故 {r['signal']}："] + [f"  {n}" for n in more]
    return notes


def _abandoned_rollback(project: Project, change: Change, marker: dict) -> list[str]:
    """不属于还在处理的事故的回滚（人运行的、发布失败之后的）开始了、没有结果：记成失败，不再执行，按回滚失败交给人。"""
    release.abandon(change, "engine", "下一次 health check 发现的，按回滚失败交给人")
    rec = incident.load(project, marker["signal"]) if marker.get("signal") else None
    note = (f"{change.id} 的回滚（{marker['at']} 开始，{marker['by']}）在有结果之前中断了，不知道回滚命令执行完没有："
            "引擎不再执行一次，按回滚失败交给人")
    if rec is not None and rec["outcome"] in incident.FINAL:
        return [note + f"（事故 {rec['signal']} 已经交给人）"]
    urgent = _escalate(project, change, marker.get("reason") or "回滚中断", "回滚开始执行之后进程中断，没有结果")
    return [note, f"已记录事故 {urgent['signal']}，并建立紧急变更 {urgent['hotfix']}（hotfix 通道）"]


def _legacy_attempts(rec: dict) -> list[dict] | None:
    """旧版本记下的后续记录没有逐次的进度：从它的回滚结果补出来。回滚有没有执行说不清的返回 None。"""
    rb = rec.get("rollback")
    if not rb:
        return None
    return [{"change": rec["change"], "commit": rec["commit"], "released_at": rec.get("released_at"), "started_at": rb.get("at"),
             "finished_at": rb.get("at"), "ok": rb.get("ok"), "recovered": True if rec.get("recovered_at") else None,
             "recovered_at": rec.get("recovered_at"), "probe": None}]


def _drive_incident(project: Project, sig: str, at: str | None = None) -> tuple[list[str], dict | None]:
    """把一次发布引起的事故往前推：逐个回滚、每次回滚之后确认恢复了没有、恢复了建立修复，或者写明原因交给人。
    每一步之前从后续记录读进度，做完一步就记下；从中断的地方调用它也一样（第 25.1 节）。返回（说明，结束的健康事故）。"""
    notes, closed = [], None
    auto = (project.config.get("monitoring") or {}).get("auto_rollback", False)
    for _ in range(100):  # 每一圈前进一步；上限只防写错的死循环
        rec = incident.load(project, sig)
        if rec is None or rec["outcome"] != "pending" or rec["kind"] != "change" or rec.get("fix_change"):
            break
        if "attempts" not in rec:  # 旧版本记下的
            legacy = _legacy_attempts(rec)
            if legacy is None:
                change = project.change(rec["change"]) if rec.get("change") in project.change_ids() else None
                why = "旧版本的引擎记下了这次事故，没有留下回滚的进度：不知道回滚命令执行过没有，不再执行，交给人"
                (_hand_over(project, change, sig, "rollback_interrupted", why) if change else
                 incident.hand_over(project, sig, "rollback_interrupted", why))
                notes.append(why)
                break
            rec = incident.update(project, sig, attempts=legacy)
        attempts = list(rec.get("attempts") or [])
        last = attempts[-1] if attempts else None
        rule = rec.get("attribution") or health.attribution(project)
        if last is None:
            change = project.change(rec["change"]) if rec.get("change") in project.change_ids() else None
            if not auto:
                notes.append(f"没有自动回滚（monitoring.auto_rollback 未开启）。回滚：aipm rollback run --change {rec['change']} --reason \"...\"")
                (_hand_over(project, change, sig, "auto_rollback_off", "没有开启自动回滚（monitoring.auto_rollback），也就不自动修复")
                 if change else incident.hand_over(project, sig, "auto_rollback_off", "没有开启自动回滚（monitoring.auto_rollback）"))
                break
            if change is None or not rec.get("commit"):
                incident.hand_over(project, sig, "no_release", f"{rec.get('change')} 没有成功发布的记录，不知道该修哪个提交")
                notes.append(f"{rec.get('change')} 没有成功发布的记录：不回滚、不修复，交给人")
                break
            problem = release.rollback_plan_problem(change, rec["commit"])
            if problem:
                _hand_over(project, change, sig, "no_rollback_plan", problem)
                notes.append(f"{problem}：不回滚，交给人")
                break
            _start_attempt(project, sig, {"change": rec["change"], "commit": rec["commit"], "released_at": rec.get("released_at")})
            continue
        if last.get("ok") is None:
            more, ok = _roll_back_attempt(project, sig, rec, last)
            notes += more
            if not ok:
                break
            continue
        if last.get("ok") is False:  # 回滚失败已经交给人（之前中断在交给人之前）
            _hand_over(project, project.change(last["change"]), sig, "rollback_failed", "回滚失败")
            break
        if last.get("recovered") is None:
            notes += _check_recovery(project, sig, rec, last, at)
            continue
        if last["recovered"]:
            more, closed = _recovered(project, sig, rec, last, attempts)
            notes += more
            break
        # 回滚了这一个，服务仍不可用：按规则回滚更早的一个，或者交给人
        change = project.change(last["change"])
        if len(attempts) >= rule["max_rollbacks"]:
            why = (f"回滚了 {len(attempts)} 次（{'、'.join(a['change'] for a in attempts)}），到了 monitoring.attribution.max_rollbacks"
                   f"（{rule['max_rollbacks']}），服务仍不可用：可能不是发布引起的")
            notes.append(f"回滚后服务仍不可用（{last.get('probe') or ''}）：可能不是这次发布引起的，需要人处理")
            _hand_over(project, change, sig, "not_recovered", why)
            break
        cand, why = health.next_suspect(project, rec["detected_at"], attempts, rule)
        plan_problem = release.rollback_plan_problem(project.change(cand["change_id"]), cand["commit"]) if cand else None
        if cand is None or plan_problem:
            reason = why or plan_problem
            notes.append(f"回滚后服务仍不可用（{last.get('probe') or ''}）：可能不是这次发布引起的，需要人处理（{reason}）")
            _hand_over(project, change, sig, "not_recovered",
                       f"回滚 {'、'.join(a['change'] for a in attempts)} 之后服务仍不可用，没有可以接着回滚的发布：{reason}")
            break
        notes.append(f"回滚 {change.id} 之后服务仍不可用：按 monitoring.attribution 接着回滚更早的发布 {cand['change_id']}（{cand['at']} 发布）")
        _start_attempt(project, sig, {"change": cand["change_id"], "commit": cand["commit"], "released_at": cand["at"]})
    return notes, closed


def _start_attempt(project: Project, sig: str, target: dict) -> None:
    """记下这一次要回滚哪个发布（还没留下“回滚开始了”）。"""
    rec = incident.load(project, sig)
    attempts = list(rec.get("attempts") or []) + [{
        "change": target["change"], "commit": target["commit"], "released_at": target.get("released_at"), "started_at": now(),
        "finished_at": None, "ok": None, "recovered": None, "recovered_at": None, "probe": None}]
    incident.update(project, sig, attempts=attempts)
    steps.reached("attempt")


def _set_attempt(project: Project, sig: str, **fields) -> dict:
    rec = incident.load(project, sig)
    attempts = list(rec.get("attempts") or [])
    attempts[-1] = {**attempts[-1], **fields}
    return incident.update(project, sig, attempts=attempts)


def _escalated_since(project: Project, change_id: str, since: str) -> dict | None:
    """回滚失败之后已经发起过紧急处理（中断在交给人之前）：不再建第二个紧急变更。"""
    for s in maintain.signals(project):
        if s["type"] == "incident" and s["source"] == "engine" and s.get("change") == change_id and s["at"] >= since:
            fixes = [c for c in project.change_ids() if s["id"] in (project.change(c).status.get("origin") or {}).get("refs", [])]
            return {"signal": s["id"], "hotfix": fixes[0] if fixes else None, "hook_ok": None}
    return None


def _roll_back_attempt(project: Project, sig: str, rec: dict, last: dict) -> tuple[list[str], bool]:
    """执行这一次的回滚，或者认出它在上一次处理里已经执行过、或者中断在执行途中。返回（说明，能不能往下走）。"""
    change = project.change(last["change"])
    by = rec["source"]
    reason = f"事故 {sig}：服务不可用" if by == "health" else f"事故 {sig}"
    result = release.recorded_result(change, sig, last["started_at"])
    urgent = None
    if result is None and release.pending(change):
        if release.running(change):
            return [f"另一个进程正在回滚 {change.id}：等它的结果，这次不再执行"], False
        # 回滚开始了、没有结果、没有进程在做：不知道回滚命令执行完没有。不再执行一次，按回滚失败交给人
        release.abandon(change, by, f"事故 {sig} 的处理在回滚途中中断")
        detail = "回滚命令开始执行之后进程中断，没有结果：不知道执行完没有，引擎不再执行一次"
        urgent = _escalated_since(project, change.id, last["started_at"]) or _escalate(project, change, reason, detail)
        ok, notes = False, [f"{change.id} 的回滚在上一次处理中途中断了，不知道回滚命令执行完没有：不再执行一次，按回滚失败交给人",
                            f"已记录事故 {urgent['signal']}，并建立紧急变更 {urgent['hotfix']}（hotfix 通道）"]
        cause = "rollback_interrupted"
    elif result is None:
        try:
            ok, notes, urgent = _rollback(project, change, by, reason, sig)
        except release.RollbackBusy as e:
            return [str(e)], False
        except AipmError as e:
            # 回滚途中引擎自己出错（状态写不了、git 判定不了……）。事故已经记下：不能只留一行错误就结束，记成回滚失败、交给人、照常发提醒
            ok, notes, urgent = False, [f"{change.id} 的回滚没有做完，需要人马上处理：{e}"], None
        cause = "rollback_failed"
    else:  # 结果在上一次处理里记下了，之后中断了：接着做完被回滚之后的事
        ok, cause = result["ok"], "rollback_failed"
        notes = [f"{change.id} 的回滚在上一次处理里已经执行并记下（{'成功' if ok else '失败'}），接着做之后的步骤"]
        if ok:
            st = change.status
            if not (st["state"] == "blocked" and (st.get("paused") or {}).get("gate") == handoff.ROLLBACK):
                release.reopen(change, reason, result["commit"], sig)
            notes += incident.after_rollback(project, change, sig)
            agents.log_event(project, "rollback", change=change.id, ok=True, by=by, why=reason, incident=sig)
        else:
            urgent = _escalated_since(project, change.id, last["started_at"]) or _escalate(project, change, reason, result["detail"])
            notes.append(f"已记录事故 {urgent['signal']}，并建立紧急变更 {urgent['hotfix']}（hotfix 通道）")
    steps.reached("reopened")
    finished = now()
    rec = _set_attempt(project, sig, ok=ok, finished_at=finished)
    incident.update(project, sig, rollback={"ok": ok, "at": finished}, first_rollback_at=rec.get("first_rollback_at") or finished)
    if rec["source"] == "health":
        current = health.open_incident(project)
        if current and current["signal"] == sig:
            current["rollback"] = {"ok": ok, "started_at": last["started_at"], "finished_at": finished, "urgent": urgent}
            current["first_rollback_at"] = current.get("first_rollback_at") or finished
            current["rollbacks"] = int(current.get("rollbacks") or 0) + 1
            health.save_open(project, current)
    steps.reached("attempt_done")
    if not ok:
        _hand_over(project, change, sig, cause, f"回滚失败，已建立紧急变更 {urgent['hotfix']}" if urgent and urgent.get("hotfix")
                   else "回滚失败" if cause == "rollback_failed" else "回滚中断，不知道回滚命令执行完没有")
    return notes, ok


def _check_recovery(project: Project, sig: str, rec: dict, last: dict, at: str | None) -> list[str]:
    """回滚命令成功不等于服务恢复：健康探测的事故马上再探测一次。监控项的事故没有可以马上重测的东西，回滚成功就往下走（和以前一样）。"""
    if rec["source"] == "health":
        again = health.probe(project, at)
        recovered, when, detail = again["ok"], again["at"], again["detail"]
    else:
        recovered, when, detail = True, last.get("finished_at"), ""
    _set_attempt(project, sig, recovered=recovered, recovered_at=when if recovered else None, probe=detail[:300])
    steps.reached("probed")
    return [] if recovered else [f"回滚 {last['change']} 之后服务仍不可用（{detail}）"]


def _recovered(project: Project, sig: str, rec: dict, last: dict, attempts: list[dict]) -> tuple[list[str], dict | None]:
    """回滚了 last 之后恢复了：事故算在它头上（逐个回滚时之前回滚的那些不是原因，写明交给人），建立修复变更。"""
    notes, closed = [], None
    if rec["source"] == "health":
        current = health.open_incident(project)
        if current and current["signal"] == sig:
            current["change"] = last["change"]
            health.save_open(project, current)
            closed = health.close_incident(project, last["recovered_at"])
            took = health.seconds_between(closed["detected_at"], closed["recovered_at"])
            notes.append(f"回滚后服务恢复可用：从发现到恢复 {took:.0f} 秒")
    incident.update(project, sig, recovered_at=rec.get("recovered_at") or last.get("recovered_at"), change=last["change"],
                    commit=last["commit"], released_at=last.get("released_at"))
    steps.reached("closed")
    for a in attempts[:-1]:  # 回滚了它们没有恢复：不是原因（或不只是它们），改动现在不在线上，由人决定是否重新发布
        with history.engine(f"事故 {sig}：回滚 {a['change']} 之后没有恢复，之后回滚 {last['change']} 才恢复"), \
                project.change(a["change"]).locked_status() as status:
            if status["state"] == "blocked":
                status["blocked_reason"] = (f"已回滚（事故 {sig}）：回滚它之后服务没有恢复，回滚更早的 {last['change']} 之后才恢复，"
                                            "可能不是它引起的。它的改动现在不在线上，由人决定：aipm resume 重新发布，或 aipm regress / aipm cancel")
        notes.append(f"{a['change']} 回滚之后没有恢复，不是这次事故的原因（或不只是它）：已暂停，由人决定是否重新发布")
    at = last.get("released_at") or (release.last_deploy(project.change(last["change"]).status) or {}).get("at") or rec["detected_at"]
    released = {"change_id": last["change"], "at": at, "commit": last["commit"]}
    notes += _after_auto_rollback(project, project.change(last["change"]), sig, released, rec["detected_at"], rec["detail"])
    return notes, closed


def _hand_over(project: Project, change: Change, sig: str, cause: str, reason: str) -> None:
    """这次事故交给人。引起它的发布本身是一个修复时，那个修复所属的事故也交给人：修复没有成功上线。"""
    incident.hand_over(project, sig, cause, reason)
    root = incident.for_fix(project, change.id) if change.status.get("incident") else None
    if root:
        incident.update(project, root["signal"], later_incidents=[*(root.get("later_incidents") or []), sig])
        incident.hand_over(project, root["signal"], "fix_caused_incident",
                           f"{change.id} 是事故 {root['signal']} 的修复，它的发布又引起了事故 {sig}：{reason}", change.id)


def _after_auto_rollback(project: Project, change: Change, sig: str, released: dict, detected_at: str, detail: str) -> list[str]:
    """引擎自动回滚了某次发布、线上恢复了：建立修复变更，或者写明为什么不修、交给人。"""
    conf = incident.settings(project)
    status = change.status
    if status.get("incident"):
        # 修复的发布又引起了事故：回滚了它，不再自动修复，交给人。不能循环
        root = incident.for_fix(project, change.id)
        why = f"{change.id} 是事故 {root['signal'] if root else '?'} 的修复，它的发布又引起了事故 {sig}：已回滚，不再自动修复"
        incident.hand_over(project, sig, "fix_caused_incident", why, change.id)
        if root:
            incident.update(project, root["signal"], later_incidents=[*(root.get("later_incidents") or []), sig])
            incident.hand_over(project, root["signal"], "fix_caused_incident", why, change.id)
        return [why + "，交给人"]
    if not conf["enabled"]:
        incident.hand_over(project, sig, "auto_fix_off", "没有开启自动修复（monitoring.incident_fix.enabled）")
        return ["没有开启自动修复（monitoring.incident_fix.enabled）：修复和重新发布由人发起"]
    if incident.auto_fixes_for(project, change.id) >= int(conf["max_auto_fixes_per_change"]):
        why = (f"{change.id} 的发布引起的事故已经自动修复过 {incident.auto_fixes_for(project, change.id)} 次，"
               f"到了上限 monitoring.incident_fix.max_auto_fixes_per_change（{conf['max_auto_fixes_per_change']}）")
        incident.hand_over(project, sig, "limit_reached", why)
        return [why + "，交给人"]
    rec = incident.load(project, sig) or {}
    adopted = next((c for c in project.change_ids() if (project.change(c).status.get("incident") or {}).get("signal") == sig), None)
    if adopted:  # 上一次处理建好了修复变更，中断在挂上它之前（第 25.1 节）：挂上，不再建第二个
        incident.update(project, sig, fix_change=adopted, fix_created_at=rec.get("fix_creating") or now())
        steps.reached("fix_linked")
        return [f"上一次处理已经建立了修复变更 {adopted}，已挂到事故 {sig} 上，由调度器推进"]
    rollback = release.last_rollback(change.status) or {}
    start, contains = incident.start_commit(project, released["commit"])
    found = {"signal": sig, "responsible": {"change": change.id, "commit": released["commit"], "released_at": released["at"]},
             "detected_at": detected_at, "probe": detail[:500] or "（没有输出）",
             "rollback": {"ok": True, "by": rollback.get("by") or "engine", "at": rollback.get("at") or now(),
                          "detail": (rollback.get("detail") or "")[:1000]},
             "start_commit": start, "trunk_had_bad_commit": contains}
    incident.update(project, sig, fix_creating=now())
    steps.reached("fix_creating")
    try:
        created = _create_change(argparse.Namespace(
            title=f"修复：{status['title']}（事故 {sig}）", origin="incident", ref=[sig], lane="hotfix",
            reason=f"{change.id} 的发布引起事故 {sig}，自动回滚之后引擎自动发起修复", by="engine",
            rollback="rolled_back", scope=None, test_path=None, auto=True, incident=found))
    except AipmError as e:
        incident.hand_over(project, sig, "fix_not_created", f"建立修复变更失败：{e}")
        return [f"建立修复变更失败，交给人：{e}"]
    fix = created["change_id"]
    steps.reached("fix_created")
    incident.update(project, sig, fix_change=fix, fix_created_at=now())
    steps.reached("fix_linked")
    agents.log_event(project, "fix_created", incident=sig, change=fix, responsible=change.id, start=start, trunk_had_bad_commit=contains)
    with change.locked_status() as locked:
        if locked["state"] == "blocked":
            locked["blocked_reason"] = (f"已回滚（事故 {sig}）。引擎已建立修复变更 {fix}（hotfix，从 "
                                        f"{'主干' if contains else '出问题的提交'} 切出）；修复上线并确认可用后，引擎把这个变更随之收尾。"
                                        f"修复交给人时这里会写明原因")
    return [f"已建立修复变更 {fix}（hotfix，和事故 {sig} 关联，从{'主干' if contains else f'出问题的提交 {start[:10]} '}切出），"
            "由调度器推进：划定范围、写复现测试、修复、按策略发布"]


def _refuse_sessions(what: str) -> None:
    """定时任务的命令（会判定事故、执行回滚、建立修复）：agent 会话里不能运行。没有哪个角色需要它们。"""
    role = os.environ.get("AIPM_ROLE")
    if role:
        raise AipmError(f"当前会话的角色是 {role}。aipm {what} 是定时任务的命令（会判定事故、执行回滚），agent 会话不能运行。")


def cmd_health_check(args) -> int:
    """在用户入口处探测一次服务是否可用。供定时任务每分钟调用。不可用时返回非零。"""
    _refuse_sessions("health check")
    project = Project(find_project_root())
    try:
        if getattr(args, "times", None):
            results = []
            for n in range(args.times):
                results.append(_health_check(project))
                if n < args.times - 1:
                    time.sleep(args.every)
        else:
            results = [_health_check(project, args.at)]
    except ValueError as e:
        raise AipmError(str(e))
    lines = []
    for r in results:
        p = r["probe"]
        lines.append(f"{p['at']}  {'可用' if p['ok'] else '不可用'}（{p['ms']} 毫秒）")
        lines += [f"  {n}" for n in r["notes"]]
    from . import ids  # 能连远端时预先占几个编号：网络断了时判定的事故、建的紧急变更也有顺序的编号（第 25.4 节）
    try:
        for note in ids.top_up(project, ("SIG", "CHG")):
            print(f"提示：{note}", file=sys.stderr)
    except AipmError as e:
        print(f"提示：预先占编号没有成功（{e}），不影响这次探测", file=sys.stderr)
    emit(args, {"checks": results}, "\n".join(lines))
    return 0 if results[-1]["probe"]["ok"] else 1


def cmd_health_report(args) -> int:
    """可用率和每次事故的恢复用时，对照 monitoring.health.targets。"""
    project = Project(find_project_root())
    r = health.report(project, args.since, args.until)
    goal = r["targets"]
    mark = lambda v: "—" if v is None else ("达标" if v else "未达标")
    secs = lambda v: "—" if v is None else f"{v:.0f} 秒"
    lines = [f"探测 {r['probes']} 次（失败 {r['failed_probes']} 次），{r['since'] or '—'} 到 {r['until'] or '—'}"]
    if r["availability_percent"] is None:
        lines.append("可用率：探测少于两次，算不出来")
    else:
        d = r["downtime_seconds"]
        lines.append(f"可用率 {r['availability_percent']:g}%；不算基础设施故障 {r['availability_excluding_infrastructure_percent']:g}%"
                     f"（目标 {goal['availability_percent']:g}%，{mark(r['met']['availability'])}）")
        lines.append(f"不可用时间：发布引起 {d['change']:.0f} 秒，基础设施 {d['infrastructure']:.0f} 秒，没有归到事故的 {d['unattributed']:.0f} 秒")
    lines.append(f"事故 {len(r['incidents'])} 次" + (f"（发布引起的恢复目标 {goal['recover_minutes']:g} 分钟：按恢复可用算"
                                                    f"{mark(r['met']['recovery'])}，按到第一次回滚做完算{mark(r['first_rollback']['met'])}）"
                                                    if r["incidents"] else ""))
    for i in r["incidents"]:
        who = f"发布 {i['change']}" if i["kind"] == "change" else "基础设施"
        rollback = i.get("rollback")
        rolled = "没有回滚" if not rollback else ("回滚成功" if rollback["ok"] else "回滚失败")
        if rollback and (i.get("rollbacks") or 0) > 1:
            rolled += f"（逐个回滚了 {i['rollbacks']} 次）"
        lines.append(f"  {i['signal']}  {i['detected_at']}  {who}  {rolled}  发现用了 {secs(i['seconds_to_detect'])}，"
                     f"到第一次回滚做完 {secs(i['seconds_to_first_rollback'])}，"
                     f"发现到恢复 {secs(i['seconds_to_recover'])}" + ("" if i["recovered_at"] else "（还没有恢复）"))
    f = r["fixes"]
    groups = (("fixed_in_time", "自动修复并达标"), ("late", "超时（修好了但超过目标，或还在修、已经超时）"),
              ("handed_to_human", "交给人（不算达标）"), ("in_progress", "还在修、没有超时"), ("infrastructure", "基础设施故障（不修复，不算引擎的）"))
    lines.append(f"从事故确认到修复上线（目标 {f['target_minutes']:g} 分钟，{mark(f['met'])}）：" +
                 "，".join(f"{label} {len(f[key])} 次" for key, label in groups))
    names = {"fixed": "已修复", "handed_to_human": "交给人", "pending": "修复中", "infrastructure": "基础设施"}
    for x in f["items"]:
        via = {"policy": "，按策略自动发布", "human": "，人确认发布"}.get(x.get("fix_release_via") or "", "")
        took = f"，事故确认到修复上线 {x['seconds_to_fix'] / 60:.1f} 分钟" if x.get("seconds_to_fix") is not None else ""
        lines.append(f"  {x['signal']}  {x['detected_at']}  {x.get('change') or '—'}  {names[x['outcome']]}"
                     + (f"，修复 {x['fix_change']}" if x.get("fix_change") else "") + via + took
                     + (f"。原因：{x['reason']}" if x.get("reason") and x["outcome"] != "fixed" else ""))
    emit(args, r, "\n".join(lines))
    return 0


def cmd_monitor_run(args) -> int:
    """确定性的监控：按追溯链里的监控项取数。有事故或取数失败时返回非零。
    带 maintain 阶段的变更在观察期内；没有 maintain 阶段的通道（minor、hotfix）发布之后同样在观察期内（第 25.3 节）。"""
    _refuse_sessions("monitor run")
    project = Project(find_project_root())
    lines = []
    with _incident_lock(project, wait=True):  # 和 health check 一样：先把上一次中断了的事故处理接着做完（第 25.1 节）
        lines += _resume_incidents(project, args.at)
        reports = maintain.run_monitor(project, args.at, args.change)
        auto_rollback = (project.config.get("monitoring") or {}).get("auto_rollback", False)
        for r in reports:
            lines += _monitor_report(project, r, auto_rollback, args.at)
    if not reports:
        lines.append("没有处于 maintain 阶段的变更。")
    lines += workspace.sweep(project)  # 观察期结束、关闭了的变更
    emit(args, {"reports": reports}, "\n".join(lines))
    return 1 if any(r["incidents"] or r["errors"] for r in reports) else 0


def _watch_live(project: Project, only: str | None) -> list[str]:
    """调度器顺带检查上线了的变更，到时间的才查（maintain.due）：只装了调度定时任务的电脑上，观察期也会结束。
    和 aipm monitor run 走同一条路。别的进程正在处理事故时这次不查；查不成只说明，不影响推进别的变更。"""
    at = now()
    ids = [c for c in maintain.due(project, at) if only in (None, c)]
    if not ids:
        return []
    with _incident_lock(project) as mine:
        if not mine:
            return []
        lines = _resume_incidents(project)
        auto_rollback = (project.config.get("monitoring") or {}).get("auto_rollback", False)
        for cid in ids:
            try:
                for r in maintain.run_monitor(project, at, cid):
                    lines += _monitor_report(project, r, auto_rollback, at)
            except AipmError as e:
                lines.append(f"{cid} 的线上检查没有做成：{e}")
    return lines


def _monitor_report(project: Project, r: dict, auto_rollback: bool, at: str | None) -> list[str]:
    lines = [f"{r['change_id']}：观察期到 {r['window_ends_at']}" + ("（发布之后的跟踪，变更已完成）" if r.get("after_done") else "")]
    fresh = [s for s in r["signals"] if s in r["incidents"]]
    # 监控项判定的事故和健康探测的走同一条路：判定时已经记下后续记录（incident.begin），这里回滚、建修复或写明为什么交给人
    if fresh and auto_rollback:
        for s in fresh[1:]:  # 同一次检查的几个事故是同一次发布引起的，修复只建一个，挂在第一个上
            incident.hand_over(project, s, "merged", f"和 {fresh[0]} 是同一次发布引起的，跟着它处理")
        notes, _ = _drive_incident(project, fresh[0], at)
        lines += [f"  {n}" for n in notes]
        rec = incident.load(project, fresh[0]) or {}
        r["rollback"] = {"ok": (rec.get("rollback") or {}).get("ok"), "urgent": None}
    elif fresh:
        for s in fresh:
            incident.hand_over(project, s, "auto_rollback_off", "没有开启自动回滚（monitoring.auto_rollback），也就不自动修复")
    for w in r.get("awaiting") or []:
        lines.append(f"  等待人工评估 {w['id']}（{w['by']}，{w['when']}）：{w['how']}")
    for m in r["monitors"]:
        if m["value"] is None:
            lines.append(f"  {m['id']} → {m['measures']}  取数失败：{m['error']}")
        else:
            verdict = "事故" if m["breach"] else ("达标" if m["met"] else "未达标")
            lines.append(f"  {m['id']} → {m['measures']}  当前 {m['value']:g}，目标 {m['target']}  {verdict}")
    if r["incidents"] and "rollback" not in r:
        lines.append(f"  事故信号：{', '.join(r['incidents'])}。回滚：aipm rollback run --change {r['change_id']} --reason \"...\"")
    if r["closed"]:
        lines.append("  观察期结束：" + "，".join(f"{k} {v}" for k, v in r["outcome"].items()) + ("。变更早已完成，只记下结论" if r.get("after_done") else "。变更已关闭"))
    elif r.get("awaiting"):
        lines.append("  用 aipm outcome set <标准> met|not_met --note \"...\" 记录结论，全部有结论后变更才关闭")
    new = [s for s in r["signals"] if s not in r["incidents"]]
    if new:
        lines.append(f"  新信号：{', '.join(new)}")
    return lines


# ---------- 调度器 ----------

def _engine_action(project: Project, job: agents.Job) -> dict:
    """调度器自己执行的确定性动作。不需要 agent。
    执行期间拿着这件事的锁（讨论据此不在这时打开），拿到锁之后再看一次讨论的标记（决定这一轮做什么之后才打开的讨论，第 30 节）。"""
    if job.action == "onboard":  # 项目级的，没有变更。没通过也算做了这一步：接下来怎样记在初始化自己的状态里（9.15）
        return {"key": job.key, "ok": True, "note": f"项目初始化：{onboard.resume_verify(project)}"}
    with agents.engine_lock(project, job) as held:
        if not held:
            return {"key": job.key, "ok": False, "skipped": "这件事已经在本机的别处执行"}
        talking = discuss.active(project, job.change_id)
        if talking:
            return {"key": job.key, "ok": False, "skipped": f"人在讨论 {job.change_id}（{talking.get('role') or '角色'}），讨论结束后再做"}
        change = project.change(job.change_id)
        with history.because(f"调度器：{job.reason}"):
            return _engine_action_in(project, job, change)


def _engine_action_in(project: Project, job: agents.Job, change: Change) -> dict:
    try:
        if job.action == "start":
            infos = develop.start(change)
            return {"key": job.key, "ok": True, "note": "已创建工作区：" + "、".join(i["unit"] for i in infos)}
        if job.action == "catch_up":
            return {"key": job.key, **_catch_up(change)}
        if job.action == "auto_release":
            return {"key": job.key, **_auto_release(project, change)}
        if job.action == "void_release":
            with history.gate_purpose("release_recheck"):
                why = release.unusable(change)
            return {"key": job.key, "ok": True, "note": _void_confirmation(project, change, why) if why else "发布确认仍然有效，不用作废"}
        if job.action == "upgrade_lane":
            found = agents.lane_upgrade(change)
            if found is None:
                return {"key": job.key, "ok": True, "note": "通道已经符合规则，不用升级"}
            with change.locked_status() as status:
                notes = _change_lane(change, status, found[0], "engine", found[1])
            return {"key": job.key, "ok": True, "note": "；".join(notes) + f"。原因：{found[1]}"}
        if job.action == "hand_over":  # 闸门没通过、没有角色能修：带着原话交给人，不启动任何角色（审查报告 C4）
            with history.gate_purpose("handoff"):  # 据以交给人的那次闸门运行记进流转记录
                history.gates(change, change.status["stage"], job.results)
            return {"key": job.key, **owners.hand_over(change, job.reason.split("：", 1)[0], job.failures or {}, job.titles)}
        if job.action == "request_review":  # 只差独立审查：引擎请 reviewer 审（下一轮启动 reviewer）
            with history.gate_purpose("review_request"):  # 据以请求审查的那次闸门运行记进流转记录
                history.gates(change, change.status["stage"], job.results)
            notes = review.request(change, None, "engine", job.task)
            return {"key": job.key, "ok": True, "note": "；".join(notes)}
        if job.action == "rereview":  # 人签名之后的重新审查有了结论（或签名已经用不了）：引擎核对后生效或作废（9.4）
            return {"key": job.key, **_settle_rereview(change)}
        if job.action == "submit":  # 这个阶段的闸门都通过了（或只剩归人回答的待定问题）：引擎自己提交出阶段
            if change.status["state"] != "in_progress":
                return {"key": job.key, "ok": True, "note": f"已经是 {change.status['state']}，不用提交"}
            code, _, text = _submit(change)
            return {"key": job.key, "ok": code == 0, "note": text}
        return {"key": job.key, **_merge_and_submit(change)}
    except AipmError as e:
        state = project.change(job.change_id).status["state"]
        if job.action == "catch_up" and state in ("in_progress", "awaiting_approval"):
            return {"key": job.key, **_hand_to_human(change, "跟上主干时合并不了，重试解决不了", {"跟上主干": [str(e)]}, {}, str(e))}
        if job.action != "merge_submit" or state != "in_progress":
            return {"key": job.key, "ok": False, "note": str(e)}
        # 合并不了（冲突、工作区不对）不是重试能解决的，也没有哪个角色能修
        return {"key": job.key, **_hand_to_human(change, "引擎合并各角色的产出时出错，重试解决不了", {"合并": [str(e)]}, {}, str(e))}


def _catch_up(change: Change) -> dict:
    """主干前进了：把它合进变更的工作区，重新过当前阶段的闸门。

    合并之后没通过的项按归属分（owners.route）：归人的（例如测试或契约一致性 R1、R2，是两个各自通过了闸门的变更合在一起出的问题，
    哪个角色都修不了）直接交给人；归这个阶段的角色的照常留给它（调度器下一轮启动它时写进任务说明），审批时也会重新核对。"""
    note = workspace.catch_up(change)
    if workspace.follow_trunk(change, dict(change.status)):  # 进入过 develop 的（退回上游、或在 deploy）：起点跟着合进来的主干移
        with history.because("跟上主干"), change.locked_status() as status:
            moved = workspace.follow_trunk(change, status)
        note += f"；{moved}" if moved else ""
    stage = change.status["stage"]
    with history.gate_purpose("catch_up"):
        results = gates.run(change, stage)
    failed = {r.id: r.messages for r in results if r.status == "fail"}
    routed = owners.route(change, stage, results)
    if routed.human:
        return _hand_to_human(change, f"跟上主干之后 {stage} 阶段的闸门没有通过，没有角色能修", routed.human, routed.titles, note)
    return {"ok": True, "note": note + "。重新过 " + stage + " 阶段的闸门：" + ("全部通过" if not failed else "没通过的 " + "、".join(failed))}


def _merge_and_submit(change: Change) -> dict:
    """各角色都做完之后：核对、合并、过闸门。

    哪个角色的产出有问题，就把它的任务重新打开，带上原因退回去：
    合并前核对不过的退回给那个角色；合并后的闸门失败按归属分（gates.OWNERS、owners.route）：
    测试不过归 dev（它认为测试有错可以提出争议），登记的测试核对不上的（V7、V9）归写那个测试的角色，
    这次变更自己的测试偶发失败归写它的角色，以前的变更交付的测试（V8）归任务范围包含那个文件的角色。
    没有归属的（合并冲突、别的闸门不过、分不出是谁的）引擎处理不了，带着原话直接交给人。"""
    _, problems = develop.precheck(change)
    if problems:
        sent = [owners.send_back(change, role, "merge", found) for role, found in problems.items()]
        listed = "\n  ".join(p for found in problems.values() for p in found)
        return {"ok": False, "handed_off": all(ok for ok, _ in sent),
                "note": "合并前检查未通过，未做任何合并：\n  " + listed + "\n" + "；".join(note for _, note in sent)}
    notes = develop.merge(change)
    code, data, text = _submit(change)
    found = change.status.get("incident")
    v9 = next((c for c in data.get("checks") or [] if c["id"] == "V9"), None)
    if found and v9 and v9["status"] != "skip":  # 埋点：复现测试核对的结果（V9 只对事故的修复适用）
        agents.log_event(change.project, "reproduction", change=change.id, incident=found["signal"], ok=v9["status"] == "pass",
                         why="；".join(v9["messages"])[:300])
    if code == 0:
        if found:
            agents.log_event(change.project, "fix_developed", change=change.id, incident=found["signal"], ok=True)
        return {"ok": True, "note": "；".join(notes) + "。" + text}
    results = [gates.Result(c["id"], c["title"], c["status"], c["messages"], owned=c.get("owned")) for c in data["checks"]]
    routed = owners.route(change, "develop", results)
    stray = {g: ms for o, gs in routed.roles().items() for g, ms in gs.items()}  # develop 里落不到工作单元上的角色（例如 architect）
    if routed.human or routed.engine or routed.approval or stray:  # 没有哪个单元能修，重试也不会变：带着原话直接交给人，不空转到“没有进展”
        nobody = {**routed.human, **routed.engine, **routed.approval, **stray}
        if found and "V9" in nobody:  # 复现测试没法核对（没有登记、没配置逐个核对的命令、找不到出问题的提交）：复现不了，交给人
            incident.hand_over(change.project, found["signal"], "not_reproducible",
                               f"修复变更 {change.id} 的复现测试没法核对：{'；'.join(nobody['V9'])[:600]}", change.id)
        return owners.hand_over(change, "develop 阶段的闸门没有通过，而且不是哪个角色能修的", nobody, routed.titles,
                                "；".join(notes) + "。" + text)
    if not routed.units() and routed.review:
        # 其余 develop 闸门都通过了，只差独立的代码审查：引擎请 reviewer 审这个提交（下一轮启动 reviewer）。审查只能拦，不能放：
        # 审查通过之后照样重新运行全部闸门
        context = [f"{c['id']} {c['title']}：{MARK[c['status']]}" + (f"（{'；'.join(c['messages'])[:200]}）" if c["messages"] else "")
                   for c in data["checks"] if c["id"] != "V10"]
        asked = review.request(change, None, "engine", "code", context=context)
        return {"ok": False, "handed_off": True, "note": "；".join(notes) + "。其余闸门都通过了：" + "；".join(asked)}
    sent = []
    for uid, failed in sorted(routed.units().items()):  # 同一个工作单元只退回一次，原因合在一起
        reasons = [m for ms in failed.values() for m in ms]
        flaky = any("时过时不过" in m for m in reasons)
        impl = (develop.unit_of(change, uid) or units.Unit(uid, "test")).cls == "impl"
        if impl and ("V2" in failed or "V10" in failed):
            notes += develop.sync(change, only=(uid,))  # 实现类要看到测试（和审查者看到的合并后的内容）才能修
        kind = ("reproduce" if "V9" in failed else "flaky" if flaky else "tests" if set(failed) == {"V2"} and impl
                else "review" if set(failed) == {"V10"} else "quality" if all(quality.ID.match(g) for g in failed)
                else "evidence")
        sent.append(owners.send_back(change, uid, kind, reasons, gate="、".join(failed)))
    return {"ok": False, "handed_off": all(ok for ok, _ in sent),
            "note": "；".join(notes) + "。" + text + "\n" + "；".join(note for _, note in sent)}


def _hand_to_human(change: Change, what: str, failed: dict[str, list[str]], titles: dict[str, str], note: str) -> dict:
    """没有归属的失败：暂停变更，带着原话交给人（owners.hand_over）。"""
    return owners.hand_over(change, what, failed, titles, note)


def _job_line(j: agents.Job) -> str:
    who = j.role or "引擎"
    where = f"（{j.cwd}）" if j.kind == "agent" else ""
    return f"{j.change_id or '项目'}  {who:<9} {j.reason}{where}"


def cmd_stats(args) -> int:
    """汇总埋点：每种模型、每个角色、每个变更花了多少，哪里出过问题。"""
    project = Project(find_project_root())
    data = agents.stats(project, args.change)
    quota = lambda q: "，".join(f"{agents.QUOTA_NAMES.get(k, k)} +{v:g}" for k, v in q.items() if v) or "—"
    lines = ["按模型和角色：", "  模型 / 角色 / 会话 / 失败 / 无进展 / 接续 / 平均轮数 / 分钟 / 美元 / 缓存写入 / 输出 / 额度占用"]
    for r in data["by_model_role"]:
        lines.append(f"  {r['model']} / {r['role']} / {r['sessions']} / {r['failed']} / {r['no_progress']} / {r['resumed']} / {r['avg_turns'] or '—'} / "
                     f"{r['minutes']} / {r['cost_usd']:.2f} / {r['cache_write']} / {r['output']} / {quota(r['quota_used'])}")
    lines += ["", "按变更：", "  变更 / 通道 / 模型 / 会话 / 美元（读不出用量的会话：次数和估算） / 额度占用 / 审查轮数（每轮后剩余阻断） / 变更请求"]
    for r in data["by_change"]:
        crs_text = "，".join(f"{k}×{v}" for k, v in (r.get("change_requests") or {}).items()) or "无"
        unread = f"（读不出 {r['usage_unreadable']} 次，估 {r['cost_assumed_usd']:g}）" if r.get("usage_unreadable") else ""
        lines.append(f"  {r['change']} / {'→'.join(r['lanes']) or '—'} / {'、'.join(r['models'])} / {r['sessions']} / {r['cost_usd']:.2f}{unread} / "
                     f"{quota(r['quota_used'])} / {r['review_rounds']}（{r['blockers_after_each_review']}） / {crs_text}")
    i = data["interventions"]
    lines += ["", f"人工介入：角色上报 {i['escalations']} 次（人回答 {i['answers']} 次），引擎交给人（暂停）{i['handoffs']} 次；"
                  f"偶发失败的判定 {data['flaky']} 次"]
    if data["discussions"]:
        lines += ["", "讨论：", "  对象 / 轮数 / 失败 / 分钟 / 美元（读不出用量的轮数和估算）"]
        for t in data["discussions"]:
            unread = f"（读不出 {t['usage_unreadable']} 轮，估 {t['cost_assumed_usd']:g}）" if t["usage_unreadable"] else ""
            lines.append(f"  {t['target']} / {t['turns']} / {t['failed']} / {t['minutes']} / {t['cost_usd']:.2f}{unread}")
    cache = data["cache"]
    names = {"under_5m": "5 分钟以内", "5_to_60m": "5 到 60 分钟", "over_60m": "60 分钟以上", "no_previous": "没有上一次"}
    lines += ["", f"缓存的保留时长（按和上一次的间隔分段，单位：{cache['unit']}；倍数见 agents.cache_pricing）："]
    for side, title in (("background", "后台会话（按模型串起来）"), ("discussion", "讨论（按会话串起来）")):
        part = cache[side]
        lines.append(f"  {title}：算进来 {part['counted']} 次，没有缓存数据的 {part['without_cache_data']} 次")
        for key, b in part["buckets"].items():
            if b["count"]:
                usd = f"，美元 {b['usd_5m']:g} 对 {b['usd_1h']:g}" if b["usd_5m"] is not None else ""
                which = {"5m": "5 分钟更省", "1h": "1 小时更省", "same": "一样"}[b["cheaper"]]
                lines.append(f"    {names[key]}：{b['count']} 次，按 5 分钟 {b['cost_5m']:g}、按 1 小时 {b['cost_1h']:g}{usd}，{which}")
    lines += [f"  配置的问题：{x}" for x in cache["problems"]]
    lines += ["", "需要注意：", *([f"  {a}" for a in data["attention"]] or ["  没有"])]
    emit(args, data, "\n".join(lines) if data["events"] else "还没有埋点记录。运行过 aipm dispatch 之后才有。")
    return 0


def _time_arg(value: str | None, flag: str) -> str | None:
    """--at、--since、--until：2026-01-31T00:00:00Z，或只写日期 2026-01-31（那天 0 点，UTC）。统一成引擎写时间的格式。"""
    if value is None:
        return None
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        text += "T00:00:00Z"
    found = inbox.parse_time(text)
    if found is None or not re.match(r"\d{4}-\d{2}-\d{2}T", text):
        raise AipmError(f"{flag} 的时间 {value} 看不懂：写成 2026-01-31T00:00:00Z（UTC），或只写日期 2026-01-31。")
    return found.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_inbox(args) -> int:
    """待人处理的汇总和调度器的状态（第 27.1、27.2 节）。只读：不产生状态提交，不写流转记录，谁都能运行。"""
    project = Project(find_project_root())
    data = inbox.collect(project, _time_arg(args.at, "--at"))
    emit(args, data, inbox.text(data))
    return 0


def _metrics_text(data: dict) -> str:
    pct = lambda r: "—" if r is None else f"{r * 100:.0f}%"
    span = lambda s: "—" if s is None or s.get("median") is None else \
        f"中位 {inbox.duration_text(int(s['median']))}，最长 {inbox.duration_text(int(s['max']))}"
    scope = "全部记录" if not data["since"] and not data["until"] else f"{data['since'] or '最早'} 到 {data['until'] or '现在'}"
    lines = [f"系统健康（流程类指标，{scope}）"]
    b = data["cr_bounce"]
    lines.append("\n被变更请求打回的比率（进入过 develop 的变更里，该阶段的产出被同意的变更请求改过的比例）：")
    if b is None:
        lines.append(f"  没法算：{data['missing']['cr_bounce']}")
    else:
        for stage, r in b["by_stage"].items():
            lines.append(f"  {stage}（{'、'.join(r['levels'])}）：{r['bounced']}/{r['changes']}，{pct(r['rate'])}"
                         + (f"（{r['why_null']}）" if r["why_null"] else ""))
    d = data["test_disputes"]
    lines.append("\n测试争议的裁决：")
    if d is None:
        lines.append(f"  没法算：{data['missing']['test_disputes']}")
    else:
        v = d["verdicts"]
        lines.append(f"  共 {d['disputes']} 个：实现错 {v['code_wrong']}，测试错 {v['test_wrong']}，规格有歧义 {v['spec_ambiguous']}，"
                     f"判断不了 {v['undecided']}，还没结论 {v['pending']}；转人 {d['escalated_to_human']}；测试错的比例 {pct(d['test_wrong_rate'])}")
    lines.append("\n各通道各阶段的流转时间（走完的每一段；等人的时间单独列，暂缓、已签名等重新审查的时间另算）：")
    if data["flow_times"] is None:
        lines.append(f"  没法算：{data['missing']['flow_times']}")
    else:
        for r in data["flow_times"]:
            lines.append(f"  {r['lane']} / {r['stage']}：{r['visits']} 段；总时长 {span(r['total_seconds'])}；等人 {span(r['human_wait_seconds'])}"
                         + (f"；暂缓 {span(r['suspended_seconds'])}" if r["suspended_seconds"]["max"] else "")
                         + (f"；已签名等重新审查 {span(r['rereview_wait_seconds'])}" if r["rereview_wait_seconds"]["max"] else ""))
    lc = data["lane_changes"]
    lines.append("\n通道变化：")
    if lc is None:
        lines.append(f"  没法算：{data['missing']['lane_changes']}")
    else:
        pairs = "，".join(f"{p['from']}→{p['to']} {p['count']} 次" for p in lc["by_pair"]) or "没有"
        lines.append(f"  {lc['changes_seen']} 个变更；升级 {lc['upgrades']} 次，降级 {lc['downgrades']} 次：{pairs}")
    o = data["outcomes"]
    lines.append("\n成功标准的达成率：")
    if o is None:
        lines.append(f"  没法算：{data['missing']['outcomes']}")
    else:
        c = o["criteria"]
        lines.append(f"  {o['changes']} 个变更：达成 {c['met']}，没达成 {c['not_met']}，等人评估 {c['not_evaluated']}；达成率 {pct(o['rate'])}；"
                     f"还在观察期的 {o['observing']} 个")
    e = data["ai_config_evals"]
    lines.append("\nAI 配置回归（本机）：")
    if e is None:
        lines.append(f"  没有：{data['missing']['ai_config_evals']}")
    else:
        for r in e[-10:]:
            lines.append(f"  {r['at']}{'（冒烟）' if r['smoke'] else ''}：通过率 {pct(r['pass_rate'])}（门槛 {pct(r['min_pass_rate'])}），"
                         f"{'达标' if r['passed'] else '没达标'}，退步 {r['regressions']} 个")
    lines += ["", f"会话、费用和额度见 {data['see_also']['sessions_and_cost']}；可用率和事故见 {data['see_also']['availability_and_incidents']}。"]
    return "\n".join(lines)


def cmd_metrics(args) -> int:
    """流程类的健康指标（第 27.3 节）。只读。"""
    project = Project(find_project_root())
    since, until = _time_arg(args.since, "--since"), _time_arg(args.until, "--until")
    if since and until and since >= until:
        raise AipmError(f"--since（{since}）要早于 --until（{until}）。")
    data = metrics.gather(project, since, until)
    emit(args, data, _metrics_text(data))
    return 0


def _config_value_text(value) -> str:
    if value is None:
        return "（没有设置）"
    if isinstance(value, list):
        return "\n".join(f"    - {a.get('name')}：{'、'.join(map(str, a.get('can') or ['all']))}" + (f"（平台账号 {a['forge']}）" if a.get("forge") else "")
                         if isinstance(a, dict) else f"    - {a}" for a in value) or "    （空）"
    return str(value)


def cmd_config_get(args) -> int:
    """读项目配置（第 27.4 节）：主检出里文件的值和主干上提交了的值。只读，谁都能运行。"""
    project = Project(find_project_root())
    data = configedit.read(project)
    if args.key:
        if args.key not in configedit.KEYS:
            raise AipmError(f"不认识的键 {args.key}。能读的是：{'、'.join(configedit.KEYS)}。")
        data = {**data, "items": {args.key: data["items"][args.key]}, "pending": [k for k in data["pending"] if k == args.key]}
    lines = [f"项目配置（{data['file']}；主干 {data['base_branch']}）"]
    for key, item in data["items"].items():
        value = _config_value_text(item["value"])
        lines.append(f"  {key}（{item['what']}）：" + ("\n" + value if isinstance(item["value"], list) else value))
        if item["same"] is False:
            lines.append(f"    主干上提交的是：" + ("\n" + _config_value_text(item["trunk"]) if isinstance(item["trunk"], list) else _config_value_text(item["trunk"])))
    if data["trunk_problem"]:
        lines.append(f"\n主干上的值读不到：{data['trunk_problem']}")
    if data["pending"]:
        lines.append(f"\n文件里改了、还没提交到主干的：{'、'.join(data['pending'])}。本机的引擎已经按文件里的值运行；"
                     "CI、发布作业和别的机器从主干读，提交（审批人的改动经过评审）合入主干之后才生效。")
    lines += [f"\n文件里审批人名单的问题：{p}" for p in data["approver_problems"]]
    emit(args, data, "\n".join(lines))
    return 0


def _config_written(args, data: dict, what: str) -> int:
    data = {**data, "file": str(configedit.file_path(Project(find_project_root()))), "committed": False,
            "next": "把 aipm.yaml 的这处改动提交到主干（审批人的改动经过评审），CI、发布作业和别的机器才按新值运行；本机的引擎现在就按文件里的值运行。"}
    emit(args, data, f"{what}\n只改了 {data['file']}，没有提交。{data['next']}")
    return 0


def cmd_config_set(args) -> int:
    """改一项配置（第 27.4 节）：只改主检出里 aipm.yaml 的那一行，不提交、不推送。只能由人运行。"""
    _refuse_agents()
    project = Project(find_project_root())
    old, new = configedit.set_value(project, args.key, args.value)
    if old == new:
        data = {"key": args.key, "old": old, "value": new, "changed": False, "file": str(configedit.file_path(project)), "committed": False,
                "next": None}
        emit(args, data, f"{args.key} 已经是 {new}，没有改动。")
        return 0
    return _config_written(args, {"key": args.key, "old": old, "value": new, "changed": True}, f"{args.key}：{old} → {new}")


def cmd_config_approver(args) -> int:
    """登记、修改、删除审批人（第 27.4 节）：只动名单里那一项的那几行。只能由人运行。"""
    _refuse_agents()
    project = Project(find_project_root())
    op = args.approver_command
    if op == "add":
        entry = configedit.add(project, args.name, configedit.public_key_arg(args.public_key), args.can, args.forge)
        what = f"登记了审批人 {entry['name']}（{'、'.join(entry['can'])}）。"
    elif op == "update":
        key = configedit.public_key_arg(args.public_key) if args.public_key is not None else None
        entry = configedit.update(project, args.name, key, args.can, args.forge, args.no_forge)
        what = f"改了审批人 {entry['name']}（现在：{'、'.join(entry['can'])}）。"
    elif op == "rename":
        entry = configedit.rename(project, args.name, args.to)
        what = f"审批人 {args.name} 改名为 {entry['name']}。"
    else:
        entry = configedit.remove(project, args.name)
        what = f"删掉了审批人 {entry.get('name')}。"
    return _config_written(args, {"op": op, "approver": entry, "changed": True}, what)


def cmd_config_env(args) -> int:
    """agents.env 加、删一个名字（会话还能拿到的环境变量；只是名字，值在运行调度器的环境里）。只改 aipm.yaml 的那一处。只能由人运行。"""
    _refuse_agents()
    project = Project(find_project_root())
    op = args.env_command
    cover = None
    if op == "add":
        old, new, cover = configedit.env_add(project, args.name)
    else:
        old, new = configedit.env_remove(project, args.name)
    data = {"op": op, "name": args.name.strip(), "old": old, "env": new, "changed": old != new, "covered_by": cover}
    if old == new:
        why = (f"agents.env 里的 {cover} 已经包括 {args.name.strip()}" if cover
               else f"agents.env 里已经有 {args.name.strip()}" if op == "add" else f"agents.env 里没有 {args.name.strip()}")
        data.update({"file": str(configedit.file_path(project)), "committed": False, "next": None})
        emit(args, data, f"{why}，没有改动。")
        return 0
    what = f"agents.env：{'加上了' if op == 'add' else '删掉了'} {args.name.strip()}（现在：{', '.join(map(str, new)) or '空'}）。"
    return _config_written(args, data, what)


def cmd_onboard_start(args) -> int:
    """记下要做项目初始化，由调度器来做（03-workbench.md 9.15）。不签名。只能由人（客户端）运行。"""
    _refuse_agents()
    project = Project(find_project_root())
    new = onboard.start(project, args.again)
    data = onboard.show(project)
    emit(args, {**data, "started": new}, "记下了，下一次调度开始初始化（aipm dispatch）。用 aipm onboard show 看做到哪一步" if new else
         f"初始化{'已经做完了' if data['state'] == 'done' else '已经在做了'}，没有改动。要重新做用 --again")
    return 0


def cmd_onboard_show(args) -> int:
    """项目初始化做到哪一步、结果（只读，9.15）。"""
    d = onboard.show(Project(find_project_root()))
    name = {"none": "没有做过", "queued": "等着做", "running": "正在做", "done": "做完了", "blocked": "停下了，等人处理"}[d["state"]]
    lines = [f"项目初始化：{name}" + (f"（{d['step']}，第 {d['attempt']}/{d['max_attempts']} 次）" if d["step"] else "")
             + ("。还有空着的配置，用 aipm onboard start 开始" if d["needed"] else "")]
    lines += [f"  {x}" for x in (d["summary"], d["problem"] and f"原因：{d['problem']}", *d["isolation"]["lines"]) if x]
    lines += [f"  {k}：{c['value'] or '（空）'}\n    {'验证过' if c['verified'] else '没有验证'}：{c['detail']}" for k, c in d["commands"].items()]
    lines += [f"  {k}：{'、'.join(p['value'])}" for k, p in d["paths"].items()] + [f"  要你处理：{t}" for t in d["todo"]]
    lines += [f"  注意：{n}" for n in d["notes"]] + ([f"  会话日志：{d['log']}"] if d["log"] else [])
    emit(args, d, "\n".join(lines))
    return 0


def cmd_discuss(args) -> int:
    """aipm discuss <变更|草稿|候选>：人和这个阶段的角色讨论（03-workbench.md 9.3，02-engine.md 第 30 节）。
    标准输入一行一个 JSON（message、interrupt、end、ping），标准输出一行一个 JSON；字段见 30.3。只能由人（客户端）运行。"""
    _refuse_agents()
    project = Project(find_project_root())

    def run_queued(argv: list[str]) -> tuple[int, str]:  # 候选的讨论：代执行会话留进待办箱的 aipm candidate draft
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            code = main(argv)
        return code, buffer.getvalue()

    return discuss.run(project, args.target, fresh=args.new, check_only=args.check, run_queued=run_queued)


def _dispatch_lock(project: Project):
    """同一个项目同一时间只有一个调度器在推进，引擎自己的动作（合并、升级通道、暂停）不会撞在一起。
    返回（持有锁的文件，None）或（None，正在运行的那一个的说明）。锁随进程结束自动释放，不会留下死锁。"""
    path = project.root / ".aipm" / "locks" / "dispatch.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.seek(0)
        holder = lock.read().strip() or "说不清是哪个进程"
        lock.close()
        return None, holder
    lock.seek(0)
    lock.truncate()
    lock.write(inbox.lock_text(os.getpid(), now()))
    lock.flush()
    return lock, None


def cmd_dispatch(args) -> int:
    """看一眼仓库状态，启动现在该工作的角色，等它们结束。供定时任务或 CI 反复调用。"""
    if os.environ.get("AIPM_ROLE"):
        raise AipmError("调度器不能在 agent 会话里运行。")
    project = Project(find_project_root())
    if args.dry_run:  # 只看计划，不改任何东西，不用排队
        return _dispatch(args, project)
    lock, holder = _dispatch_lock(project)
    if lock is None:
        # 定时任务撞上上一次还没跑完是正常的，不算失败。也不算一次调度：不改“最近一次调度”的记录
        emit(args, {"skipped": True, "running": holder, "rounds": []},
             f"已有一个 aipm dispatch 在运行（{holder}），这次什么都没做。等它结束后再运行；"
             "它卡住了就结束那个进程，锁随进程结束自动释放")
        return 0
    # 最近一次调度的开始、结束和结果记在本机（和调度锁放在一起，不进状态分支）：没有事情可做的那一次也记，
    # 但不能因此产生状态提交（一天一千多次调度）。待人处理的汇总（aipm inbox）读它，03-workbench.md 第 7 节、9.2
    with lock:  # 记录在锁里写：下一次调度要等这次写完才开始，不会被这次晚到的记录盖掉
        lock.seek(0)
        started = inbox.parse_lock(lock.read())[1] or now()
        summary, code, error = {}, EXIT_ERROR, None
        try:
            code = _dispatch(args, project, summary)
            return code
        except AipmError as e:
            error = str(e)
            raise
        except Exception as e:
            error = f"{type(e).__name__}：{e}"
            raise
        finally:
            try:
                inbox.record_dispatch(project, os.getpid(), started, now(), code, summary, error)
            except OSError as e:  # 记不下只提示，不影响调度本身的结果
                print(f"提示：最近一次调度的记录没写下来（{e}），aipm inbox 里看到的会是上一次的", file=sys.stderr)


def _dispatch(args, project: Project, summary: dict | None = None) -> int:
    conf = agents.settings(project)
    if args.retry:
        state = agents.load_state(project)
        if state.pop(args.retry, None) is None:
            raise AipmError(f"没有记录 {args.retry}。")
        agents.save_state(project, state)

    def run_queued(argv: list[str]) -> tuple[int, str]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            code = main(argv)
        return code, buffer.getvalue()

    def drain() -> list[dict]:
        if args.dry_run:
            return []
        done = agents.drain(project, run_queued)
        for d in done:
            lines.append(f"  代 {d['role']} 执行：aipm {' '.join(d['argv'])} → {'完成' if d['ok'] else '失败：' + d['output'][-300:]}")
        failed = [d for d in done if not d["ok"]]
        if failed:  # 留给下一次启动这个角色时告诉它
            state = agents.load_state(project)
            for d in failed:
                state.setdefault("_outbox_errors", {}).setdefault(f"{d.get('candidate') or d['change']}:{d.get('unit') or d['role']}", []).append(
                    f"上次你运行的 aipm {' '.join(d['argv'])} 没有成功：{d['output'][-300:]}")
            agents.save_state(project, state)
        return done

    rounds, lines = [], []
    refused_sessions = unstarted_sessions = False
    for number in range(1, (args.rounds or 1) + 1):
        lines.append(f"第 {number} 轮：")
        if not args.dry_run:  # 工作区丢了的找回来，关闭了的清理掉
            for cid in project.change_ids():
                if project.change(cid).live and not discuss.active(project, cid):  # 讨论开着的变更：工作区归讨论用（第 30 节）
                    workspace.ensure(project.change(cid))
            lines += [f"  {n}" for n in workspace.sweep(project)]
            # 没有发布凭据的调度器（--no-release）不查：查出事故要回滚。限定了角色的也不查
            if number == 1 and not args.role and not getattr(args, "no_release", False):
                lines += [f"  {n}" for n in _watch_live(project, args.change)]
            lines += [f"  {n}" for n in incident.sync(project)]  # 事故的修复停下来了：结局记为交给人，通知人
        drained = drain()  # 上一次调用留下的
        jobs, waiting = agents.plan(project, args.change, args.role)
        errors = agents.load_state(project).get("_outbox_errors") or {}
        for j in jobs:
            j.details += errors.get(f"{j.change_id or j.candidate}:{j.unit or j.role}", [])
        costly = {j.change_id for j in jobs if j.kind == "agent" and agents.over_budget(project, j.change_id) is not None}
        for cid in sorted(c for c in costly if c):
            total, limit, guess = agents.cost_pause(project, cid)
            lines.append(f"  {cid} 的 agent 费用已到 {total:.2f} 美元{guess}，超过上限 {limit} 美元：已暂停，等人决定（aipm resume 会把费用清零后继续）")
        # 审查谈不拢（轮数用完）由审查的闸门（D4、A4、V10）归给人，和别的闸门失败一样交给人（owners.hand_over）
        stuck: dict = {}
        edited = {}
        if not args.dry_run:
            for cid in (c for c in project.change_ids() if args.change in (None, c)):
                found = agents.approved_docs_edited(project.change(cid))
                if found:
                    edited[cid] = agents.hand_over_edited_docs(project, cid, found)
                    lines.append(f"  {cid} 已批准的文档被改动：已暂停，交给人处理（信号 {edited[cid]}）。{'；'.join(found)}")
        if costly or stuck or edited:
            jobs, waiting = agents.plan(project, args.change, args.role)
        if getattr(args, "no_release", False):  # 这里没有发布凭据（CI 的调度作业）：按策略确认的发布留给发布作业（第 21 节）
            held = [j for j in jobs if j.action == "auto_release"]
            jobs = [j for j in jobs if j not in held]
            waiting += [agents.Waiting(j.change_id, "按 auto_release 策略确认的发布：这个调度器带着 --no-release，"
                                                    "留给有发布凭据的发布作业（aipm deploy ready、aipm deploy run）") for j in held]
        if not args.dry_run:  # 决定这一轮做什么时观察到的偶发失败：引擎据此行动，每一次都记下来（审查报告 C6）
            for j in jobs:
                if j.findings and j.change_id:
                    flaky.record_findings(project.change(j.change_id), j.findings)
        state = agents.load_state(project)
        limit = conf.get("max_no_progress", 2)
        stalled = [j for j in jobs if j.action != "onboard" and state.get(j.key, {}).get("no_progress", 0) >= limit]  # 初始化有自己的次数（9.15）
        jobs = [j for j in jobs if j not in stalled]
        waiting += [agents.Waiting(j.change_id, f"{j.role or '引擎'} 已连续 {limit} 次没有进展，不再自动重试（aipm dispatch --retry {j.key}）") for j in stalled]
        entry = {"round": number, "jobs": [j.as_dict() for j in jobs], "queued": drained,
                 "waiting": [{"change_id": w.change_id, "reason": w.reason} for w in waiting], "results": []}
        rounds.append(entry)
        lines.append(f"  {len(jobs)} 件事" if jobs else "  没有可以自动推进的事")
        lines += [f"  {_job_line(j)}" for j in jobs]
        if number == 1 or not jobs:
            lines += [f"  等待：{w.change_id or '项目'}  {w.reason}" for w in waiting]
        if args.dry_run or not jobs:
            break
        if any(j.kind == "agent" for j in jobs):  # 会话不碰网络：要建信号、候选时先用本机预先占好的编号（第 25.4 节）
            from . import ids
            try:
                lines += [f"  {n}" for n in ids.top_up(project, ("SIG", "CAND"))]
            except AipmError as e:
                lines.append(f"  预先占编号没有成功（{e}）：会话要建信号、候选时用本机号段里的编号，推送之前补占")

        # 引擎动作先做（它们会改变接下来该启动谁），agent 会话并行
        for job in (j for j in jobs if j.kind == "engine"):
            result = _engine_action(project, job)
            entry["results"].append(result)
            if result.get("skipped"):  # 讨论刚好打开了、或这件事已经在别处执行：这一轮不做，不算没有进展
                lines.append(f"  引擎：跳过，{result['skipped']}")
                continue
            moved = result["ok"] or result.get("handed_off", False)  # 退回返工也算有进展：事情交到了角色手里
            outcome = "完成" if result["ok"] else "已暂停，交给人" if result.get("paused") else "已退回返工" if moved else "未完成"
            lines.append(f"  引擎：{outcome}。{result['note']}")
            count, hit = agents.record(project, job, {"ok": moved, "progressed": moved, "exit": 0 if result["ok"] else 1,
                                                    "timed_out": False, "log": "", "started_at": now()})
            if hit:
                lines.append(f"  已暂停并提醒人处理（信号 {agents.stall(project, job, count)}）")
        hold = None if args.dry_run else agents.quota_hold(project)
        if hold and any(j.kind == "agent" for j in jobs):  # 额度快用完：引擎自己的事照做，会话等重置后再启动
            jobs = [j for j in jobs if j.kind != "agent"]
            entry["jobs"] = [j.as_dict() for j in jobs]
            entry["waiting"].append({"change_id": None, "reason": hold})
            lines.append(f"  暂不启动会话：{hold}")
            agents.log_event(project, "hold", why=hold)
        sessions, rework_before = [], {}
        for j in (j for j in jobs if j.kind == "agent"):
            if j.sendback is None or not j.change_id:
                sessions.append(j)
                continue
            # plan、design、architect、deploy：带着它该修的闸门失败再启动它，算一次返工，次数用完交给人（审查报告 C4）
            previous = copy.deepcopy((project.change(j.change_id).status.get("rework") or {}).get(j.role))
            go, note = owners.relaunch(project.change(j.change_id), j.role, j.sendback)
            if go:
                rework_before[j.key] = previous
                j.details += [note] if note else []
                sessions.append(j)
            else:
                lines.append(f"  {j.change_id} {j.role}：{note}")
                entry["results"].append({"key": j.key, "ok": False, "handed_off": True, "paused": True, "note": note, "skipped": note})
        for j in [j for j in sessions if j.action == "onboard"]:  # 项目初始化：先过隔离自检。用不上时它自己停下，不影响别的会话（9.15）
            why = onboard.begin(project, j)
            if why:
                sessions.remove(j)
                lines.append(f"  项目初始化：{why}")
                entry["results"].append({"key": j.key, "skipped": why})
        if sessions and not conf.get("command"):
            raise AipmError("aipm.yaml 没有配置 agents.command（用来启动 agent 会话的命令）。用 --dry-run 可以只看计划。")
        guarded = agents.protections(project)
        if sessions and not guarded["hooked"]:
            # 换了启动命令、或命令没有把引擎的 hook 交给会话：不假装受保护，说清楚哪些还在、哪些不在（审查报告 G8，第 24 节）
            lines.append(f"  注意：{guarded['why']}，会话不受引擎的 Bash、读写守卫约束（见 docs/design/02-engine.md 第 14、24 节）。")
            lines += [f"    不在了：{x}" for x in guarded["lost"]]
            lines += [f"    仍然在：{x}" for x in guarded["kept"]]
            entry["unguarded"] = guarded["why"]
        if sessions:  # 操作系统级的隔离（第 26 节）：required 而用不上时不启动；warn 时照常启动，写明没有隔离
            box = isolation.plan(project, "session")
            notice = isolation.legacy_notice(project) if box.status == "legacy" and not args.json else None  # 文字输出里才算提示过
            if notice:
                lines.append(f"  {notice}")
            if box.status == "refused":
                lines.append(f"  {box.label()}")
                entry["isolation"] = {"status": box.status, "why": box.why}
                entry["results"] += [{"key": j.key, "skipped": box.label(), "isolation": "refused"} for j in sessions]
                refused_sessions, sessions = True, []
            elif box.status == "unisolated":
                lines.append(f"  注意：{box.label()}。会话里的代码读得到私钥、状态分支的检出，写得到主检出（docs/design/isolation.md）")
                entry["isolation"] = {"status": box.status, "why": box.why}
        for j in (j for j in sessions if j.candidate):  # 候选的需求文档：起草中（评审页显示“AI 正在起草需求文档”）
            if reqdoc.doc_meta(maintain.candidate(project, j.candidate))["state"] != "drafting":
                reqdoc.set_state(project, j.candidate, "drafting", "调度器启动 planner 起草")
        with ThreadPoolExecutor(max_workers=max(1, conf.get("max_parallel", 3))) as pool:
            results = list(pool.map(lambda j: (onboard if j.action == "onboard" else agents).launch(project, j), sessions))
        if sessions:  # 会话可能改了被 git 忽略的文件（提交和干净与否看不出来）：之前的检查结果不再复用（审查报告 G5）
            checks.forget()
        for job, result in zip(sessions, results):
            entry["results"].append(result)
            if result.get("skipped"):
                lines.append(f"  {job.role}：跳过，{result['skipped']}")
                continue
            if job.role == "triager" and result["ok"]:  # 人对 triager 上报的问题的回答已经带给它了
                _mark_answers_delivered(project)
            outcome = "超时" if result["timed_out"] else ("结束" if result["ok"] else f"失败（退出码 {result['exit']}）")
            cost = f"，{result['cost_usd']:.2f} 美元（{result['model']}，{result['turns']} 轮）" if result.get("cost_usd") is not None else ""
            if result.get("usage") == "unreadable":  # 如实标明：读不出不是 0 美元
                cost = f"，用量读不出（{result.get('usage_problem')}），按 {result.get('cost_assumed_usd'):g} 美元计入费用上限"
            count, hit = agents.record(project, job, result)
            quota = agents.quota_text(result.get("quota"), result.get("quota_used"))
            who = job.role if not job.unit or job.unit == job.role else f"{job.role}（{job.unit}）"
            if result.get("not_started"):
                # 会话没有启动起来（模型一个 token 都没用）：不是这个角色的活没做好，不算它没有进展，也不算一次返工
                if job.key in rework_before and job.change_id:
                    owners.undo_relaunch(project.change(job.change_id), job.role, rework_before[job.key])
                lines.append(f"  {who}：没有启动起来（{result['not_started']}）。模型一个 token 都没有用，不算 {job.role} 没有进展。日志 {result['log']}")
                unstarted_sessions = unstarted_sessions or job.action == "onboard"
                continue
            lines.append(f"  {who}：{outcome}，{'有进展' if result['progressed'] else '没有进展'}{cost}{'，' + quota if quota else ''}。日志 {result['log']}")
            if hit and job.action != "onboard":
                lines.append(f"  {job.role} 连续 {count} 次没有进展：已暂停并提醒人处理（信号 {agents.stall(project, job, count)}）")
        # 初始化的会话没有启动起来由它自己数、自己停下（9.15），不再另发一条提醒；启动起来了照样说明会话能启动
        launched = [(j, r) for j, r in zip(sessions, results) if not r.get("skipped") and not (j.action == "onboard" and r.get("not_started"))]
        trouble = agents.startup_check(project, launched) if launched else None
        if trouble and any(r.get("not_started") for _, r in launched):
            unstarted_sessions = True
            entry["not_started"] = trouble
            if trouble.get("raised"):
                lines.append(f"  会话连续 {agents.NOT_STARTED_LIMIT} 次没有启动起来：已提醒人处理（信号 {trouble['raised']}）。原因消除后再运行 aipm dispatch")
        if sessions:  # 这些角色的问题已经带给它们了
            state = agents.load_state(project)
            for j, r in zip(sessions, results):
                if not r.get("not_started"):  # 没有启动起来的会话什么也没看到：留着，下次再带给它
                    (state.get("_outbox_errors") or {}).pop(f"{j.change_id or j.candidate}:{j.unit or j.role}", None)
            agents.save_state(project, state)
        entry["queued"] += drain()  # 会话刚留下的，马上执行，下一轮就能看到结果
        lines += [f"  {n}" for n in incident.sync(project)]
        store.checkpoint(f"第 {number} 轮")  # 一轮可能要几十分钟，不等整个调度结束才让别处看到
        for j, r in zip(sessions, results):  # 放在最后：核对要真的运行项目的测试，别的变更这一轮的事先做完
            if j.action == "onboard":
                lines.append(f"  项目初始化：{onboard.finish(project, j, r)}")
        if entry.get("not_started", {}).get("signal"):  # 已经提醒过人了还是启动不了：这次调度不再一轮一轮地试
            break
    final = agents.load_state(project)
    if summary is not None:  # 最近一次调度的结果摘要（aipm inbox 的 dispatcher.last），取这次输出里现成的数
        summary.update(inbox.dispatch_summary(rounds, refused_sessions, unstarted_sessions))
    emit(args, {"rounds": rounds, "cost_usd": final.get("_cost") or {}, "unmetered": final.get("_unmetered") or {},
                "quota": final.get("_quota") or {}, "quota_used": final.get("_quota_used") or {},
                "not_started": final.get("_not_started")}, "\n".join(lines))
    # 会话因为隔离用不上没有启动、或启动了但没有启动起来：结果否定，定时任务能告警
    return EXIT_NO if refused_sessions or unstarted_sessions else 0


def _mark_answers_delivered(project: Project) -> None:
    with maintain.project_lock(project):
        for s in maintain.signals(project):
            question = s.get("question") or {}
            answer = question.get("answer")
            if question.get("role") == "triager" and answer and not answer.get("delivered"):
                answer["delivered"] = True
                maintain._save(project, "signal", s)


def cmd_lane_verify(args) -> int:
    """用实际改动核对通道。只升不降：命中升级规则时，--apply 会把通道提升到要求的级别。"""
    change = Project(find_project_root()).resolve_change(args.change)
    v = lanes.verify(change)
    lines = [f"{change.id}：当前通道 {v['lane']}"]
    applied: list[str] = []
    if not v["determinable"]:
        lines.append("不在 git 仓库里或找不到主干分支，无法校验通道")
        emit(args, {"change_id": change.id, **v, "applied": applied}, "\n".join(lines))
        return 1
    lines += [f"  需要升级到 {e['min_lane']}：{e['reason']}" for e in v["escalations"]]
    if v["escalations"] and args.apply:
        reason = "；".join(e["reason"] for e in v["escalations"])
        with change.locked_status() as status:
            applied = _change_lane(change, status, v["required"], os.environ.get("AIPM_ROLE") or "ci", reason)
        lines += [f"  {n}" for n in applied]
        v = lanes.verify(change)
    lines += [f"  违反通道限制：{x}" for x in v["violations"]]
    ok = not v["escalations"] and not v["violations"]
    if ok and not applied:
        lines.append("  符合当前通道的规则")
    elif v["escalations"]:
        lines.append("  运行 aipm lane verify --apply 升级通道")
    emit(args, {"change_id": change.id, **v, "applied": applied}, "\n".join(lines))
    return 0 if ok else 1


def cmd_lane_set(args) -> int:
    """人工指定通道。这是降级的唯一途径。"""
    change, by = _human_change(args, "lane", wait="改通道", lane=args.lane, reason=args.reason)
    if args.lane not in change.project.lanes:
        raise AipmError(f"lanes.yaml 里没有通道 {args.lane}。")
    with change.locked_status() as status:
        if status["lane"] == args.lane:
            raise AipmError(f"{change.id} 已经在 {args.lane} 通道。")
        if status["state"] in ("done", "cancelled"):
            raise AipmError(f"{change.id} 已经是 {status['state']}。")
        notes = _change_lane(change, status, args.lane, by, args.reason)
    emit(args, {"change_id": change.id, "lane": args.lane, "notes": notes}, f"{change.id}：" + "；".join(notes))
    return 0


def cmd_regress(args) -> int:
    """人工把变更退回到更早的阶段。熔断后用它退回 architect。"""
    change, by = _human_change(args, "regress", wait="退回", to=args.to, reason=args.reason)
    with change.locked_status() as status:
        if status["state"] in ("done", "cancelled"):
            raise AipmError(f"{change.id} 已经是 {status['state']}。")
        if handoff.suspended(status):  # 暂缓期间只能恢复或废弃：退回会回到进行中，角色重新开工，和“先停下来”相反
            raise AipmError(handoff.suspended_hint(change.id, status) + "。要退回，恢复之后再退回")
        if crs.STAGE_ORDER.index(args.to) >= crs.STAGE_ORDER.index(status["stage"]):
            raise AipmError(f"只能退回到 {status['stage']} 之前的阶段。")
        if args.to not in change.lane["stages"]:
            raise AipmError(f"{status['lane']} 通道没有 {args.to} 阶段。")
        closed = _reset_and_regress(change, status, args.to, by, args.reason)
        for q in agents.open_questions(status):  # 退回了：还没回答的上报问题随之作废，记成人的回答（不然调度器会一直等它）
            q["answer"] = {"by": by, "at": now(), "text": f"（变更退回 {args.to} 阶段，这个问题作废：{args.reason}）"}
            closed.append(q["id"])
    text = f"{change.id}：已退回 {args.to} 阶段，全部任务重置。" + (f"已关闭变更请求和上报的问题：{', '.join(closed)}" if closed else "")
    emit(args, {"change_id": change.id, "stage": args.to, "closed": closed}, text)
    return 0


def cmd_suspend(args) -> int:
    """人主动暂缓一个上线之前的变更（02-engine.md 19.7）：变更转为暂停，暂停原因是“暂缓”。不关工作区，分支和进度留着，
    什么计数都不清；调度器不再为它启动角色，正在运行的会话跑完当前这一次（不去结束它）。恢复用 aipm resume。"""
    _refuse_agents()
    project = Project(find_project_root())
    change = project.resolve_change(args.change)
    problem = handoff.suspend_problem(change.status)  # 签名之前先看一眼，明显做不了的不用签名
    if problem:
        raise AipmError(f"{change.id} {problem}。")
    reason = " ".join(args.reason.split())
    if not reason:
        raise AipmError("暂缓要写理由（--reason）：为什么现在停下来，什么时候、什么条件下再继续。")
    _refuse_while_releasing(change)
    by = signing.human(project, args, "suspend", {"change": change.id, "reason": reason})[0]
    with change.locked_status() as status:
        record = handoff.suspend(project, change.id, status, by, reason)
    running = agents.running_sessions(project, change.id)
    winding = (f"还有 {len(running)} 个会话在运行（{'、'.join(r['role'] or r['key'] for r in running)}），"
               "跑完当前这一次就停，引擎不会再启动新的" if running else "没有会话在运行")
    before = record["from"] + ("，原来的暂停原因留着，恢复后照旧等人处理" if record["from"] == "blocked" else "")
    emit(args, {"change_id": change.id, "state": "blocked", "suspended": True, "from": record["from"], "running_sessions": running},
         f"{change.id}：{by} 暂缓了这个变更（暂缓之前是 {before}）。理由：{reason}。{winding}。"
         f"工作区和分支都留着；继续用 aipm resume --change {change.id} --reason \"<理由>\"")
    return 0


def cmd_resume(args) -> int:
    """人工解除暂停，让变更在当前阶段继续。人主动暂缓的变更走另一条路（_resume_suspended）：回到暂缓之前的状态，什么计数都不清。"""
    _refuse_agents()
    found = Project(find_project_root()).resolve_change(args.change)
    discuss.refuse_if_open(found.project, found.id, "恢复")  # 讨论开着时不恢复（第 30 节）：暂缓、取消随时能做
    if handoff.suspended(found.status):
        return _resume_suspended(args)
    change, by = _human_change(args, "resume", reason=args.reason)
    with change.locked_status() as status:
        if status["state"] != "blocked":
            raise AipmError(f"{change.id} 当前状态是 {status['state']}，没有被暂停。")
        if handoff.suspended(status):
            raise AipmError(f"{change.id} 在签名期间被暂缓了，没有解除暂停。重新运行 aipm resume")
        reason = status["blocked_reason"]
        key = (status.get("paused") or {}).get("key") or reason
        if key in status["change_requests"]["open"]:
            raise AipmError(f"{change.id} 在等变更请求 {key} 的裁决，请用 aipm cr resolve。")
        asked = agents.open_questions(status)
        if asked:  # 上报的问题回答了才能继续：回答本身会解除因上报的暂停
            raise AipmError(f"{change.id} 有上报的问题还没回答：" + "；".join(f"{q['id']}（{q['role']}）{q['text'][:200]}" for q in asked)
                            + f"。用 aipm answer <问题> --change {change.id} --text \"<回答>\" 回答")
        if key == "circuit_breaker":
            status["change_requests"]["l2_plus_count"] = 0
        for t in status["tests"].values():
            if t["status"] == "failing":
                t.update(fix_attempts=0, reset_used=False)
        for entry in (status.get("rework") or {}).values():
            entry.update(attempts=0, reset_used=False)  # 原因留着：任务可能还开着，角色仍然需要它
        status["state"], status["blocked_reason"] = "in_progress", None
    note = _deploy_after_pause(change, status) if status["stage"] == "deploy" else ""
    agents.forget(change.project, change.id)  # agent 无进展的计数清零，调度器会重新尝试
    review.reset_rounds(change)  # 审查谈不拢交给人之后，轮数从头计
    state = change.status["state"]
    emit(args, {"change_id": change.id, "state": state},
         f"{change.id}：{by} 解除了暂停（原因：{reason}）。理由：{args.reason}" + (f"。{note}" if note else ""))
    return 0


def _resume_suspended(args) -> int:
    """从人主动暂缓恢复：回到暂缓之前的状态，和没停过一样接着算。

    - 什么计数都不清：测试的修复次数、返工次数、无进展次数、累计费用、审查轮数、熔断计数都留着。暂缓的原因在需求之外，
      停之前遇到的问题没有人处理过；清零的话，暂缓再恢复就成了绕过这些上限的办法。
    - 原来等发布的：和上报的问题回答完之后一样核对发布确认（_deploy_after_pause），核对得过回到等待发布，否则作废、回到进行中。
      原来等审批的回到等审批，批准时照常在当时的内容上重新运行闸门。原来暂停着的：原来的暂停记录放回去，照旧等人处理。
    - 各角色新开会话：只去掉记下的会话编号（agents.forget_sessions），不动无进展次数和费用。"""
    project = Project(find_project_root())
    change = project.resolve_change(args.change)
    by = signing.human(project, args, "resume", {"change": change.id, "reason": args.reason, "op": "unsuspend"})[0]
    with change.locked_status() as status:
        record = handoff.suspended(status)
        if record is None:
            raise AipmError(f"{change.id} 在签名期间变了，已经不是暂缓着的。用 aipm status --change {change.id} 看现在的状态")
        before = handoff.unsuspend(project, status, f"{by} 恢复暂缓的变更：{args.reason}")
    note = _deploy_after_pause(change, change.status) if before == "awaiting_release" else ""
    agents.forget_sessions(project, change.id, "suspended")
    state = change.status["state"]
    tail = {"blocked": f"原来的暂停原因照旧，等人处理：{change.status.get('blocked_reason')}",
            "awaiting_approval": "回到等审批，批准时在现在的内容上重新运行闸门"}.get(before, "")
    running = agents.running_sessions(project, change.id)
    emit(args, {"change_id": change.id, "state": state, "suspended": False, "from": before, "running_sessions": running},
         f"{change.id}：{by} 恢复了暂缓的变更，回到 {state}（暂缓之前是 {before}）。理由：{args.reason}。计数都没有清，各角色新开会话"
         + (f"。{note}" if note else "") + (f"。{tail}" if tail else "")
         + (f"。注意：暂缓时还在运行的会话还没结束（{'、'.join(r['role'] or r['key'] for r in running)}），它的会话不会被接续" if running else ""))
    return 0


def _deploy_after_pause(change: Change, status: dict) -> str:
    """deploy 阶段的变更解除暂停之后（人 resume，或上报的问题回答完了）：发布确认仍然有效（同一个提交、签名和条件都核对得过），
    回到等待发布；否则作废确认，回到 deploy 的进行中重新准备、重新确认。返回给人看的说明。"""
    if not change.project.uses_git:
        return ""
    latest = release.confirmation(status)
    target = release.target(change)
    with history.gate_purpose("release_recheck"):
        ok, why, _ = release.ready(change, target) if latest and target else (False, "", None)
    if ok:
        with history.because("发布确认仍然有效，回到等待发布"), change.locked_status() as locked:
            locked["state"] = "awaiting_release"
    elif why:
        with history.engine(f"恢复时发布确认核对不过，作废：{why}"):
            release.void(change, f"恢复时核对不过：{why}")
        agents.log_event(change.project, "release_voided", change=change.id, why=why[:300],
                         incident=(status.get("incident") or {}).get("signal"))
    if ok and latest.get("via") == "policy":
        return "按策略的发布确认仍然有效，回到等待发布：调度器下一轮执行发布"
    if ok:
        return "发布确认仍然有效，回到等待发布：可以再次 aipm deploy run"
    return "回到 deploy 阶段的进行中：重新准备发布方案并提交，再确认发布" + (f"。之前的发布确认已经作废：{why}" if why else "")


# ---------- 上报：角色把需要人决定的事交给人（审查报告 C5） ----------

ESCALATE_STATES = ("in_progress", "awaiting_approval", "awaiting_release", "blocked")


def cmd_escalate(args) -> int:
    """角色把一件需要人决定的事交给人：记下问题，变更立即暂停，调度器不再为它启动任何角色，人回答之后回到上报时的状态继续。

    这是提问，不是批准：不让任何闸门通过、不记任何审批、不让变更前进。各阶段、各角色通用，只能对自己的变更用；人不用它。"""
    role = os.environ.get("AIPM_ROLE")
    if not role:
        raise AipmError("aipm escalate 是角色把需要人决定的事交给人用的。人直接处理：aipm resume、regress、cancel，或回答角色的问题（aipm answer）。")
    project = Project(find_project_root())
    question = " ".join(args.question.split())
    if not question:
        raise AipmError("问题不能是空的：写清楚要人决定什么、有哪些选项、你倾向哪个、为什么自己定不了。")
    if not os.environ.get("AIPM_CHANGE") and not args.change:
        return _escalate_project(args, project, role, question)
    change = project.resolve_change(args.change)
    with change.locked_status() as status:
        state, stage = status["state"], status["stage"]
        if handoff.suspended(status):  # 人主动暂缓了：恢复之后各角色新开会话，到时还需要人决定再上报
            raise AipmError(f"{change.id} 已被人暂缓，不接受上报。现在结束这次会话；恢复之后引擎会新开会话，到时还需要人决定再上报。")
        if state not in ESCALATE_STATES:
            raise AipmError(f"{change.id} 当前是 {stage} / {state}，没有角色在做它，不能上报。"
                            + ("线上观察中的问题用信号反馈（aipm signal）。" if state == "awaiting_evaluation" else ""))
        if stage == "maintain":
            raise AipmError(f"{change.id} 在线上观察中（maintain），没有角色在做它，不能上报。")
        number = 1 + max((int(q["id"].split("-")[1]) for q in status.get("questions") or []), default=0)
        qid = f"Q-{number}"
        status.setdefault("questions", []).append({"id": qid, "stage": stage, "role": role, "at": now(), "text": question[:4000],
                                                   "answer": None})
    history.record(project, "question", change=change.id, question=qid, stage=stage, text=question,
                   why=f"{role} 上报：{question}")
    found = status.get("incident")
    if found:  # 事故的修复：上报算交给过人。结局记为交给人、运行 on_urgent；之后这个修复的发布只能由人确认（policy 的 first_attempt）
        incident.hand_over(project, found["signal"], "escalated", f"修复变更 {change.id} 的 {role} 上报了要人决定的问题：{question[:600]}", change.id)
    answer = f"aipm answer {qid} --change {change.id} --text \"<回答>\""
    why = f"{role} 在 {stage} 阶段上报了要人决定的问题 {qid}：{question[:600]}"
    signal = handoff.pause(project, change.id, why, gate=handoff.ESCALATION, quote=question, key=qid,
                           commands=[f"{answer}（要签名；回答之后回到上报时的状态继续，回答带给接着干活的角色）",
                                     f"aipm regress --change {change.id} --to <plan|design|architect> --reason \"<理由>\"",
                                     f"aipm cancel --change {change.id} --reason \"<理由>\""])
    paused = change.status["state"] == "blocked"
    text = (f"已上报 {qid}，变更已暂停，交给人（提醒 {signal}）。人回答之后引擎会带着回答重新启动接着干活的角色。"
            "现在结束这次会话，不要继续做依赖这个决定的事，也不要重复上报。")
    if state == "blocked":
        text = f"已上报 {qid}（变更本来就暂停着，提醒 {signal}）。现在结束这次会话。"
    emit(args, {"change_id": change.id, "question": qid, "signal": signal, "paused": paused}, text)
    return 0


def _escalate_project(args, project: Project, role: str, question: str) -> int:
    """项目级的角色（triager）上报：没有变更可以暂停，问题记成一条提醒信号；回答之前不再启动这个角色。"""
    sig = maintain.ingest(project, type="reminder", source=role, severity="high",
                          summary=f"{role} 上报了要人决定的问题：{question[:600]}。回答：aipm answer <这条信号> --text \"<回答>\"（要签名）")
    with maintain.project_lock(project):
        s = maintain.signal(project, sig["id"])
        s["question"] = {"role": role, "text": question[:4000], "at": now(), "answer": None}
        maintain._save(project, "signal", s)
    history.record(project, "question", subject=sig["id"], question=sig["id"], text=question, why=f"{role} 上报：{question}",
                   refs=history._refs(signals=sig["id"]))
    emit(args, {"change_id": None, "question": sig["id"], "signal": sig["id"], "paused": False},
         f"已上报 {sig['id']}，交给人。人回答之前不会再启动 {role}。现在结束这次会话。")
    return 0


def cmd_answer(args) -> int:
    """人回答角色上报的问题（要签名）。回答是信息，不是批准：不记审批、不让闸门通过、不让变更前进。
    因为上报而暂停的变更，问题都回答了就回到上报时的状态继续（不是退回、不是前进）；回答带进接着干活的角色的任务说明。"""
    _refuse_agents()
    project = Project(find_project_root())
    text = args.text.strip()
    if not text:
        raise AipmError("回答不能是空的。")
    if args.question.startswith("SIG-"):
        if args.allow_write:
            raise AipmError("--allow-write 只用在变更里的问题（Q-n）上：放开的是这个变更的方案分给角色的文件。")
        return _answer_project(args, project, text)
    change = project.resolve_change(args.change)
    discuss.refuse_if_open(project, change.id, "回答上报的问题")  # 回答会让变更离开暂停（第 30 节）
    if handoff.suspended(change.status):  # 暂缓期间这个事项不等人处理；恢复后问题照旧等人回答
        raise AipmError(handoff.suspended_hint(change.id, change.status) + "。上报的问题在恢复之后回答")
    q = next((q for q in change.status.get("questions") or [] if q["id"] == args.question), None)
    if q is None:
        raise AipmError(f"{change.id} 没有上报的问题 {args.question}。用 aipm status --change {change.id} 查看。")
    if q.get("answer"):
        raise AipmError(f"{args.question} 已经由 {q['answer']['by']} 在 {q['answer']['at']} 回答过了。")
    grants = _write_grants(change, args.allow_write or [])
    if grants:  # 写进回答里：接着干活的角色看得到现在能写了
        text += "（已在 aipm.yaml 里允许：" + "；".join(f"{r} 写 {'、'.join(ps)}" for r, ps in grants.items()) + "）"
    by, signed = signing.human(project, args, "answer", {"change": change.id, "question": args.question, "reason": text,
                                                         **({"allow_write": grants} if grants else {})})
    for role, files in grants.items():  # 先改配置：改不了就什么都没有回答，变更还停着
        configedit.allow_write(project, role, files)
    with change.locked_status() as status:
        q = next(x for x in status["questions"] if x["id"] == args.question)
        q["answer"] = {"by": by, "at": now(), "text": text[:4000], **({"signed": signed} if signed else {})}
        left = agents.open_questions(status)
        paused = handoff.paused_by(status, handoff.ESCALATION)
        resumed = None
        if paused and not left:  # 因为上报而暂停、问题都回答了：回到上报时的状态
            resumed = paused.get("from") or "in_progress"
            status["state"], status["blocked_reason"] = ("in_progress" if resumed == "awaiting_release" else resumed), None
            # 角色是来问问题，不是没做好：带着回答重新开始这一步，返工次数从头算（plan、design、architect、deploy 的下一次启动算起草）
            rework = status.get("rework") or {}
            for role in list(rework):
                if rework[role]["kind"] == "gates":
                    del rework[role]
                else:
                    rework[role].update(attempts=0, reset_used=False)
            if "rework" in status and not rework:
                del status["rework"]
        elif paused:
            status["blocked_reason"] = f"等人回答上报的问题：{'；'.join(x['id'] + ' ' + x['text'][:200] for x in left)}"
    history.record(project, "answer", change=change.id, question=args.question, text=text, why=f"{by} 回答 {args.question}：{text}")
    note = ""
    if resumed:
        agents.forget(project, change.id)  # 无进展的计数从头算：角色带着回答重新开始
        if resumed == "awaiting_release":
            note = _deploy_after_pause(change, change.status)
    state = change.status["state"]
    if resumed:
        msg = f"{change.id}：{by} 回答了 {args.question}，回到 {state}" + (f"。{note}" if note else "") + "。回答会带给接着干活的角色"
    elif left:
        msg = f"{change.id}：{by} 回答了 {args.question}。还有没回答的问题：{'、'.join(x['id'] for x in left)}，回答完才继续"
    else:
        msg = (f"{change.id}：{by} 回答了 {args.question}。变更现在是 {state}"
               + ("（因为别的原因暂停着，处理之后用 aipm resume 继续）" if state == "blocked" else ""))
    emit(args, {"change_id": change.id, "question": args.question, "state": state, "allowed": grants},
         msg + ("。aipm.yaml 改了，还没有提交" if grants else ""))
    return 0


def _write_grants(change: Change, files: list[str]) -> dict[str, list[str]]:
    """人要放开的文件，按角色分好。只能放开方案已经分给某个角色、它现在写不进去的具体文件；测试、契约、配置、CI 不行。"""
    gaps = permissions.scope_gaps(change.project.config, change.trace) if files else []
    out: dict[str, list[str]] = {}
    for f in dict.fromkeys(files):
        mine = [g for g in gaps if g["path"] == f]
        if not mine:
            raise AipmError(f"{f} 不能放开：{change.id} 的方案没有把它分给哪个角色，或者那个角色已经能写了。没有回答，什么都没有改。")
        for g in mine:
            if g["why_not"]:
                raise AipmError(f"{f} 不能放开给 {g['role']}：它{g['why_not']}。没有回答，什么都没有改。")
            out.setdefault(g["role"], []).append(f)
    return out


def _answer_project(args, project: Project, text: str) -> int:
    s = maintain.signal(project, args.question)
    question = s.get("question")
    if not question:
        raise AipmError(f"{args.question} 不是角色上报的问题。")
    if question.get("answer"):
        raise AipmError(f"{args.question} 已经由 {question['answer']['by']} 回答过了。")
    by, signed = signing.human(project, args, "answer", {"signal": args.question, "question": args.question, "reason": text})
    with maintain.project_lock(project):
        s = maintain.signal(project, args.question)
        s["question"]["answer"] = {"by": by, "at": now(), "text": text[:4000], **({"signed": signed} if signed else {})}
        if s["status"] == "new":
            s.update(status="dismissed", dismissed={"by": by, "at": now(), "reason": f"已回答：{text[:500]}"})
        maintain._save(project, "signal", s)
    history.record(project, "answer", subject=args.question, question=args.question, text=text, why=f"{by} 回答 {args.question}：{text}",
                   refs=history._refs(signals=args.question))
    emit(args, {"signal": args.question, "answered": True},
         f"{by} 回答了 {args.question}。{question['role']} 下一次启动时会带着这个回答")
    return 0


def _question_lines(items: list[dict]) -> list[str]:
    lines = []
    for q in items:
        mark = "已回答" if q["answered"] else "没回答"
        lines.append(f"  [{mark}] {q['id']}  {q['text']}")
        for n, o in enumerate(q["options"], 1):
            lines.append(f"      {n}. {o['text']}" + ("（AI 的建议）" if o["suggested"] else ""))
        if q["suggestion"] and not q["options"]:
            lines.append(f"      AI 的建议：{q['suggestion']}")
        if q["answered"] and q["answer"]:
            lines.append(f"      答案：{q['answer']}")
        if not q["answered"] and not q["resolvable"]:
            lines.append(f"      不能用命令回答：{q['why_not']}")
    return lines


def _candidate_questions(project: Project, cid: str) -> tuple[dict, "reqdoc.DocSet | None", str | None]:
    """需求候选的需求文档里的待定问题：（候选，文档，不能回答的原因）。"""
    c = maintain.candidate(project, cid)
    meta = reqdoc.doc_meta(c)
    d = reqdoc.candidate_docset(project, c)
    why = (f"{cid} 的状态是 {c['status']}，不能再回答" if c["status"] != "pending" else
           reqdoc.not_drafted_text(cid, meta) if meta["state"] != "drafted" else reqdoc.stored_problem(project, c))
    return c, d, why


def _draft_questions(project: Project, did: str) -> tuple["reqdoc.DocSet", str | None]:
    """草稿里的待定问题：（文档，不能回答的原因）。"""
    loaded = reqdoc.load_draft(project, did)
    handed = loaded["meta"].get("handed_in")
    why = (f"草稿 {did} 已经交给引擎，成了 {handed.get('change_id')}，不能再回答" if handed else
           f"草稿 {did} 的 intent.md 不存在" if loaded["intent"] is None else None)
    return reqdoc.draft_docset(project, loaded), why


def _one_question_target(args) -> None:
    if sum(1 for v in (args.change, args.candidate, args.draft) if v) > 1:
        raise AipmError("--change、--candidate、--draft 只能给一个。")


def cmd_open_question_list(args) -> int:
    """只读：一个变更现在的需求文档（intent.md、spec.md）里的待定问题（02-engine.md 24.2.1）；
    --candidate：需求候选的需求文档里的；--draft：本机草稿里的（第 28 节）。"""
    _one_question_target(args)
    if args.draft:
        d, why = _draft_questions(Project(find_project_root()), args.draft)
        items = questions.listing(d)
        left = [q for q in items if not q["answered"]]
        head = (f"草稿 {args.draft}：待定问题 {len(items)} 个，没回答的 {len(left)} 个"
                + ("" if not left else f"。用 aipm open-question resolve <编号> --draft {args.draft} --text <答案>（或 --option <第几个候选>）回答"
                   if why is None else f"。{why}"))
        emit(args, {"draft": args.draft, "can_resolve": why is None, "why_not": why, "questions": items},
             "\n".join([head, *_question_lines(items)]))
        return 0
    if args.candidate:
        project = Project(find_project_root())
        c, d, why = _candidate_questions(project, args.candidate)
        items = questions.listing(d) if d is not None else []
        left = [q for q in items if not q["answered"]]
        head = (f"{c['id']}（候选，需求文档 {DOC_STATE_TEXT.get(reqdoc.doc_meta(c)['state'])}）：待定问题 {len(items)} 个，没回答的 {len(left)} 个"
                + ("" if not left else f"。用 aipm open-question resolve <编号> --candidate {c['id']} --text <答案>（或 --option <第几个候选>）回答"
                   if why is None else f"。{why}"))
        emit(args, {"candidate": c["id"], "doc_state": reqdoc.doc_meta(c)["state"], "can_resolve": why is None, "why_not": why,
                    "questions": items}, "\n".join([head, *_question_lines(items)]))
        return 0
    change = Project(find_project_root()).resolve_change(args.change)
    items = questions.listing(change)
    status = change.status
    blocked = questions.state_problem(status)
    left = [q for q in items if not q["answered"]]
    head = (f"{change.id}（{status['stage']} / {status['state']}）：待定问题 {len(items)} 个，没回答的 {len(left)} 个"
            + ("" if not left else "。用 aipm open-question resolve <编号> --text <答案>（或 --option <第几个候选>）回答"
               if blocked is None else f"。{blocked}"))
    emit(args, {"change_id": change.id, "stage": status["stage"], "state": status["state"], "can_resolve": blocked is None,
                "why_not": blocked, "questions": items}, "\n".join([head, *_question_lines(items)]))
    return 0


def cmd_open_question_resolve(args) -> int:
    """人回答需求文档里的一个待定问题（要签名）：引擎把那一项勾上、在下面写上答案，在变更的工作区里单独提交。
    只动待定问题那一节，所以独立审查不作废（review.stale）；回答不是批准，批准仍要 aipm approve。"""
    _refuse_agents()
    project = Project(find_project_root())
    _one_question_target(args)
    if args.draft:
        return _resolve_draft_question(args, project)
    if args.candidate:
        return _resolve_candidate_question(args, project)
    change = project.resolve_change(args.change)
    discuss.refuse_if_open(project, change.id, "回答待定问题")
    status = change.status
    problem = questions.state_problem(status)
    if problem:
        raise AipmError(f"{change.id} {problem}。")
    plan = questions.prepare(change, args.question, args.text, args.option)
    stage = status["stage"]
    by, signed = signing.human(project, args, "open-question", {
        "change": change.id, "stage": stage, "question": args.question, "artifact": plan.doc,
        "before": hashlib.sha256(plan.before.encode("utf-8")).hexdigest(), "after": hashlib.sha256(plan.after.encode("utf-8")).hexdigest(),
        "reason": plan.answer}, stage)
    commit = None
    with change._lock():  # 签名之后再核对一次：这期间文档、状态都没有变
        now_status = change.status
        if (now_status["stage"], now_status["state"]) != (stage, status["state"]) or change.read(plan.doc) != plan.before:
            raise AipmError(f"{change.id} 在签名期间变了（状态或 {plan.doc} 的内容），没有回答。重新运行 aipm open-question list 看看")
        path = change.path(plan.doc)
        path.write_text(plan.after, encoding="utf-8")
        if project.uses_git:
            rel = f"changes/{change.id}/{plan.doc}"
            r = git_run(change.workspace, *ENGINE_COMMIT, "commit", "-q", "--no-verify", "-m",
                        f"aipm: {by} 回答 {change.id} 的待定问题（{plan.doc} {args.question}）", "--", rel)
            if r.returncode != 0:
                path.write_text(plan.before, encoding="utf-8")
                raise AipmError(f"回答写进了 {plan.doc}，但提交失败，已经改回去：{(r.stderr or r.stdout).strip()[:300]}")
            commit = git(change.workspace, "rev-parse", "HEAD")
    history.record(project, "open_question", change=change.id, question=args.question, doc=plan.doc, stage=stage,
                   text=plan.question["text"], answer=plan.answer, chose=plan.chose, refs=history._refs(commits=commit),
                   why=f"{by} 回答 {plan.doc} 的待定问题：{plan.question['text']} → {plan.answer}")
    left = questions.unanswered(change)
    tail = (f"还有 {len(left)} 个没回答：{'、'.join(q['id'] for q in left)}" if left else
            f"待定问题都答完了，可以 aipm approve --change {change.id}")
    emit(args, {"change_id": change.id, "question": args.question, "doc": plan.doc, "answer": plan.answer, "chose": plan.chose,
                "commit": commit, "left": [q["id"] for q in left]},
         f"{change.id}：{by} 回答了 {plan.doc} 的待定问题“{plan.question['text']}”：{plan.answer}"
         + (f"（已提交 {commit[:10]}）" if commit else "") + f"。{tail}")
    return 0


def _resolve_draft_question(args, project: Project) -> int:
    """人回答本机草稿里的一个待定问题。不签名、不写流转记录（草稿都这样）：交给引擎时那一次签名绑定整份文档，答案在里面。"""
    did = args.draft
    discuss.refuse_if_in_turn(project, did, "回答待定问题")
    d, why = _draft_questions(project, did)
    if why:
        raise AipmError(f"{why}。")
    plan = questions.prepare(d, args.question, args.text, args.option)
    reqdoc.replace_draft_intent(project, did, plan.before, plan.after)
    left = questions.unanswered(_draft_questions(project, did)[0])
    tail = (f"还有 {len(left)} 个没回答：{'、'.join(q['id'] for q in left)}" if left else
            f"待定问题都答完了，用 aipm draft check {did} 核对，再 aipm new --draft {did}")
    emit(args, {"draft": did, "question": args.question, "doc": plan.doc, "answer": plan.answer, "chose": plan.chose,
                "left": [q["id"] for q in left]},
         f"草稿 {did}：回答了待定问题“{plan.question['text']}”：{plan.answer}。{tail}")
    return 0


def _resolve_candidate_question(args, project: Project) -> int:
    """人回答需求候选的需求文档里的一个待定问题（要签名，和变更里的一样只动待定问题那一节）：引擎改状态分支上存下的 intent.md，
    候选的 doc 记新的哈希。批准候选之前要答完（第 28 节）。"""
    cid = args.candidate
    discuss.refuse_if_open(project, cid, "回答待定问题")
    c, d, why = _candidate_questions(project, cid)
    if why:
        raise AipmError(f"{why}。")
    plan = questions.prepare(d, args.question, args.text, args.option)
    by, signed = signing.human(project, args, "open-question", {
        "candidate": cid, "stage": "plan", "question": args.question, "artifact": plan.doc,
        "before": hashlib.sha256(plan.before.encode("utf-8")).hexdigest(), "after": hashlib.sha256(plan.after.encode("utf-8")).hexdigest(),
        "reason": plan.answer}, "plan")
    reqdoc.replace_intent(project, cid, plan.before, plan.after)  # 拿着锁再核对一次：签名期间状态和内容都没有变
    history.record(project, "open_question", subject=cid, question=args.question, doc=plan.doc, stage="plan",
                   text=plan.question["text"], answer=plan.answer, chose=plan.chose, refs=history._refs(candidates=cid),
                   why=f"{by} 回答候选 {cid} 的需求文档的待定问题：{plan.question['text']} → {plan.answer}")
    left = questions.unanswered(reqdoc.candidate_docset(project, maintain.candidate(project, cid)))
    tail = (f"还有 {len(left)} 个没回答：{'、'.join(q['id'] for q in left)}" if left else
            f"待定问题都答完了，可以 aipm candidate approve {cid}")
    emit(args, {"candidate": cid, "question": args.question, "doc": plan.doc, "answer": plan.answer, "chose": plan.chose,
                "left": [q["id"] for q in left]},
         f"{cid}：{by} 回答了需求文档的待定问题“{plan.question['text']}”：{plan.answer}。{tail}")
    return 0


def cmd_cancel(args) -> int:
    change, by = _human_change(args, "cancel", reason=args.reason)
    with change.locked_status() as status:
        if status["state"] in ("done", "cancelled"):
            raise AipmError(f"{change.id} 已经是 {status['state']}。")
        status["state"], status["blocked_reason"] = "cancelled", f"{by} 取消：{args.reason}"
    notes = workspace.close(change)
    emit(args, {"change_id": change.id, "state": "cancelled", "notes": notes},
         "\n".join([f"{change.id}：已取消。理由：{args.reason}", *notes]))
    return 0


# ---------- 参数 ----------

class _Parser(argparse.ArgumentParser):
    """不接受参数缩写：argparse 默认把 --chang 当成 --change，守卫按写全的名字核对的规则就被绕过了。子命令的解析器沿用这个类。"""

    def __init__(self, *args, **kwargs):
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    common = _Parser(add_help=False)
    common.add_argument("--json", action="store_true", help="以 JSON 输出")
    target = _Parser(add_help=False)
    target.add_argument("--change", metavar="CHG", help="变更 ID；默认从环境变量、分支或唯一进行中的变更推断")
    signer = _Parser(add_help=False)
    signer.add_argument("--key", metavar="密钥文件", help="人的操作用来签名的 SSH 密钥（私钥，或 ssh-agent 里的密钥对应的公钥）；默认取环境变量 AIPM_SIGNING_KEY")

    p = _Parser(prog="aipm", description="AI 场景下自主迭代的项目开发管理引擎")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", parents=[common], help="在当前目录初始化项目")
    s.add_argument("--check", action="store_true", help="只看不改：这个目录能不能接入（Git 仓库、有提交、是仓库的根目录）、接入时会怎样")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("new", parents=[common, signer], help="创建一个变更；--draft：把写好的草稿交给引擎，一次签名建变更并批准需求（仅限人）")
    s.add_argument("--title", help="标题（不用 --draft 时必须给）")
    s.add_argument("--draft", metavar="D-NNNN", help="交给引擎的草稿（aipm draft list）：建变更、放进需求文档、提交、批准需求一次做完，要签名")
    s.add_argument("--comment", help="--draft：批准需求时的意见")
    s.add_argument("--origin", choices=["human", "metrics", "feedback", "ticket", "incident", "postmortem"], help="来源；默认 human")
    s.add_argument("--ref", action="append", help="来源信号或候选的 ID，可重复")
    s.add_argument("--lane", choices=["hotfix", "minor", "feature", "critical"], help="通道；默认 feature，--draft 时默认取草稿里建议的")
    s.add_argument("--reason", help="选择该通道的理由")
    s.add_argument("--by", help="创建人；默认取 git 用户名。--draft 时是审批人，由签名的密钥确定")
    s.add_argument("--rollback", choices=["attempted", "inapplicable"], help="hotfix：回滚已尝试无效，或不适用")
    s.add_argument("--scope", action="append", metavar="GLOB", help="hotfix：允许修改的实现文件，可重复")
    s.add_argument("--test-path", metavar="PATH", help="hotfix：回归测试文件的路径")
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("status", parents=[common, target], help="查看变更状态")
    s.add_argument("--all", action="store_true", help="列出全部变更")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("check", parents=[common, target], help="运行机器闸门")
    s.add_argument("--stage", choices=STAGES, help="默认为当前阶段")
    s.set_defaults(func=cmd_check)

    sub.add_parser("submit", parents=[common, target], help="闸门通过后请求出阶段").set_defaults(func=cmd_submit)

    s = sub.add_parser("approve", parents=[common, target, signer], help="批准当前阶段（仅限人）")
    s.add_argument("--by", help="审批人；默认取 git 用户名")
    s.add_argument("--comment")
    s.add_argument("--withdraw", action="store_true",
                   help="撤回已签名、在等重新审查的批准，回到等审批（要签名，要 --reason）")
    s.add_argument("--reason", help="和 --withdraw 一起用：撤回的理由")
    s.set_defaults(func=cmd_approve)

    s = sub.add_parser("reject", parents=[common, target, signer], help="驳回当前阶段（仅限人）")
    s.add_argument("--reason", required=True)
    s.add_argument("--by", help="审批人；默认取 git 用户名")
    s.set_defaults(func=cmd_reject)

    g = sub.add_parser("guard", help="权限拦截（供 hook 调用）").add_subparsers(dest="guard_command", required=True)
    s = g.add_parser("write", help="判断当前角色能否写某个文件；从标准输入读 hook 的 JSON")
    s.add_argument("--path", help="直接指定路径，用于手动排查")
    s.set_defaults(func=cmd_guard_write)
    s = g.add_parser("bash", help="判断当前角色能否运行一条 Bash 命令；从标准输入读 hook 的 JSON")
    s.add_argument("--command", help="直接指定命令，用于手动排查")
    s.set_defaults(func=cmd_guard_bash)
    s = g.add_parser("read", help="判断当前角色能否读某个路径（Read、Glob、Grep）；从标准输入读 hook 的 JSON")
    s.add_argument("--path", help="直接指定路径，用于手动排查")
    s.set_defaults(func=cmd_guard_read)

    rv = sub.add_parser("review", help="独立审查（spec、技术方案、代码）：结论和意见由引擎记录").add_subparsers(dest="review_command", required=True)
    kinds = argparse.ArgumentParser(add_help=False)
    kinds.add_argument("--kind", choices=list(review.KINDS), default=None,
                       help="哪一种审查：spec（design 出口）、plan（architect 出口，默认）、code（develop 出口）。不写时按变更所在的阶段")
    rv.add_parser("show", parents=[common, target, kinds], help="查看审查状态、逐条的结论、意见和回应").set_defaults(func=cmd_review)
    for name, text in (("request", "请求审查（技术方案由 architect；spec 和代码由引擎自己请求）"), ("done", "结束这一轮审查（reviewer）")):
        s = rv.add_parser(name, parents=[common, target, signer, kinds], help=text)
        s.add_argument("--by", help="人操作时：审批人的名字")
        s.set_defaults(func=cmd_review)
    s = rv.add_parser("verdict", parents=[common, target, signer, kinds], help="对一条条目给出结论：pass（满足）或 fail（不满足），带依据（reviewer）")
    s.add_argument("id", metavar="条目")
    s.add_argument("verdict", choices=list(review.VERDICTS))
    s.add_argument("--evidence", required=True, help="依据：文件和位置（src/x.py:12）、测试编号（TS-01）或条目编号")
    s.add_argument("--note", default="", help="说明：不满足时写清楚哪里不满足（交给作者）")
    s.add_argument("--owner", help="不满足时交给谁改（代码审查：dev 或 test；默认是被审内容的作者）")
    s.add_argument("--by")
    s.set_defaults(func=cmd_review)
    s = rv.add_parser("comment", parents=[common, target, signer, kinds], help="提一条审查意见（reviewer，或 architect 登记自己解决不了的问题）")
    s.add_argument("--level", required=True, choices=list(review.LEVELS))
    s.add_argument("--to", help="交给谁（代码审查：dev 或 test；默认是被审内容的作者）")
    s.add_argument("text")
    s.add_argument("--by")
    s.set_defaults(func=cmd_review)
    s = rv.add_parser("respond", parents=[common, target, signer, kinds], help="回应一条意见：怎么改的，或为什么不改（被审内容的作者）")
    s.add_argument("id", metavar="R-N")
    s.add_argument("text")
    s.add_argument("--by")
    s.set_defaults(func=cmd_review)
    for name, text in (("resolve", "确认一条意见已解决（reviewer 或人）"), ("reopen", "确认一条意见没有解决（reviewer 或人）")):
        s = rv.add_parser(name, parents=[common, target, signer, kinds], help=text)
        s.add_argument("id", metavar="R-N")
        s.add_argument("--reason", required=True)
        s.add_argument("--by")
        s.set_defaults(func=cmd_review)

    sub.add_parser("verify", parents=[common], help="重新核对全部审批和人的动作的签名").set_defaults(func=cmd_verify)

    d = sub.add_parser("develop", help="develop 阶段的编排").add_subparsers(dest="develop_command", required=True)
    d.add_parser("start", parents=[common, target], help="为各角色创建互相隔离的工作区").set_defaults(func=cmd_develop_start)
    d.add_parser("merge", parents=[common, target], help="核对并合并各角色的产出").set_defaults(func=cmd_develop_merge)
    d.add_parser("sync", parents=[common, target], help="把上游改动同步进各角色的工作区").set_defaults(func=cmd_develop_sync)

    c = sub.add_parser("cr", help="变更请求").add_subparsers(dest="cr_command", required=True)
    s = c.add_parser("new", parents=[common, target], help="提出变更请求")
    s.add_argument("--target", required=True, choices=list(crs.TARGET_LEVEL), help="要改哪一层")
    s.add_argument("--task", action="append", metavar="T-NN", help="被阻塞的任务，可重复")
    s.add_argument("--test", metavar="TS-NN", help="target 为 test 时：被争议的测试")
    s.add_argument("--touches", action="append", metavar="PATH", help="需要修改的文件，可重复；引擎据此核定级别")
    s.add_argument("--claim", required=True, help="上游哪里有问题")
    s.add_argument("--evidence", action="append", metavar="出处::原文", help="引用的条款，可重复")
    s.add_argument("--proposed", required=True, help="建议怎么改")
    s.add_argument("--compatible", action="store_true", help="契约改动向后兼容（只新增可选项）；落实时引擎会核对")
    s.set_defaults(func=cmd_cr_new)
    s = c.add_parser("list", parents=[common, target], help="列出变更请求")
    s.add_argument("--all", action="store_true", help="包含已关闭的")
    s.set_defaults(func=cmd_cr_list)
    for name, fn, text in (("show", cmd_cr_show, "查看一个变更请求"), ("brief", cmd_cr_brief, "准备仲裁材料"),
                           ("apply", cmd_cr_apply, "确认上游修改已完成，解除阻塞")):
        s = c.add_parser(name, parents=[common, target] + ([signer] if name == "apply" else []), help=text)
        s.add_argument("cr", metavar="CR-NNN")
        if name == "apply":
            s.add_argument("--by", help="操作人；默认取 git 用户名")
        s.set_defaults(func=fn)
    s = c.add_parser("arbitrate", parents=[common, target, signer], help="对测试争议给出结论（arbiter 或人）")
    s.add_argument("cr", metavar="CR-NNN")
    s.add_argument("--verdict", required=True, choices=list(crs.VERDICTS))
    s.add_argument("--cite", action="append", help="引用的条款，可重复")
    s.add_argument("--reasoning", required=True)
    s.add_argument("--retarget", choices=["tech-plan", "contract", "spec"], help="结论为 spec_ambiguous 时：要改哪一层")
    s.add_argument("--by", help="操作人；默认取 git 用户名")
    s.set_defaults(func=cmd_cr_arbitrate)
    s = c.add_parser("resolve", parents=[common, target, signer], help="裁决 L1–L4 的变更请求（reviewer 或人）")
    s.add_argument("cr", metavar="CR-NNN")
    g2 = s.add_mutually_exclusive_group(required=True)
    g2.add_argument("--accept", dest="accept", action="store_true")
    g2.add_argument("--reject", dest="accept", action="store_false")
    s.add_argument("--reason", help="裁决的理由（必填，同意和不同意都要写）")
    s.add_argument("--redo-task", action="append", metavar="T-NN",
                   help="采纳后还需要重做的任务，可重复。L3、L4 不指定时由引擎按追溯链算；指定时不能少于修改请求明确涉及的")
    s.add_argument("--redo-test", action="append", metavar="TS-NN",
                   help="采纳后需要重写的测试，可重复。规则同 --redo-task")
    s.add_argument("--by", help="操作人；默认取 git 用户名")
    s.set_defaults(func=cmd_cr_resolve)

    s = sub.add_parser("test", help="测试结果").add_subparsers(dest="test_command", required=True).add_parser(
        "result", parents=[common, target], help="记录一次测试结果")
    s.add_argument("test", metavar="TS-NN")
    s.add_argument("result", choices=["pass", "fail"])
    s.set_defaults(func=cmd_test_result)

    dp = sub.add_parser("deploy", help="发布").add_subparsers(dest="deploy_command", required=True)
    s = dp.add_parser("ready", parents=[common, target], help="这个提交是否已被人确认发布（供 CI 的发布作业调用）")
    s.add_argument("--commit", help="默认为 HEAD")
    s.set_defaults(func=cmd_deploy_ready)
    s = dp.add_parser("show", parents=[common, target], help="发布审核单：要发布的提交、发布方案和回滚方案（只读）")
    s.set_defaults(func=cmd_deploy_show)
    s = dp.add_parser("run", parents=[common, target, signer], help="执行被确认的发布方案；失败时自动回滚（人或 CI）")
    s.add_argument("--by")
    s.set_defaults(func=cmd_deploy_run)

    s = sub.add_parser("rollback", help="回滚").add_subparsers(dest="rollback_command", required=True).add_parser(
        "run", parents=[common, target, signer], help="执行被确认的发布方案里的回滚命令（人或监控）")
    s.add_argument("--reason", required=True)
    s.add_argument("--by")
    s.set_defaults(func=cmd_rollback_run)

    s = sub.add_parser("hotfix", help="紧急修复").add_subparsers(dest="hotfix_command", required=True).add_parser(
        "scope", parents=[common, target, signer], help="给引擎自动发起的紧急 hotfix 划定范围（architect 或人）")
    s.add_argument("--scope", action="append", required=True, metavar="GLOB", help="允许修改的实现文件，可重复")
    s.add_argument("--test-path", required=True, metavar="PATH", help="回归测试文件的路径")
    s.set_defaults(func=cmd_hotfix_scope)

    oc = sub.add_parser("outcome", help="成功标准的结论").add_subparsers(dest="outcome_command", required=True)
    oc.add_parser("show", parents=[common, target], help="查看结论和等待人工评估的标准").set_defaults(func=cmd_outcome_show)
    s = oc.add_parser("set", parents=[common, target, signer], help="记录一条不可度量的成功标准是否达成（仅限人）")
    s.add_argument("criterion", metavar="SC-N")
    s.add_argument("verdict", choices=["met", "not_met"])
    s.add_argument("--note", required=True, help="依据，例如访谈了谁、结论是什么")
    s.add_argument("--by")
    s.set_defaults(func=cmd_outcome_set)

    s = sub.add_parser("contract", help="契约").add_subparsers(dest="contract_command", required=True).add_parser(
        "diff", parents=[common, target], help="契约的不兼容改动；加 --conformance 同时核对实现")
    s.add_argument("--base", help="对比的起点提交；默认为相对主干的分叉点")
    s.add_argument("--conformance", action="store_true", help="同时核对实现与契约是否一致")
    s.set_defaults(func=cmd_contract_diff)

    ev = sub.add_parser("eval", help="AI 配置回归").add_subparsers(dest="eval_command", required=True)
    s = ev.add_parser("run", parents=[common], help="运行回归任务")
    s.add_argument("--change", metavar="CHG", help="结果记在这个变更工作区里的那份 AI 配置名下（闸门 R3 核对的就是它）；默认是主检出里的")
    s.add_argument("--smoke", action="store_true", help="只运行 aipm.yaml 的 evals.smoke 里列出的任务")
    s.add_argument("--task", action="append", metavar="EVAL-NNNN", help="只运行指定任务，可重复")
    s.add_argument("--runs", type=int, help="每个任务运行几次；默认取配置")
    s.set_defaults(func=cmd_eval_run)
    s = ev.add_parser("status", parents=[common], help="当前配置是否已有达标的回归结果")
    s.add_argument("--change", metavar="CHG", help="看这个变更工作区里的那份 AI 配置；默认是主检出里的")
    s.set_defaults(func=cmd_eval_status)

    sg = sub.add_parser("signal", help="信号").add_subparsers(dest="signal_command", required=True)
    s = sg.add_parser("ingest", parents=[common], help="记录一条信号（用户反馈、工单等）")
    s.add_argument("--type", required=True, choices=list(maintain.SIGNAL_TYPES))
    s.add_argument("--summary", required=True)
    s.add_argument("--source", required=True, help="来源系统的名字")
    s.add_argument("--change", metavar="CHG", help="相关的变更")
    s.add_argument("--severity", default="medium", choices=["low", "medium", "high"])
    s.set_defaults(func=cmd_signal_ingest)
    s = sg.add_parser("list", parents=[common], help="列出未处理的信号")
    s.add_argument("--all", action="store_true")
    s.set_defaults(func=cmd_signal_list)
    s = sg.add_parser("report", parents=[common], help="查看一个变更的监控报告")
    s.add_argument("change_id", metavar="CHG")
    s.set_defaults(func=cmd_signal_report)
    s = sg.add_parser("dismiss", parents=[common, signer], help="忽略一条信号")
    s.add_argument("signal", metavar="SIG-NNNN")
    s.add_argument("--reason", required=True)
    s.add_argument("--by")
    s.set_defaults(func=cmd_signal_dismiss)

    dft = sub.add_parser("draft", help="本机的需求文档草稿（.aipm/drafts/，不是引擎状态）：新建、列出、查看、核对、丢弃").add_subparsers(
        dest="draft_command", required=True)
    s = dft.add_parser("new", parents=[common], help="新建一份草稿，放这个通道的模板（仅限人）")
    s.add_argument("--title", required=True)
    s.add_argument("--lane", default="feature", choices=["minor", "feature", "critical"], help="建议的通道；minor 用简版模板")
    s.add_argument("--reason", help="建议这个通道的理由")
    s.add_argument("--by", help="谁建的；默认取 git 用户名")
    s.set_defaults(func=cmd_draft_new)
    dft.add_parser("list", parents=[common], help="列出草稿（只读）").set_defaults(func=cmd_draft_list)
    for name, fn, text in (("show", cmd_draft_show, "查看一份草稿：内容、成功标准、元数据和核对结果（只读）"),
                           ("check", cmd_draft_check, "核对一份草稿能不能交给引擎：P1–P3、成功标准的结构、通道、待定问题（只读；不能交时退出码 1）"),
                           ("discard", cmd_draft_discard, "丢弃一份草稿（仅限人）")):
        s = dft.add_parser(name, parents=[common], help=text)
        s.add_argument("draft", metavar="D-NNNN")
        if name == "check":
            s.add_argument("--lane", choices=["minor", "feature", "critical"], help="按另一个通道核对（交给引擎时用 --lane 改通道）")
        s.set_defaults(func=fn)

    cd = sub.add_parser("candidate", help="intent 候选池").add_subparsers(dest="candidate_command", required=True)
    cd.add_parser("brief", parents=[common], help="给 triager 的整理材料").set_defaults(func=cmd_candidate_brief)
    s = cd.add_parser("new", parents=[common], help="由信号整理出一个候选（triager 或人）")
    s.add_argument("--title", required=True)
    s.add_argument("--signal", action="append", metavar="SIG-NNNN", help="来源信号，可重复")
    s.add_argument("--problem", required=True)
    s.add_argument("--proposal", required=True)
    s.add_argument("--lane", default="feature", choices=["minor", "feature", "critical"])
    s.add_argument("--users-affected", default="unknown", choices=list(maintain.USERS))
    s.add_argument("--severity", default="medium", choices=list(maintain.SEVERITY))
    s.add_argument("--confidence", default="medium", choices=list(maintain.CONFIDENCE))
    s.add_argument("--related-change", action="append", metavar="CHG")
    s.add_argument("--previously-rejected", action="append", metavar="CAND-NNNN", help="相似的、曾被否决的候选")
    s.add_argument("--by")
    s.set_defaults(func=cmd_candidate_new)
    s = cd.add_parser("list", parents=[common], help="按优先级列出待处理的候选")
    s.add_argument("--all", action="store_true")
    s.set_defaults(func=cmd_candidate_list)
    s = cd.add_parser("show", parents=[common], help="查看一个候选")
    s.add_argument("candidate", metavar="CAND-NNNN")
    s.set_defaults(func=cmd_candidate_show)
    s = cd.add_parser("merge", parents=[common], help="把第二个候选合并进第一个")
    s.add_argument("keep", metavar="CAND-保留")
    s.add_argument("absorb", metavar="CAND-并入")
    s.add_argument("--by")
    s.set_defaults(func=cmd_candidate_merge)
    s = cd.add_parser("draft", parents=[common], help="把起草好的候选需求文档交给引擎（只由为这个候选启动的 planner 运行）")
    s.add_argument("candidate", metavar="CAND-NNNN")
    s.add_argument("--lane", required=True, choices=["minor", "feature", "critical"], help="建议的通道：minor 用简版模板")
    s.add_argument("--reason", required=True, help="为什么是这个通道")
    s.set_defaults(func=cmd_candidate_draft)
    s = cd.add_parser("approve", parents=[common, signer], help="批准候选的需求文档：每个候选一次签名，建变更并批准需求（仅限人）")
    s.add_argument("candidate", metavar="CAND-NNNN", nargs="+", help="可以一次给几个，各自独立")
    s.add_argument("--lane", choices=["minor", "feature", "critical"], help="默认用需求文档建议的通道")
    s.add_argument("--reason", help="批准的理由（记在候选上）；改了通道时也是改的理由")
    s.add_argument("--comment", help="批准需求时的意见")
    s.add_argument("--by")
    s.set_defaults(func=cmd_candidate_approve)
    s = cd.add_parser("reject", parents=[common, signer], help="否决候选（仅限人）")
    s.add_argument("candidate", metavar="CAND-NNNN")
    s.add_argument("--reason", required=True)
    s.add_argument("--by")
    s.set_defaults(func=cmd_candidate_reject)

    hp = sub.add_parser("health", help="服务健康：探测、事故、可用率").add_subparsers(dest="health_command", required=True)
    s = hp.add_parser("check", parents=[common], help="探测一次服务是否可用；连续失败时判定事故并自动回滚（供定时任务每分钟调用）")
    s.add_argument("--at", metavar="时间", help="以这个时间为准（格式 2026-01-31T00:00:00Z），默认为现在")
    s.add_argument("--times", type=int, metavar="N", help="连续探测 N 次，每次间隔 --every 秒（没有定时任务时用）")
    s.add_argument("--every", type=float, default=60, metavar="秒", help="--times 的间隔，默认 60")
    s.set_defaults(func=cmd_health_check)
    s = hp.add_parser("report", parents=[common], help="可用率和每次事故的恢复用时")
    s.add_argument("--since", metavar="时间")
    s.add_argument("--until", metavar="时间")
    s.set_defaults(func=cmd_health_report)

    s = sub.add_parser("monitor", help="线上监控").add_subparsers(dest="monitor_command", required=True).add_parser(
        "run", parents=[common, target], help="按追溯链里的监控项取数并判定（供定时任务调用）")
    s.add_argument("--at", metavar="时间", help="以这个时间为准（格式 2026-01-31T00:00:00Z），默认为现在")
    s.set_defaults(func=cmd_monitor_run)

    s = sub.add_parser("dispatch", parents=[common, target], help="启动现在该工作的角色（供定时任务调用）")
    s.add_argument("--dry-run", action="store_true", help="只显示会启动谁，不启动")
    s.add_argument("--role", help="只处理这个角色的事")
    s.add_argument("--rounds", type=int, metavar="N", help="最多连续推进几轮；默认 1 轮")
    s.add_argument("--retry", metavar="KEY", help="清除一件事的无进展记录，让调度器重新尝试")
    s.add_argument("--no-release", action="store_true",
                   help="不执行按策略确认的发布（这里没有发布凭据时用，留给发布作业 aipm deploy run）")
    s.set_defaults(func=cmd_dispatch)

    fg = sub.add_parser("forge", help="代码托管平台：合并请求和平台上的批准回流（第 21 节）").add_subparsers(dest="forge_command", required=True)
    s = fg.add_parser("sync", parents=[common, target], help="为等人批准的变更开或更新请求，读评审，核对后用桥接密钥记下（人的机器或 CI 的专用作业）")
    s.set_defaults(func=cmd_forge_sync)

    s = sub.add_parser("stats", parents=[common, target], help="汇总 agent 会话的埋点：费用、额度、轮数、失败和暂停")
    s.set_defaults(func=cmd_stats)

    ob = sub.add_parser("onboard", help="项目初始化：AI 了解项目，引擎核对并补上测试指令（03-workbench.md 9.15）").add_subparsers(
        dest="onboard_command", required=True)
    s = ob.add_parser("start", parents=[common], help="记下要做，由调度器来做；已经在做或做完了时不变（仅限人）")
    s.add_argument("--again", action="store_true", help="重新做，次数从头算")
    s.set_defaults(func=cmd_onboard_start)
    s = ob.add_parser("show", parents=[common], help="做到哪一步、结果（只读）")
    s.set_defaults(func=cmd_onboard_show)

    s = sub.add_parser("discuss", parents=[common],
                       help="和当前阶段的角色讨论一个变更、草稿或需求候选（仅限人；标准输入、输出一行一个 JSON，02-engine.md 第 30 节）")
    s.add_argument("target", metavar="CHG-NNNN|D-NNNN|CAND-NNNN", help="讨论的对象：变更（当前阶段的角色）、草稿或需求候选（planner）")
    s.add_argument("--new", action="store_true", help="不接着上一次讨论的会话，开一个新的")
    s.add_argument("--check", action="store_true", help="只看现在能不能讨论：能时输出 allowed、退出码 0，不能时 refused、退出码 2")
    s.set_defaults(func=cmd_discuss)

    s = sub.add_parser("inbox", parents=[common], help="列出所有等人处理的事项（按阻塞的影响面排序）和调度器的状态（只读）")
    s.add_argument("--at", metavar="时间", help="以这个时间算等了多久（格式 2026-01-31T00:00:00Z），默认为现在")
    s.set_defaults(func=cmd_inbox)

    s = sub.add_parser("metrics", parents=[common], help="流程类的健康指标：打回率、争议裁决、流转时间、通道变化、成功标准、AI 配置回归（只读）")
    s.add_argument("--since", metavar="时间", help="只算这个时间（含）之后的，2026-01-01 或 2026-01-01T00:00:00Z（UTC）")
    s.add_argument("--until", metavar="时间", help="只算这个时间（不含）之前的")
    s.set_defaults(func=cmd_metrics)

    cf = sub.add_parser("config", help="项目配置（aipm.yaml）的读写：主干分支、审批人、Agent 启动命令、测试命令、隔离的两个开关、会话的环境变量").add_subparsers(
        dest="config_command", required=True)
    s = cf.add_parser("get", parents=[common], help="读配置：文件里的值和主干上提交了的值（只读）")
    s.add_argument("key", nargs="?", choices=list(configedit.KEYS), help="只读这一项")
    s.set_defaults(func=cmd_config_get)
    s = cf.add_parser("set", parents=[common], help="改一项：只改主检出里 aipm.yaml 的那一行，不提交（仅限人）")
    s.add_argument("key", choices=list(configedit.SCALARS))
    s.add_argument("value")
    s.set_defaults(func=cmd_config_set)
    ap = cf.add_parser("approver", help="登记、修改、删除审批人（仅限人；只改 aipm.yaml，不提交）").add_subparsers(
        dest="approver_command", required=True)
    s = ap.add_parser("add", parents=[common], help="登记一个审批人")
    s.add_argument("--name", required=True, help="名字：字母、数字和 . _ @ -")
    s.add_argument("--public-key", required=True, metavar="公钥", help="SSH 公钥那一行，或 .pub 文件的路径")
    s.add_argument("--can", action="append", required=True, metavar="权限",
                   help="能做的事：all、approve、deploy……，只批准某个阶段写 approve:<阶段>；可重复，也可用逗号隔开")
    s.add_argument("--forge", metavar="账号", help="在代码托管平台上的账号（平台上的批准回流时对应到这个人）")
    s.set_defaults(func=cmd_config_approver)
    s = ap.add_parser("update", parents=[common], help="改一个审批人的公钥、权限或平台账号")
    s.add_argument("--name", required=True)
    s.add_argument("--public-key", metavar="公钥", help="新的公钥那一行，或 .pub 文件的路径（换密钥）")
    s.add_argument("--can", action="append", metavar="权限", help="新的权限（整个替换）；可重复，也可用逗号隔开")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--forge", metavar="账号", help="新的平台账号")
    g.add_argument("--no-forge", action="store_true", help="去掉平台账号")
    s.set_defaults(func=cmd_config_approver)
    s = ap.add_parser("rename", parents=[common], help="改审批人的名字（只在这个名字还没签过任何东西时可以）")
    s.add_argument("--name", required=True, help="现在的名字")
    s.add_argument("--to", required=True, metavar="新名字")
    s.set_defaults(func=cmd_config_approver)
    s = ap.add_parser("remove", parents=[common], help="删掉一个审批人")
    s.add_argument("--name", required=True)
    s.set_defaults(func=cmd_config_approver)
    ev = cf.add_parser("env", help="agents.env 加、删一个名字：会话还能拿到的环境变量（仅限人；只改 aipm.yaml，不提交）").add_subparsers(
        dest="env_command", required=True)
    for op, what in (("add", "加上一个名字（例如 CLAUDE_CODE_OAUTH_TOKEN）"), ("remove", "删掉一个名字（正好是它的那一项）")):
        s = ev.add_parser(op, parents=[common], help=what)
        s.add_argument("name", help="环境变量的名字：大写字母、数字和下划线。只写名字，值不要写进 aipm.yaml")
        s.set_defaults(func=cmd_config_env)

    s = sub.add_parser("history", parents=[common], help="原样列出流转记录：一个变更（连同来源信号、候选、事故和修复变更），或全部")
    s.add_argument("--change", metavar="CHG", help="只列这个变更和顺着引用串起来的对象；不给时列出全部记录")
    s.set_defaults(func=cmd_history)

    s = sub.add_parser("archive", parents=[common], help="把早于某个时间的流转记录、探测和事故记录、用时记录搬进归档分段（定时任务、人；角色会话不能运行）")
    s.add_argument("--before", metavar="时间", help="归档这个时间（UTC，2026-01-01T00:00:00Z）之前的；不给时按 --keep-days")
    s.add_argument("--keep-days", type=float, help="保留最近几天的不归档（默认 aipm.yaml 的 archive.keep_days，35）")
    s.set_defaults(func=cmd_archive)

    dr = sub.add_parser("doctor", help="自检").add_subparsers(dest="doctor_command", required=True)
    s = dr.add_parser("isolation", parents=[common], help="操作系统级的隔离的自检：在当前配置的隔离里真的去试，逐项报告挡住了没有（人运行；角色会话不能运行）")
    s.add_argument("--purpose", choices=["check", "session"], help="只试检查命令或会话；不给时两样都试")
    s.set_defaults(func=cmd_doctor_isolation)
    s = dr.add_parser("signing", parents=[common, signer], help="签名密钥能不能用：用它签一份不记录的内容，核对登记在审批人名单里的是谁、能做什么（只读；人运行）")
    s.set_defaults(func=cmd_doctor_signing)

    s = sub.add_parser("upgrade", parents=[common], help="新版本的引擎和这个项目差了什么：缺的配置项、改了的模板（新模板放进 .aipm/upgrade/ 让人合并），进行中的变更要重做哪一步")
    s.add_argument("--gates", action="store_true", help="对每个进行中的变更运行它现在这个阶段的闸门（只看，不记录、不推进；会运行检查命令）")
    s.set_defaults(func=cmd_upgrade)

    ln = sub.add_parser("lane", help="通道").add_subparsers(dest="lane_command", required=True)
    s = ln.add_parser("verify", parents=[common, target], help="用实际改动核对通道（供 CI 调用）")
    s.add_argument("--apply", action="store_true", help="命中升级规则时直接升级")
    s.set_defaults(func=cmd_lane_verify)
    s = ln.add_parser("set", parents=[common, target, signer], help="人工指定通道（降级的唯一途径）")
    s.add_argument("lane", choices=["hotfix", "minor", "feature", "critical"])
    s.add_argument("--reason", required=True)
    s.add_argument("--by")
    s.set_defaults(func=cmd_lane_set)

    s = sub.add_parser("regress", parents=[common, target, signer], help="把变更退回更早的阶段（仅限人）")
    s.add_argument("--to", required=True, choices=["plan", "design", "architect"])
    s.add_argument("--reason", required=True)
    s.add_argument("--by")
    s.set_defaults(func=cmd_regress)
    s = sub.add_parser("escalate", parents=[common, target], help="把需要人决定的事交给人：变更立即暂停，人回答之后继续（角色用）")
    s.add_argument("question", help="要人决定什么：选项、你倾向哪个、为什么自己定不了")
    s.set_defaults(func=cmd_escalate)
    s = sub.add_parser("answer", parents=[common, target, signer], help="回答角色上报的问题（仅限人，要签名）。回答不是批准")
    s.add_argument("question", metavar="Q-N|SIG-NNNN", help="问题的编号：变更里的 Q-n，或项目级的问题（triager）那条信号")
    s.add_argument("--text", required=True, help="回答")
    s.add_argument("--allow-write", action="append", metavar="文件", help="同时允许负责的角色写这个文件（方案分给了它、aipm.yaml 没放开的），"
                                                                       "改 aipm.yaml 的 roles。可以重复")
    s.add_argument("--by")
    s.set_defaults(func=cmd_answer)
    oq = sub.add_parser("open-question", help="需求文档（intent.md、spec.md）里的待定问题：列出、回答（回答仅限人，要签名）").add_subparsers(
        dest="open_question_command", required=True)
    s = oq.add_parser("list", parents=[common, target], help="列出待定问题：编号、原文、是否已回答、答案、候选答案和 AI 的建议（只读）")
    s.add_argument("--candidate", metavar="CAND-NNNN", help="需求候选的需求文档里的待定问题（不和 --change 一起用）")
    s.add_argument("--draft", metavar="D-NNNN", help="本机草稿里的待定问题（不和 --change、--candidate 一起用）")
    s.set_defaults(func=cmd_open_question_list)
    s = oq.add_parser("resolve", parents=[common, target, signer],
                      help="回答一个待定问题（仅限人，要签名，只在 plan、design 等审批时）：勾上那一项、写上答案并提交。不作废独立审查，也不是批准")
    s.add_argument("question", metavar="文档:编号", help="问题的编号，见 aipm open-question list，例如 spec.md:3f2a9c1b")
    how = s.add_mutually_exclusive_group(required=True)
    how.add_argument("--text", help="答案（一行）")
    how.add_argument("--option", type=int, metavar="N", help="选第 N 个候选答案（从 1 数）")
    s.add_argument("--candidate", metavar="CAND-NNNN", help="回答需求候选的需求文档里的问题（不和 --change 一起用）")
    s.add_argument("--draft", metavar="D-NNNN", help="回答本机草稿里的问题（不签名，不和 --change、--candidate 一起用）")
    s.add_argument("--by")
    s.set_defaults(func=cmd_open_question_resolve)

    for name, fn, text in (("resume", cmd_resume, "解除暂停，或从暂缓恢复到暂缓之前的状态（仅限人）"), ("cancel", cmd_cancel, "取消变更（仅限人）"),
                           ("suspend", cmd_suspend, "暂缓一个上线之前的变更：停下来、保留进度，之后用 resume 恢复（仅限人，要签名）")):
        s = sub.add_parser(name, parents=[common, target, signer], help=text)
        s.add_argument("--reason", required=True)
        s.add_argument("--by")
        s.set_defaults(func=fn)

    t = sub.add_parser("task", help="更新任务状态").add_subparsers(dest="task_command", required=True)
    for name, fn, text in (("start", cmd_task_start, "标记任务开始"), ("done", cmd_task_done, "标记任务完成")):
        s = t.add_parser(name, parents=[common, target, signer], help=text)
        s.add_argument("task", metavar="T-NN")
        s.add_argument("--by", help="人代某个角色改任务状态时：审批人的名字（要签名）")
        s.set_defaults(func=fn)
    return p


def _own_change_only(args) -> None:
    """agent 会话（有角色、有变更）只能对自己的变更运行命令。不只靠 hook：待办箱代执行的命令也走这里。"""
    role, mine = os.environ.get("AIPM_ROLE"), os.environ.get("AIPM_CHANGE")
    if role == permissions.SURVEYOR and args.func not in (cmd_guard_write, cmd_guard_bash, cmd_guard_read):
        raise AipmError("了解项目的会话不运行 aipm 命令，要人知道的事写进 proposal.json 的 notes。")
    asked = getattr(args, "change", None)
    if role and mine and asked not in (None, mine):
        raise AipmError(f"你在处理 {mine}，不能对 {asked} 运行 aipm 命令。")


def _discussion_only(args, argv: list[str]) -> None:
    """讨论的会话（AIPM_DISCUSSION，第 30 节）只能运行只读的 aipm 命令（guard.DISCUSSION_AIPM），候选的讨论还能存自己的文档。
    不只靠 Bash 的 hook：会话的待办箱、隔离里经代理转交的命令也走这里。守卫的 hook 本身不算。"""
    if not os.environ.get("AIPM_DISCUSSION") or args.func in (cmd_guard_write, cmd_guard_bash, cmd_guard_read):
        return
    positional = [a for a in argv if not a.startswith("-")]
    if not guard.discussion_allows(positional, os.environ.get("AIPM_CANDIDATE") or None):
        raise AipmError(f"讨论的会话不能运行 aipm {' '.join(positional[:2])}：讨论里只能运行只读的命令"
                        "（status、check、open-question list……），批准、驳回、回答问题和改状态的命令由人在讨论之外做")


_built: tuple[argparse.ArgumentParser, dict[int, str]] | None = None


def _parser() -> tuple[argparse.ArgumentParser, dict[int, str]]:
    """一个进程里只建一次解析器（建一次要加上千个子解析器）。调度器代执行待办箱、测试会在同一个进程里调用很多次 main。
    另外记下建的时候每个命令函数在这个模块里的名字：解析出来的函数按名字换成模块里现在的那个（测试会替换命令函数）。"""
    global _built
    if _built is None:
        _built = build_parser(), {id(v): k for k, v in globals().items() if k.startswith("cmd_")}
    return _built


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if os.environ.get(broker.ENV):  # 会话在隔离里：命令交给隔离外面的代理，以这个会话的身份执行（第 26 节）
        return broker.client(argv)
    try:
        parser, names = _parser()
        args = parser.parse_args(argv)
    except SystemExit as e:  # 参数不对：调度器代执行待办箱里的命令时，不能让它把调度器也退出了
        return e.code if isinstance(e.code, int) else 2
    args.func = globals().get(names.get(id(args.func), ""), args.func)
    session, code, error = None, 2, None
    if getattr(args, "key", None):  # 人用 --key 给的私钥：这条命令里运行的检查命令（approve 要重跑闸门）读不到它（第 26 节）
        isolation.add_secret(args.key)
    checks.forget()  # 检查结果只在一条命令里复用（一条命令通常就是一个进程；测试和调度器代执行待办箱时会在同一个进程里调用）
    with history.command(argv) as context:  # 流转记录里的“谁”和“哪条命令”
        try:
            _own_change_only(args)
            _discussion_only(args, argv)
            # guard 是写文件之前的 hook，只读，要快；init 自己建状态目录
            if args.func not in (cmd_init, cmd_guard_write, cmd_guard_bash, cmd_guard_read):
                session = store.begin(argv)
            code = args.func(args)
        except AipmError as e:
            error = str(e)
            print(f"错误：{e}", file=sys.stderr)
        except OSError as e:
            if e.errno not in (errno.EPERM, errno.EACCES, errno.EROFS) or not os.environ.get("AIPM_STATE_ROOT"):
                raise
            # 会话的沙箱只允许它写自己的目录（角色的工作区，或仲裁的材料目录），写不了主检出里的状态。
            # 把命令记进那个目录的待办箱，调度器在会话结束后替它执行。
            own = agents.session_dir(Path(os.environ["AIPM_STATE_ROOT"]))
            if own is None:
                print(f"错误：无法写入引擎状态（{e}）。", file=sys.stderr)
            else:
                agents.enqueue(own, argv)
                print(f"已记录：aipm {' '.join(argv)}\n这个会话不能直接修改引擎状态，引擎会在会话结束后执行它。不需要重试，继续你的工作。")
                code = 0
        except Exception as e:
            error = f"{type(e).__name__}：{e}"
            raise
        finally:
            try:  # 命令失败了而它已经写下了一些记录：记一条，读的人知道那些记录属于一条没做完的命令
                history.failed(context, code, error)
            except AipmError as e:
                print(f"错误：{e}", file=sys.stderr)
                code = code or 2
            # 不论成败都提交：已经写下的状态是事实，不能留在工作区里
            if session is not None:
                try:
                    unpushed = store.finish(session, code)
                except store.NotPushed as e:  # 做完了、在本地提交了，只是没推上去：和“命令出错”分开（25.6）
                    print(f"错误：{e}", file=sys.stderr)
                    unpushed = True
                except AipmError as e:
                    print(f"错误：{e}", file=sys.stderr)
                    code, unpushed = code or EXIT_ERROR, False
                if unpushed and code in (EXIT_OK, EXIT_NO):
                    code |= EXIT_UNPUSHED
    return code


if __name__ == "__main__":
    sys.exit(main())
