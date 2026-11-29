"""aipm 命令行入口。M1 范围：init / new / status / check / submit / approve / reject。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import gates, md
from .repo import (STAGES, AipmError, Change, Project, dump_yaml, find_project_root, git, now,
                   resource_root, sha256)

M1_LANES = ("feature", "critical")
M1_STAGES = ("plan", "design", "architect")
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

def _from_template(name: str) -> str:
    return (resource_root() / "templates" / "change" / name).read_text(encoding="utf-8")


def _enter_stage(change: Change, status: dict, stage: str) -> list[str]:
    """进入新阶段时的准备工作。返回给用户看的说明。"""
    notes = []
    title = status["title"]
    if stage == "design" and not change.path("spec.md").exists():
        text = _from_template("spec.md").replace("# Spec：<标题>", f"# Spec：{title}")
        text = md.set_front_matter(text, "change_id", change.id)
        text = md.set_front_matter(text, "intent_sha256", sha256(change.path("intent.md")))
        change.path("spec.md").write_text(text, encoding="utf-8")
        notes.append("已创建 spec.md")
    if stage == "architect" and not change.path("tech-plan.md").exists():
        text = _from_template("tech-plan.md").replace("# Tech Plan：<标题>", f"# Tech Plan：{title}")
        text = md.set_front_matter(text, "change_id", change.id)
        if change.path("spec.md").is_file():
            text = md.set_front_matter(text, "spec_sha256", sha256(change.path("spec.md")))
        change.path("tech-plan.md").write_text(text, encoding="utf-8")
        notes.append("已创建 tech-plan.md")
    if stage == "develop":
        status["baseline_commit"] = git(change.project.root, "rev-parse", "HEAD")
        trace = change.trace or {}
        status["tasks"] = {t["id"]: {"status": "pending", "blocked_by": None} for t in trace.get("tasks") or []}
        status["tests"] = {t["id"]: {"status": "pending", "fix_attempts": 0, "disputes": 0}
                           for t in trace.get("tests") or []}
        notes.append(f"已登记 {len(status['tasks'])} 个任务、{len(status['tests'])} 个测试")
        if status["baseline_commit"] is None:
            notes.append("当前目录不是 git 仓库或没有提交，baseline_commit 为空")
    return notes


def _advance(change: Change, status: dict) -> list[str]:
    stages = change.lane["stages"]
    i = stages.index(status["stage"])
    if i == len(stages) - 1:
        status["state"] = "done"
        return ["已是最后一个阶段，变更完成"]
    status["stage"], status["state"] = stages[i + 1], "in_progress"
    return [f"进入 {stages[i + 1]} 阶段", *_enter_stage(change, status, stages[i + 1])]


def _require_m1_stage(stage: str) -> None:
    if stage not in M1_STAGES:
        raise AipmError(f"{stage} 阶段的闸门尚未实现（M1 只覆盖 {' / '.join(M1_STAGES)}）。")


def _actor(args) -> str:
    who = args.by or git(Path.cwd(), "config", "user.name") or os.environ.get("USER")
    if not who:
        raise AipmError("无法确定审批人，请用 --by 指定。")
    return who


def _refuse_agents() -> None:
    role = os.environ.get("AIPM_ROLE")
    if role:
        raise AipmError(f"当前会话的角色是 {role}。审批只能由人执行。")


# ---------- 命令 ----------

def cmd_init(args) -> int:
    root = Path.cwd()
    created = []
    for name in ("aipm.yaml", "lanes.yaml"):
        if not (root / name).exists():
            shutil.copyfile(resource_root() / "templates" / "config" / name, root / name)
            created.append(name)
    for d in ("changes", "contracts"):
        if not (root / d).exists():
            (root / d).mkdir()
            created.append(d + "/")
    emit(args, {"created": created}, "已创建：" + "、".join(created) if created else "项目已初始化，无需改动。")
    return 0


def cmd_new(args) -> int:
    project = Project(find_project_root())
    if args.lane not in M1_LANES:
        raise AipmError(f"M1 只支持 {' / '.join(M1_LANES)} 通道，{args.lane} 通道在 M4 实现。")
    if args.lane not in project.lanes:
        raise AipmError(f"lanes.yaml 里没有通道 {args.lane}。")
    change_id = project.next_change_id()
    change = Change(project, change_id)
    change.dir.mkdir(parents=True)
    (change.dir / "change-requests").mkdir()

    text = _from_template("intent.md").replace("# Intent：<标题>", f"# Intent：{args.title}")
    for key, value in (("change_id", change_id), ("title", args.title), ("origin", args.origin),
                       ("origin_refs", args.ref or [])):
        text = md.set_front_matter(text, key, value)
    change.path("intent.md").write_text(text, encoding="utf-8")
    dump_yaml({"change_id": change_id, "success_criteria": []}, change.path("trace.yaml"))

    ts = now()
    branch = f"chg/{change_id}"
    status = {
        "change_id": change_id, "title": args.title, "branch": branch,
        "origin": {"type": args.origin, "refs": args.ref or []},
        "lane": args.lane,
        "lane_history": [{"lane": args.lane, "at": ts, "by": _actor(args), "reason": args.reason or "创建时指定"}],
        "stage": "plan", "state": "in_progress", "blocked_reason": None, "baseline_commit": None,
        "approvals": [], "tasks": {}, "tests": {},
        "change_requests": {"open": [], "l2_plus_count": 0},
        "outcome": None, "created_at": ts, "updated_at": ts,
    }
    change.save_status(status)

    notes = []
    if not args.no_branch:
        if git(project.root, "rev-parse", "--git-dir") is None:
            notes.append("当前目录不是 git 仓库，未创建分支")
        else:
            # 总是从主干切出，保证各变更互相独立
            base = project.config.get("base_branch", "main")
            if git(project.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}") is None:
                notes.append(f"主干分支 {base} 不存在（或还没有提交），未创建分支。可在 aipm.yaml 的 base_branch 里修改")
            elif git(project.root, "switch", "-c", branch, base) is None:
                notes.append(f"从 {base} 创建分支 {branch} 失败，请手动处理")
            else:
                notes.append(f"已从 {base} 切出并切换到分支 {branch}")
    rel = change.dir.relative_to(project.root)
    emit(args, {"change_id": change_id, "dir": str(rel), "notes": notes},
         "\n".join([f"已创建 {change_id}：{rel}/", f"下一步：填写 {rel}/intent.md 和 trace.yaml 的 success_criteria，然后运行 aipm submit", *notes]))
    return 0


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
    lines = []
    for s in rows:
        line = f"{s['change_id']}  {s['lane']:<8} {s['stage']:<9} {s['state']:<17} {s['title']}"
        if s["blocked_reason"]:
            line += f"\n          阻塞原因：{s['blocked_reason']}"
        for a in s["approvals"]:
            verdict = "批准" if a["decision"] == "approved" else "驳回"
            line += f"\n          {a['at']} {a['by']} {verdict} {a['artifact']}"
        lines.append(line)
    emit(args, {"changes": rows}, "\n".join(lines) if lines else "还没有任何变更。")
    return 0


def cmd_check(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    stage = args.stage or change.status["stage"]
    _require_m1_stage(stage)
    results = gates.run(change, stage)
    ok = gates.passed(results)
    emit(args, {"change_id": change.id, "stage": stage, "passed": ok, "checks": [r.as_dict() for r in results]},
         f"{change.id} · {stage} 阶段闸门\n{render_results(results)}\n结论：{'通过' if ok else '未通过'}")
    return 0 if ok else 1


def cmd_submit(args) -> int:
    change = Project(find_project_root()).resolve_change(args.change)
    status = change.status
    if status["state"] != "in_progress":
        raise AipmError(f"{change.id} 当前状态是 {status['state']}，只有 in_progress 才能提交。")
    stage = status["stage"]
    _require_m1_stage(stage)
    results = gates.run(change, stage)
    if not gates.passed(results):
        emit(args, {"change_id": change.id, "stage": stage, "passed": False, "checks": [r.as_dict() for r in results]},
             f"{change.id} · {stage} 阶段闸门未通过，未提交。\n{render_results(results)}")
        return 1
    if stage in change.lane.get("human_gates", []):
        status["state"] = "awaiting_approval"
        notes = [f"{stage} 阶段闸门通过，等待人工审批（aipm approve / aipm reject）"]
    else:
        notes = [f"{stage} 阶段闸门通过，本阶段无人工闸门", *_advance(change, status)]
    change.save_status(status)
    emit(args, {"change_id": change.id, "passed": True, "stage": status["stage"], "state": status["state"], "notes": notes},
         f"{change.id}：" + "；".join(notes))
    return 0


def _record(change: Change, status: dict, stage: str, decision: str, by: str, comment: str) -> None:
    for artifact in gates.STAGE_ARTIFACTS.get(stage, []):
        path = change.path(artifact)
        if path.is_file():
            status["approvals"].append({"stage": stage, "artifact": artifact, "sha256": sha256(path),
                                        "decision": decision, "by": by, "at": now(), "comment": comment})


def _awaiting(args) -> tuple[Change, dict]:
    _refuse_agents()
    change = Project(find_project_root()).resolve_change(args.change)
    status = change.status
    if status["state"] != "awaiting_approval":
        raise AipmError(f"{change.id} 当前状态是 {status['state']}，没有等待审批的内容。")
    return change, status


def cmd_approve(args) -> int:
    change, status = _awaiting(args)
    stage = status["stage"]
    results = gates.run(change, stage)  # 提交之后文档可能又被改过
    if not gates.passed(results):
        emit(args, {"change_id": change.id, "passed": False, "checks": [r.as_dict() for r in results]},
             f"{change.id} 的 {stage} 阶段闸门现在不通过，无法批准。请驳回后修正。\n{render_results(results)}")
        return 1
    _record(change, status, stage, "approved", _actor(args), args.comment or "")
    notes = _advance(change, status)
    change.save_status(status)
    emit(args, {"change_id": change.id, "stage": status["stage"], "state": status["state"], "notes": notes},
         f"{change.id}：已批准 {stage}；" + "；".join(notes))
    return 0


def cmd_reject(args) -> int:
    change, status = _awaiting(args)
    stage = status["stage"]
    _record(change, status, stage, "rejected", _actor(args), args.reason)
    status["state"] = "in_progress"
    change.save_status(status)
    emit(args, {"change_id": change.id, "stage": stage, "state": "in_progress"},
         f"{change.id}：已驳回 {stage}，退回修改。理由：{args.reason}")
    return 0


# ---------- 参数 ----------

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="以 JSON 输出")
    target = argparse.ArgumentParser(add_help=False)
    target.add_argument("--change", metavar="CHG", help="变更 ID；默认从环境变量、分支或唯一进行中的变更推断")

    p = argparse.ArgumentParser(prog="aipm", description="AI 场景下自主迭代的项目开发管理引擎")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init", parents=[common], help="在当前目录初始化项目").set_defaults(func=cmd_init)

    s = sub.add_parser("new", parents=[common], help="创建一个变更")
    s.add_argument("--title", required=True)
    s.add_argument("--origin", default="human", choices=["human", "metrics", "feedback", "ticket", "incident", "postmortem"])
    s.add_argument("--ref", action="append", help="来源信号或候选的 ID，可重复")
    s.add_argument("--lane", default="feature", choices=["hotfix", "minor", "feature", "critical"])
    s.add_argument("--reason", help="选择该通道的理由")
    s.add_argument("--by", help="创建人；默认取 git 用户名")
    s.add_argument("--no-branch", action="store_true", help="不创建 git 分支")
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("status", parents=[common, target], help="查看变更状态")
    s.add_argument("--all", action="store_true", help="列出全部变更")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("check", parents=[common, target], help="运行机器闸门")
    s.add_argument("--stage", choices=STAGES, help="默认为当前阶段")
    s.set_defaults(func=cmd_check)

    sub.add_parser("submit", parents=[common, target], help="闸门通过后请求出阶段").set_defaults(func=cmd_submit)

    s = sub.add_parser("approve", parents=[common, target], help="批准当前阶段（仅限人）")
    s.add_argument("--by", help="审批人；默认取 git 用户名")
    s.add_argument("--comment")
    s.set_defaults(func=cmd_approve)

    s = sub.add_parser("reject", parents=[common, target], help="驳回当前阶段（仅限人）")
    s.add_argument("--reason", required=True)
    s.add_argument("--by", help="审批人；默认取 git 用户名")
    s.set_defaults(func=cmd_reject)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except AipmError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
