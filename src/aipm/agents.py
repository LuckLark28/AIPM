"""调度器：根据仓库状态决定现在该启动哪个角色，并启动它。

分两部分：
- plan()：只读状态，按固定的对应关系得出要做的事。确定性的，不用模型。
- launch()：用配置的命令起一个无头的 agent 会话，带锁、时限和无进展检测。

调度器自己也会做几件确定性的事（建工作区、合并、提交出阶段），不需要 agent。
规则见 docs/design/02-engine.md 第 11 节。
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import shlex
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import cr as crs
from . import cachecost, develop, gates, guard, handoff, history, isolation, maintain, owners, permissions, proc, rereview, review, units, workspace
from .repo import AipmError, Change, Project, append_line, find_work_root, git, load_yaml, now, read_jsonl, resource_root, schema_errors, write_text

LOCAL_DIR = ".aipm/agents"  # 本机的临时文件：锁、提示词、会话日志。调度状态和埋点在状态分支的 agents/ 下
OUTBOX = ".aipm/outbox.jsonl"  # 相对会话自己的目录。会话写不了主检出时，改变状态的命令先记在这里
ARBITRATION = ".aipm/arbitration"  # 仲裁材料目录，相对主检出：<变更>/<变更请求>/
CANDIDATE_WORK = ".aipm/candidates"  # planner 起草候选需求文档的目录，相对主检出：<候选>/（reqdoc.py，02-engine.md 第 28 节）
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
    action: str | None = None     # engine 动作：start | merge_submit | submit | hand_over | catch_up | upgrade_lane | ...
    task: str | None = None
    # plan、design、architect、deploy 启动这个阶段的角色时：它该修的闸门失败 {闸门: [原话]}。启动之前据此数返工次数（owners.relaunch）
    sendback: dict[str, list[str]] | None = None
    # hand_over：要交给人的失败 {闸门: [原话]} 和闸门的名字
    failures: dict[str, list[str]] | None = None
    titles: dict[str, str] = field(default_factory=dict)
    # 决定这件事时的那次闸门运行：观察到的偶发失败（调度器执行时记下来），交给人时据以行动的结果
    findings: list[dict] = field(default_factory=list)
    results: list = field(default_factory=list)
    # develop：这个会话属于哪个工作单元（审查报告 G1），和这一次会话要做的任务（一个会话装不下单元的全部任务时分几次做）
    unit: str | None = None
    batch: list[str] = field(default_factory=list)
    # 起草候选的需求文档（action 是 candidate_doc）：哪个候选。会话没有变更，只能写这个候选的起草目录（第 28 节）
    candidate: str | None = None

    def as_dict(self) -> dict:
        out = {"key": self.key, "kind": self.kind, "role": self.role, "change_id": self.change_id,
               "cwd": str(self.cwd), "reason": self.reason, "details": self.details, "action": self.action}
        if self.candidate:
            out["candidate"] = self.candidate
        if self.unit:
            out["unit"], out["batch"] = self.unit, self.batch
        if self.failures:
            out["failures"] = self.failures
        return out


@dataclass
class Waiting:
    """不由调度器推进的情况：等人，或等外部事件。"""
    change_id: str | None
    reason: str


# ---------- 判定：现在该做什么 ----------

def _review_state(change: Change) -> tuple[str, list[str]]:
    """审查状态和未解决的阻断意见，来自引擎记录的审查（aipm review），不读方案里的文字。"""
    return review.state(change)


def _routed(change: Change, stage: str) -> tuple[owners.Routed, list]:
    """这个阶段的闸门结果，按归属分好。这里只看、不写任何状态（--dry-run 也调用它）；
    观察到的偶发失败由调度器在真正执行这一轮时记下（Job.findings）。"""
    results = gates.run(change, stage)
    return owners.route(change, stage, results), results


def answer_lines(status: dict, role: str | None = None) -> list[str]:
    """人对这个阶段里上报的问题的回答：带给接着干活的每个角色（审查报告 C5）。

    问题的原文只带给提问的那个角色。它是角色自己写的，带给别的角色就成了角色之间互通消息的渠道：
    test 可以把断言写进问题里让 dev 看到，绕过各角色互相看不到产出的隔离。别的角色只看到人的回答，人决定说什么。"""
    out = []
    for q in status.get("questions") or []:
        a = q.get("answer")
        if a and q["stage"] == status["stage"]:
            asked = f"你在 {q['stage']} 阶段问的：{q['text'][:500]}" if q["role"] == role else f"{q['role']} 在 {q['stage']} 阶段问的，问题原文不转给别的角色"
            out.append(f"人对上报问题 {q['id']} 的回答（{asked}）——{a['by']} 答：{a['text'][:2000]}。"
                       "按这个回答继续；需要时把这个决定写进你的产出（例如文档里的假设或待定问题），后面的角色才看得到")
    return out


def open_questions(status: dict) -> list[dict]:
    return [q for q in status.get("questions") or [] if q.get("answer") is None]


def _rejections(status: dict, stage: str) -> list[str]:
    """这个阶段最近一次审批是驳回时，返回要告诉 agent 的话。之后批准过或因退回作废了就不再提。"""
    latest: dict[str, dict] = {}
    for a in status.get("approvals", []):
        if a.get("stage") == stage:
            latest[a["artifact"]] = a
    # 一次驳回会给每个文档（deploy 阶段还有发布确认）各记一条，同一个理由只说一次
    said = dict.fromkeys((a["by"], a.get("comment") or "没有写理由") for a in latest.values() if a["decision"] == "rejected")
    return [f"上一次提交被 {by} 驳回，理由：{comment}。按理由修改后再提交；认为不需要修改时，在提交的文档里写明依据，不要原样重新提交"
            for by, comment in said]


REWORK_ADVICE = {
    "merge": "怎么改：还没有合并的不合规提交必须从分支的历史里拿掉，用 git rebase --onto <提交>~1 <提交>（提交号见上面的原因）；"
             "补一个撤销的提交不行，核对是逐个提交做的。已经合并进变更分支的提交相反：不能拿掉，只能用新的提交修改"
             "（原因里写着“不再包含已经合并进变更分支的提交”时，照那里的办法恢复）。"
             "未提交的改动要么提交，要么清理掉。改完重新运行 aipm task done",
    "tests": "怎么改：你的工作区已经同步了合并后的内容，里面有测试，可以直接运行。只改实现，不改测试。"
             "认为某个测试本身不符合规格，就对它提 target: test 的变更请求，不要为了让它通过而偏离规格。"
             "失败的是以前的变更留下的测试、而它确实该跟着这次的需求改：这是方案的范围问题，提 target: tech-plan 的变更请求。"
             "你之前的提交已经合并进变更分支：用新的提交修改，不要 reset、rebase 或 amend 已有的提交。"
             "改完提交，重新运行 aipm task done",
    "evidence": "怎么改：每个登记的测试都要有名字里带测试 ID 的用例（例如 test_ts01_…），并且断言要能区分改动前后："
                "在没有这次改动的代码上运行，它应当失败。你的工作区里没有实现代码，按 spec 和契约把断言补上。"
                "认为登记本身有问题（比如这个测试本来就是保护已有行为的，应当登记 baseline: pass），提 target: tech-plan 的变更请求。"
                "你之前的提交已经合并进变更分支：用新的提交修改，不要 reset、rebase 或 amend 已有的提交。"
                "改完提交，重新运行 aipm task done",
    "reproduce": "怎么改：复现测试要在出问题的那个提交上失败（引擎在那个提交的完整内容上放上你的测试文件运行它），在修复之后通过。"
                 "对照任务说明里事故的证据（探测失败的内容），断言故障表现出来的行为；只能依赖出问题的提交里已有的东西，"
                 "导入修复里才有的函数会让测试在那里跑不起来，不算复现。确实复现不了，不要硬写一个无关的测试：次数用完后引擎会交给人。"
                 "你之前的提交已经合并进变更分支：用新的提交修改。改完提交，重新运行 aipm task done",
    "review": "怎么改：独立的代码审查认为上面这些验收标准没有满足（或有没解决的阻断意见）。对照 spec 的那几条改；"
              "审查者的意见不一定对：确实满足的，在改动里写明依据，或用 aipm review respond --kind code <R-n> \"...\" 回应意见，"
              "下一轮审查会看到。你之前的提交已经合并进变更分支：用新的提交修改。改完提交，重新运行 aipm task done",
    "quality": "怎么改：上面是项目配置的检查（构建、静态检查、类型检查、依赖或安全扫描）的输出。按输出修，不要为了让检查通过而改检查的配置"
               "（它在 aipm.yaml 里，你也改不了）。你之前的提交已经合并进变更分支：用新的提交修改。改完提交，重新运行 aipm task done",
    "flaky": "怎么改：你写的测试在同一份代码上时过时不过（上面写了失败和通过各几次）。这是这次变更的问题，引擎不会放过："
             "找出不稳定的原因（依赖当前时间、执行顺序、随机数、共享的全局状态、外部服务、没有等待完成的异步操作），"
             "改到每次运行结果都一样；断言的含义不要变。你之前的提交已经合并进变更分支：用新的提交修改。改完提交，重新运行 aipm task done",
}


def tasks_per_session(project: Project) -> int:
    """一个 develop 会话最多做几个任务（agents.max_tasks_per_session，默认 5）。单元的任务更多时，引擎分几次会话接着做。"""
    try:
        return max(1, int(settings(project).get("max_tasks_per_session") or 5))
    except (TypeError, ValueError):
        return 5


def _rework_lines(project: Project, change: Change, role: str, open_tasks: list[str]) -> list[str]:
    """这个工作单元（role 是单元的名字）被退回返工时，要带给它的话：为什么没通过、怎么改，以及它提的争议被驳回的结论。
    别的单元的返工原因不带（里面可能有实现的内容）。"""
    lines = []
    entry = (change.status.get("rework") or {}).get(role)
    if entry and entry["reasons"]:
        left = max(0, rework_limit(project, change, role) - entry["attempts"])
        lines.append(f"你的任务被退回返工。还可以再被退回 {left} 次，用完后变更暂停、交给人。上一次没有通过的原因：")
        lines += entry["reasons"]
        if entry["kind"] in ("evidence", "reproduce", "flaky"):
            branch = change.status["branch"]
            lines.append(f"引擎核对的是变更分支 {branch} 上合并后的测试文件，不是你工作区里的那一份。"
                         f"两边不一样时，用 git diff {branch} -- <测试文件> 看差别")
        lines.append(REWORK_ADVICE[entry["kind"]])
    found = units.unit(change.trace, role)
    for c in crs.all_crs(change):
        if c["raised_by"] not in (role, found.role if found else role) or c["status"] != "rejected" \
                or not set(c["blocking_tasks"]) & set(open_tasks):
            continue
        if c["level"] == "dispute":
            if (c.get("arbitration") or {}).get("verdict") == "code_wrong":
                lines.append(f"你提出的争议 {c['id']}（{c['disputed_test']}）被仲裁驳回：测试符合规格，是实现错了。{c['arbitration']['reasoning']}")
        else:  # 不带回去的话，提出者不知道为什么被驳回，会拿同一个主张再提一次
            lines.append(f"你提出的变更请求 {c['id']} 被 {c['resolution']['decided_by']} 驳回，理由：{c['resolution']['reason']}。"
                         "按理由处理；没有新的证据，不要拿同一个主张再提一次")
    return lines


rework_limit = owners.rework_limit


def approved_docs_edited(change: Change) -> list[str]:
    """进行中的变更里，批准之后又被改动的文档（闸门 G1）。

    这不是哪个角色的活：角色无权改已批准的上游文档，把它当成闸门失败派给当前阶段的角色，只会空转到“没有进展”。
    所以调度器在启动任何角色之前先看这一项，有就直接交给人。
    例外：develop 期间有已采纳、待落实的 L1/L2 变更请求时，tech-plan.md 正在按请求修改，落实时会把新版本记为已批准。"""
    if change.status["state"] != "in_progress":
        return []
    found = gates.approved_doc_changes(change)
    if found and change.status["stage"] == "develop" and any(
            c["status"] == "accepted" and c["level"] in ("L1", "L2") for c in crs.all_crs(change)):
        for name in crs.STAGE_ARTIFACTS["architect"]:
            found.pop(name, None)
    return list(found.values())


def lane_upgrade(change: Change) -> tuple[str, str] | None:
    """这个变更命中了升级规则、该换到更重的通道时，返回（要去的通道，原因）。"""
    from . import lanes  # 避免循环导入

    v = lanes.verify(change)
    if not v["determinable"] or not v["escalations"]:
        return None
    return v["required"], "；".join(e["reason"] for e in v["escalations"])


def hand_over_edited_docs(project: Project, change_id: str, found: list[str]) -> str:
    """已批准的文档被改动：暂停变更，把原话交给人。返回信号 ID。"""
    return pause(project, change_id, "G1 没有通过：" + "；".join(found),
                 "这不是 agent 能修的，所以没有启动任何角色。把文档恢复成批准时的内容后用 aipm resume 继续；"
                 "改动是有意的，就用 aipm regress 退回对应阶段重新审批", gate="G1", quote=found)


def plan_change(project: Project, change: Change) -> tuple[list[Job], list[Waiting]]:
    """一个变更现在该做什么。所有判断都对着这个变更自己的工作区，和主检出、别的变更无关。"""
    status = change.status
    cid, stage, state, root = change.id, status["stage"], status["state"], change.workspace
    if state in ("done", "cancelled"):
        return [], []
    from . import discuss  # 避免循环导入
    talking = discuss.active(project, cid)
    if talking:  # 人在和角色讨论（02-engine.md 第 30 节）：这个变更的工作区归讨论用，调度器什么都不做，标记过期或讨论结束后照旧
        return [], [Waiting(cid, f"人在和 {talking.get('role') or '角色'} 讨论（{talking.get('started_at') or '刚开始'} 开始，"
                                 f"{talking.get('expires_at') or '马上'} 之前没有动静就过期）：讨论结束之前不启动角色、不动工作区")]
    if state in ("in_progress", "awaiting_approval") and stage in workspace.CATCH_UP_STAGES and workspace.behind(change):
        # 跟上主干是确定性的，冲突也不是哪个角色能修的：引擎自己合，冲突就交给人
        return [Job(f"{cid}:engine:catch_up", "engine", None, cid, root,
                    f"主干 {project.base} 前进了：把它合进变更的工作区，重新过 {stage} 阶段的闸门", action="catch_up")], []
    if state == "awaiting_approval" and rereview.waiting(status):
        return _rereview_jobs(project, change, rereview.waiting(status)), []
    if state == "awaiting_approval":
        why = "；".join(status.get("approval_reasons") or [])
        return [], [Waiting(cid, f"等人审批 {stage} 阶段（aipm approve / aipm reject）" + (f"：{why}" if why else ""))]
    if state == "awaiting_release":
        from . import release  # 避免循环导入
        latest = release.approved_release(status)
        if latest and latest["decision"] == "approved" and latest.get("via") == "policy":  # 引擎按策略确认的：由引擎执行，发布之前把条件重新判定一遍
            return [Job(f"{cid}:engine:release", "engine", None, cid, root, "按 auto_release 策略自动发布：重新核对条件后执行被确认的发布方案",
                        action="auto_release")], []
        why = release.unusable(change)
        if why:  # 确认再也用不了（主干前进了、确认之后又有提交、核对不过）：等下去也不会好，引擎作废它，回去重新确认
            return [Job(f"{cid}:engine:void", "engine", None, cid, root, f"发布确认已经用不了：{why[:200]}", action="void_release")], []
        return [], [Waiting(cid, "发布已确认，等发布作业执行 aipm deploy run（CI 或人）。发布命令成功、发布后检查通过才算已发布；"
                                 "要撤回用 aipm reject --reason")]
    if state == "awaiting_evaluation":
        return [], [Waiting(cid, "等人评估不可度量的成功标准（aipm outcome show）")]
    if state == "blocked":
        if handoff.suspended(status):  # 人主动暂缓：不推进，也不出现在等人的列表里（03-workbench.md 9.2），恢复之后照旧
            return [], []
        return [], [Waiting(cid, f"已暂停，等人处理：{status['blocked_reason']}")]
    asked = open_questions(status)
    if asked:  # 有上报的问题还没回答：不启动任何角色（正常情况下变更已经暂停，这里防止被别的途径解除暂停之后接着跑）
        return [], [Waiting(cid, "等人回答上报的问题：" + "；".join(f"{q['id']} {q['text'][:200]}" for q in asked))]
    edited = approved_docs_edited(change)
    if edited:  # 调度器会据此暂停变更；这里先不给任何角色派活（--dry-run 也看得到）
        return [], [Waiting(cid, "已批准的文档被改动，等人处理：" + "；".join(edited))]

    from . import incident  # 避免循环导入
    evidence = incident.evidence_lines(status)  # 事故的证据带给每个角色；人对上报问题的回答也带给每个角色（answer_lines）

    def agent(role: str, reason: str, code: str, cwd: Path = root, details: list[str] | None = None,
              sendback: dict[str, list[str]] | None = None) -> Job:  # 默认在变更的工作区里
        return Job(f"{cid}:{role}:{code}", "agent", role, cid, cwd, reason, evidence + answer_lines(status, role) + (details or []),
                   sendback=sendback)

    upgrade = lane_upgrade(change)
    if upgrade:  # 升级是确定性的，只升不降：引擎自己做，不留给某个角色碰巧想起来
        return [Job(f"{cid}:engine:lane", "engine", None, cid, root, f"通道要从 {status['lane']} 升到 {upgrade[0]}：{upgrade[1]}",
                    action="upgrade_lane")], []

    if stage == "plan" and status["origin"]["type"] == "human":
        return [], [Waiting(cid, "plan 阶段需要和提需求的人对话，不自动启动")]
    for kind in ("spec", "plan"):  # 等独立审查：启动 reviewer（每次新开会话，不接续）
        if stage == review.KINDS[kind]["stage"] and review.state(change, kind)[0] == "待审查":
            return [agent("reviewer", "审查技术方案" if kind == "plan" else f"独立审查：{review.KINDS[kind]['what']}",
                          "review" if kind == "plan" else f"review-{kind}",
                          details=review.task_lines(change, kind))], []
    if stage in GATED_STAGES:
        return _gated(change, stage, agent), []
    if stage == "maintain":
        return [], [Waiting(cid, "线上观察中，调度器定时检查（aipm monitor run 可以马上查一次）")]
    if stage != "develop":
        return [], []

    # ---- develop ----
    tasks = (change.trace or {}).get("tasks") or []
    if not tasks:
        return [agent("architect", "这是引擎自动发起的紧急修复，需要先划定范围（aipm hotfix scope）", "scope",
                      details=[f"来源：{', '.join(status['origin']['refs'])}",
                               "划定范围之后在变更的工作区里提交 changes/<变更>/trace.yaml，引擎随后建立 dev 和 test 的工作区"])], []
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
            jobs.append(Job(f"{cid}:arbiter:{c['id']}", "agent", "arbiter", cid, project.root / ARBITRATION / cid / c["id"],
                            f"仲裁测试争议 {c['id']}", [line], action="brief", task=c["id"]))
        else:
            jobs.append(agent("reviewer", f"裁决变更请求 {c['id']}", f"resolve-{c['id']}", details=[line, f"建议：{c['proposed_change']}"]))

    missing = [u.id for u in develop.change_units(change) if not develop.wt_path(change, u.id).exists()]
    if missing:
        return [Job(f"{cid}:engine:start", "engine", None, cid, root, "为各角色创建工作区", action="start")] + jobs, waiting

    per = tasks_per_session(project)
    for u in develop.change_units(change):  # 每个工作单元一个会话；单元的任务多于一个会话的上限时分几次做，每次带上还没做完的
        mine = {t["id"]: t for t in units.tasks(change.trace, u.id)}
        open_tasks = [t for t, s in status["tasks"].items() if t in mine and s["status"] in ("pending", "in_progress")]
        if not open_tasks:
            continue
        queue = units.ordered(change.trace, u.id, open_tasks)
        batch, later = queue[:per], queue[per:]
        details = [f"{t}：允许修改 {', '.join(mine[t]['scope'])}" for t in batch]
        if later:
            details.append(f"这一次只做上面 {len(batch)} 个任务（每个会话最多 {per} 个，agents.max_tasks_per_session）。"
                           f"单元 {u.id} 还有 {len(later)} 个任务（{'、'.join(later)}）留给下一次会话：做完这一批、逐个 aipm task done 之后就可以结束")
        details += _test_lines(project, u)
        details += _rework_lines(project, change, u.id, open_tasks)
        label = "" if u.id == u.role else f"（工作单元 {u.id}，{units.CLASS_TEXT[u.cls]}）"
        job = agent(u.role, f"完成任务 {', '.join(batch)}{label}", "tasks", cwd=develop.wt_path(change, u.id), details=details)
        job.key, job.unit, job.batch = f"{cid}:{u.id}:tasks", u.id, batch
        jobs.append(job)
    all_done = all(s["status"] == "done" for s in status["tasks"].values())
    if all_done and not requests and review.state(change, "code")[0] == "待审查":
        # 其余 develop 闸门都通过了，引擎请了独立的代码审查：启动 reviewer（在变更的工作区里，看得到 spec、方案、实现、测试）
        return jobs + [agent("reviewer", "独立审查：实现对照 spec 的验收标准", "review-code", details=review.task_lines(change, "code"))], waiting
    if all_done and not requests:
        jobs.append(Job(f"{cid}:engine:merge", "engine", None, cid, root, "全部任务完成：合并各角色的产出并提交出阶段", action="merge_submit"))
    return jobs, waiting


def _rereview_jobs(project: Project, change: Change, record: dict) -> list[Job]:
    """人已经签名、在等重新审查（03-workbench.md 9.4）：只启动审查者，不启动起草的角色（designer、architect）。
    审查有了结论、或者签名已经用不了（文档又变了）时，由引擎核对、处理（rereview 动作：生效或作废），不由审查者触发。
    给审查者的任务说明和平常的审查一样，不说人已经签了名：审查者照常独立地审，不受“人已经同意了”影响。"""
    from . import incident  # 避免循环导入
    status, cid, root = change.status, change.id, change.workspace
    kind = record["review"]
    current = review.fingerprint(change, kind)
    if review.state(change, kind)[0] == "待审查" and current == record["fingerprint"]:
        details = incident.evidence_lines(status) + answer_lines(status, "reviewer") + review.task_lines(change, kind)
        reason = "审查技术方案" if kind == "plan" else f"独立审查：{review.KINDS[kind]['what']}"
        return [Job(f"{cid}:reviewer:{'review' if kind == 'plan' else f'review-{kind}'}", "agent", "reviewer", cid, root, reason, details)]
    why = ("签名之后被审的内容又变了，签名要作废" if current != record["fingerprint"] else
           "重新审查有了结论：引擎核对之后，用记下的签名批准或作废它")
    return [Job(f"{cid}:engine:rereview", "engine", None, cid, root, why, action="rereview")]


def _test_lines(project: Project, unit) -> list[str]:
    """会话里怎么运行测试：项目配了快速检查命令（agents.quick_check）时，写明用它、只运行和这次改动相关的。
    全部测试是引擎在合并之后运行的（commands.test）。会话里把它再运行一遍，项目大的时候一次就是几十分钟，结果引擎还要重新核对一遍。
    范围窄，不是不运行：改动涉及的地方在会话里就能发现的错，留到合并之后才发现要多一轮返工。"""
    command = guard.quick_check(project, unit.role)
    if not command:
        return []
    mine = ("只运行你这次新写或改过的测试（你的工作区里没有实现，失败是预期的：只确认测试能被收集、失败的原因是缺实现）" if unit.verifies
            else "只运行这次改动涉及的模块现有的测试")
    return [f"运行测试用 {command} <测试文件或用例>：{mine}。不要运行全部测试：任务都完成、合并之后引擎会运行全部测试，"
            "没有通过会带着失败的原话退回给你"]


# 事故修复的发布方案（审计记录 2026-12-03：真实演练里修复的 releaser 在发布后检查里加了健康探测，方案和事故那次的不同了，
# 引擎按策略照常等人确认，一小时的修复目标就靠人什么时候看到）。这两条只在引擎为事故自动建立的修复变更里给 releaser
FIX_PLAN_SAME = ("发布方案（发布、发布后检查、回滚、演练的命令和它们直接引用的脚本）保持和出事故那次发布"
                 "（{change}）的相同，引擎才能不经人确认发布这次修复（auto_release 的条件 same_release_procedure）："
                 "照那次的方案填写，只把变更号换成这一次的，不要增删命令、不要改脚本。确实需要改时在方案的说明里写明原因；"
                 "改了，这次发布就会等人确认之后才执行")
FIX_PLAN_HEALTH = ("修复发布之后，引擎会自己运行项目的健康探测（monitoring.health.command）确认服务可用，探测正常才算修复上线。"
                   "不需要把健康探测加进发布后检查")


def _fix_release_lines(change: Change) -> list[str]:
    from . import health, policy  # 避免循环导入

    if not policy.applies(change):
        return []
    project = change.project
    responsible = ((change.status.get("incident") or {}).get("responsible") or {}).get("change")
    lines = [FIX_PLAN_SAME.format(change=responsible or "见 aipm status")] if policy.enabled(project) else []
    if health.settings(project).get("command"):
        lines.append(FIX_PLAN_HEALTH)
    return lines


STAGE_WORK = {  # plan、design、architect、deploy 这个阶段由谁干活、第一次和之后启动它时说什么
    "plan": ("planner", "根据来源信号和候选起草 intent", "根据闸门结果修改 intent"),
    "design": ("designer", "根据 intent 编写 spec", "根据闸门结果修改 spec"),
    "architect": ("architect", "编写技术方案、契约和追溯链", "根据审查意见和闸门结果修改技术方案"),
    "deploy": ("releaser", "编写发布方案和发布、回滚脚本", "根据闸门结果修改发布方案"),
}


def _gated(change: Change, stage: str, agent) -> list[Job]:
    """plan、design、architect、deploy：先跑一遍这个阶段的闸门，按归属处理（审查报告 C4），一轮之内的结果只有三种：
    - 有归人的失败：引擎暂停变更，带着原话交给人（hand_over），不启动任何角色；
    - 有归这个阶段的角色的失败（或人驳回了）：带着原话启动它，启动之前数返工次数（owners.relaunch，用完交给人）；
    - 没有失败（或只剩归人回答的待定问题）：引擎自己提交出阶段（submit），到了人工闸门就转给人。"""
    status, cid, root = change.status, change.id, change.workspace
    role, first_reason, again_reason = STAGE_WORK[stage]
    routed, results = _routed(change, stage)
    findings = [f for r in results for f in r.findings]
    if routed.human:
        listed = "；".join(f"{g} {routed.titles.get(g, '')}" for g in routed.human)
        return [Job(f"{cid}:engine:handoff", "engine", None, cid, root, f"{stage} 阶段的闸门没有通过，没有角色能修：{listed}",
                    [f"{g}：{m}" for g, ms in routed.human.items() for m in ms], action="hand_over",
                    failures=routed.human, titles=routed.titles, findings=findings, results=results)]
    mine = routed.roles().get(role) or {}
    rejections = _rejections(status, stage)
    kind = {"design": "spec", "architect": "plan"}.get(stage)
    if routed.review and not mine and not rejections and kind:
        # 只差独立审查（没审、内容变了、审查者漏了条目）：引擎请 reviewer 审，不再启动作者
        return [Job(f"{cid}:engine:review-{kind}", "engine", None, cid, root, f"{stage} 阶段只差独立审查：请 reviewer 审查{review.KINDS[kind]['what']}",
                    [f"{g}：{m}" for g, ms in routed.review.items() for m in ms], action="request_review", task=kind, findings=findings,
                    results=results)]
    details = rejections + routed.lines(f"role:{role}") + [f"归人回答，提交时会转给人：{line}" for line in routed.lines("approval")]
    if stage == "architect":  # 不满足的条目由 A4 带着原话交给 architect（routed.lines）；未解决的阻断意见单独列在最前面
        state_, blockers = _review_state(change)
        details = ([f"未解决的阻断意见：{b}（改完用 aipm review respond 逐条回应）" for b in blockers]
                   + [d for d in details if "未解决的阻断意见 R-" not in d])
        reason = again_reason if state_ == "已完成" else first_reason
    else:
        reason = again_reason if (status.get("rework") or {}).get(role) else first_reason
    if stage == "architect":  # 会话的工作区里不一定有 aipm.yaml（没提交到主干、被隔离挡住），直接告诉它，不让它猜
        config = change.project.config
        details.append("各角色的可写范围（任务的文件范围要在里面，闸门 A3）：" + "；".join(
            f"{r}：{'、'.join(permissions.role_writes(config, r)) or '无'}" for r in units.TASK_ROLES))
    if stage == "deploy":
        details = _fix_release_lines(change) + details
    if mine or rejections:
        job = agent(role, reason, "plan" if stage == "deploy" else "draft", details=details, sendback=mine or None)
        job.findings = findings
        return [job]
    why = "只剩归人回答的待定问题，引擎提交，转给人" if routed.approval else "这个阶段的闸门都通过了，引擎提交出阶段"
    return [Job(f"{cid}:engine:submit", "engine", None, cid, root, why, action="submit", findings=findings)]


def plan(project: Project, only_change: str | None = None, only_role: str | None = None) -> tuple[list[Job], list[Waiting]]:
    jobs: list[Job] = []
    waiting: list[Waiting] = []
    for change_id in project.change_ids():
        if only_change in (None, change_id):
            j, w = plan_change(project, project.change(change_id))
            jobs, waiting = jobs + j, waiting + w
    # 事故和提醒是给人看的，不交给 triager 整理成候选
    everything = maintain.signals(project)
    fresh = [s for s in everything if s["status"] == "new" and s["type"] not in ("incident", "reminder")]
    asked = [s for s in everything if (s.get("question") or {}).get("role") == "triager" and not s["question"].get("answer")]
    if asked and only_change is None:  # triager 上报的问题还没回答：不再启动它（审查报告 C5）
        waiting += [Waiting(None, f"等人回答 triager 上报的问题 {s['id']}：{s['question']['text'][:200]}"
                                  f"（aipm answer {s['id']} --text \"<回答>\"）") for s in asked]
    elif fresh and only_change is None:
        answered = [f"人对你上报的问题 {s['id']} 的回答（你问的：{s['question']['text'][:500]}）——{s['question']['answer']['by']} 答："
                    f"{s['question']['answer']['text'][:2000]}" for s in everything
                    if (s.get("question") or {}).get("role") == "triager" and s["question"].get("answer")
                    and not s["question"]["answer"].get("delivered")]
        jobs.append(Job("project:triager:signals", "agent", "triager", None, project.root, "整理未处理的信号",
                        [f"{s['id']}（{s['type']}）：{s['summary']}" for s in fresh] + answered))
    if only_change is None:
        from . import onboard  # 避免循环导入
        jobs += candidate_doc_jobs(project) + onboard.jobs(project)
    # 人主动暂缓的变更：它的提醒（和暂缓之前那条暂停的信号）暂缓期间不列，恢复之后照旧（03-workbench.md 9.2）
    quiet, held = handoff.hidden_while_suspended({cid: project.change(cid).status for cid in project.change_ids()})
    for s in (s for s in everything if s["status"] == "new" and s["type"] == "incident" and s["id"] not in held):
        waiting.append(Waiting(s["change"], f"事故信号 {s['id']} 未处理，等人：引擎没有自动修复它（原因见 aipm health report）。"
                                            "先回滚，回滚解决不了再开 hotfix"))
    for s in (s for s in everything if s["status"] == "new" and s["type"] == "reminder"
              and s["id"] not in held and s.get("change") not in quiet):
        waiting.append(Waiting(s["change"], f"提醒 {s['id']}：{s['summary']}（处理后用 aipm signal dismiss 关闭）"))
    if only_role:
        jobs = [j for j in jobs if j.role == only_role]
    return jobs, waiting


# ---------- 启动 ----------

def candidate_doc_jobs(project: Project) -> list[Job]:
    """待处理、需求文档还没起草好的候选：各启动一个 planner 起草（02-engine.md 第 28 节）。没有 doc 的旧候选按还没开始。
    起草失败（连续没有进展）的也列出：调度器按无进展次数把它放进等待，人 aipm dispatch --retry 之后再启动。"""
    from . import discuss, reqdoc  # 避免循环导入
    jobs = []
    for c in maintain.pending(project):
        meta = reqdoc.doc_meta(c)
        if meta["state"] not in ("not_started", "drafting", "failed"):
            continue
        if discuss.active(project, c["id"]):  # 人在讨论这条候选的需求文档：起草目录归讨论用（第 30 节）
            continue
        details = [f"候选 {c['id']}《{c['title']}》，triager 建议的通道 {c['suggested_lane']}",
                   f"问题：{c['problem']}", f"提议：{c['proposal']}",
                   *[f"来源信号 {s['signal']}（{s['type']}）：{s['summary']}" for s in c.get("sources") or []]]
        if c["related"].get("changes"):
            details.append(f"相关的变更：{'、'.join(c['related']['changes'])}（aipm status --change <变更> 查看）")
        if c["related"].get("candidates"):
            details.append(f"合并进来的候选：{'、'.join(c['related']['candidates'])}")
        if c["related"].get("previously_rejected"):
            details.append(f"相似的候选曾被否决：{'、'.join(c['related']['previously_rejected'])}（aipm candidate show <候选> 看否决理由）")
        if meta.get("reason") and meta["state"] == "drafting":
            details.append(f"这次起草的原因：{meta['reason']}")
        if meta.get("by") == "engine":
            details.append("起草的目录里已经有一份引擎放的初稿（hotfix 的复盘）：在它的基础上补全")
        details.append(f"在起草的目录（工作目录）里写 intent.md 和 trace.yaml（只写 success_criteria），写好后运行 "
                       f"aipm candidate draft {c['id']} --lane <minor|feature|critical> --reason \"<为什么是这个通道>\" 交给引擎；"
                       "minor 用简版模板（templates/intent-lite.md），换通道时照着 templates/ 里对应的模板改")
        jobs.append(Job(f"project:planner:{c['id']}", "agent", "planner", None, project.root / CANDIDATE_WORK / c["id"],
                        f"起草候选 {c['id']} 的需求文档", details, action="candidate_doc", candidate=c["id"]))
    return jobs


def settings(project: Project) -> dict:
    return project.config.get("agents") or {}


def _state_file(project: Project) -> Path:
    return project.state_root / "agents" / "state.json"


def load_state(project: Project) -> dict:
    path = _state_file(project)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def save_state(project: Project, state: dict) -> None:
    write_text(_state_file(project), json.dumps(state, ensure_ascii=False, indent=2))


FRESH_TEXT = {  # 会话新开的原因（02-engine.md 11.2）。接续时没有原因
    "not_resumable": "角色不在 agents.resume_roles 里（或是 reviewer，每次新开）",
    "first": "这件事第一次启动",
    "unsaved": "上一次会话失败、超时或没有留下会话",
    "batch": "换了一批任务",
    "disabled": "agents.resume_within_minutes 是 0，从不接续",
    "expired": "距上一次会话结束已超过缓存保留时长（agents.resume_within_minutes），或记录里没有结束时间",
    "regress": "退回了更早的阶段",
    "resume": "交给人的暂停之后恢复",
    "suspended": "人主动暂缓之后恢复",
}
RESUME_WITHIN_DEFAULT = 5  # 分钟。提示缓存的保留时长，起步值，实际值待实测（03-workbench.md 第 11 节）


def _mark_fresh(state: dict, change_id: str, why: str) -> None:
    """这个变更之后启动的会话都新开：记下原因和时间。启动时据此写明新开的原因；
    在这之前开始、之后才结束的会话（暂缓时还在收尾的）不留下会话编号（record）。"""
    state.setdefault("_fresh", {})[change_id] = {"why": why, "at": now()}


def forget_sessions(project: Project, change_id: str, why: str) -> None:
    """只去掉这个变更记下的会话编号：之后各角色新开会话。无进展次数、费用、额度都不动。
    用在人主动暂缓之后恢复（why: suspended）和退回更早的阶段（why: regress）。"""
    with maintain.project_lock(project):
        state = load_state(project)
        for key, entry in state.items():
            if key.startswith(change_id + ":") and isinstance(entry, dict):
                entry.pop("session", None)
                entry.pop("session_cost_usd", None)
                entry.pop("ended_at", None)
        _mark_fresh(state, change_id, why)
        save_state(project, state)


def forget(project: Project, change_id: str, why: str = "resume") -> None:
    """人解除交给人的暂停后（aipm resume、上报的问题回答完）：这个变更的无进展计数、记下的会话、费用都从头算。
    每件事上一次的运行时间（last）留着，只用来写明下一次会话新开的原因。"""
    with maintain.project_lock(project):
        old = load_state(project)
        state = {k: v for k, v in old.items() if not k.startswith(change_id + ":")}
        for key, entry in old.items():
            if key.startswith(change_id + ":") and isinstance(entry, dict) and entry.get("last"):
                state[key] = {"last": entry["last"]}
        state.setdefault("_cost", {}).pop(change_id, None)  # 人同意继续，费用也从头算
        state.setdefault("_unmetered", {}).pop(change_id, None)
        state.setdefault("_quota_used", {}).pop(change_id, None)
        _mark_fresh(state, change_id, why)
        save_state(project, state)


def resume_window(conf: dict) -> float:
    """同阶段内接续上一次会话的最长间隔（分钟）：agents.resume_within_minutes。不写用起步值 5；0 表示从不接续；
    写错了（不是数、负数）按 0 处理：新开总是对的，接续只是省钱。"""
    value = conf.get("resume_within_minutes", RESUME_WITHIN_DEFAULT)
    if value is None:
        return float(RESUME_WITHIN_DEFAULT)
    try:
        minutes = float(value)
    except (TypeError, ValueError):
        return 0.0
    return minutes if minutes > 0 and math.isfinite(minutes) else 0.0


def _seconds_between(earlier: str, later: str) -> float | None:
    try:
        return (maintain.parse_time(later) - maintain.parse_time(earlier)).total_seconds()
    except (TypeError, ValueError):
        return None


def resume_decision(conf: dict, state: dict, job: Job, at: str) -> tuple[str | None, str | None]:
    """这一次接着上一次的会话，还是新开。返回（要接续的会话编号，新开的原因）：接续时原因是 None，新开时编号是 None。

    原则（03-workbench.md 9.5）：接续只为省 token。缓存过期之后接续要把整段旧对话按全价重发，比新开更贵，
    旧对话里还带着过时的文件内容，所以超过缓存保留时长就新开；退回、恢复之后新开；失败或超时的会话不接续。"""
    if job.role not in (conf.get("resume_roles") or []) or job.role == "reviewer":
        return None, "not_resumable"
    last = state.get(job.key) or {}
    fresh = (state.get("_fresh") or {}).get(job.change_id or "project")
    ran = (last.get("last") or {}).get("started_at")
    if fresh and ran and ran <= fresh["at"]:  # 上一次运行在退回、恢复之前（同一秒的也算，新开总是对的）：会话编号已经去掉了，写明为什么
        return None, fresh["why"]
    if not ran:
        return None, "first"
    if not last.get("session"):
        return None, "unsaved"
    if last.get("batch", []) != job.batch:  # 分批做的单元：换了一批任务就新开，接续会把上一批的内容带进来
        return None, "batch"
    window = resume_window(conf)
    if window <= 0:
        return None, "disabled"
    gap = _seconds_between(last.get("ended_at") or "", at)
    if gap is None or gap > window * 60:  # 没有结束时间的旧记录按超过了处理
        return None, "expired"
    return last["session"], None


def running_sessions(project: Project, change_id: str) -> list[dict]:
    """这个变更现在还在运行的会话（本机）：launch 在会话运行期间对 .aipm/agents/locks/<件事>.lock 加着锁，
    这里试一下锁就知道。和调度锁一样只看本机，锁随进程结束自动释放。暂缓之后据此显示“收尾中”。"""
    lock_dir = project.root / LOCAL_DIR / "locks"
    if not lock_dir.is_dir():
        return []
    out = []
    for path in sorted(lock_dir.glob(f"{change_id}_*.lock")):
        with path.open("a+", encoding="utf-8") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                f.seek(0)
                try:
                    info = json.loads(f.read() or "{}")
                except ValueError:
                    info = {}
                key = info.get("key") or path.stem
                out.append({"key": key, "role": info.get("role"), "unit": info.get("unit"),
                            "started_at": info.get("started_at"), "pid": info.get("pid")})
                continue
            fcntl.flock(f, fcntl.LOCK_UN)
    return out


def prompt_for(project: Project, job: Job, resumed: bool = False) -> str:
    """角色的提示词加上这一次的任务说明。项目的 prompts/ 优先，没有就用引擎自带的；surveyor 只用引擎自带的：它交的东西的格式跟着引擎走。

    resumed：接着这个角色上一次的会话继续。提示词和读过的文件已经在会话里，只发这一次的任务。"""
    local = project.root / "prompts" / f"{job.role}.md"
    # 按工作单元的名字单独写的提示词（prompts/units/<单元>.md）优先，其次按角色（单元的种类），最后是引擎自带的
    special = project.root / "prompts" / "units" / f"{job.unit}.md" if job.unit and job.unit != job.role else None
    base = special if special and special.is_file() else local if local.is_file() and job.role != permissions.SURVEYOR \
        else resource_root() / "templates" / "prompts" / f"{job.role}.md"
    if not base.is_file():
        raise AipmError(f"没有角色 {job.role} 的提示词（{local}）。")
    lines = [base.read_text(encoding="utf-8").rstrip(), "", "## 这一次的任务", ""]
    if resumed:
        lines = ["接着你上一次的会话继续，角色和规则不变。你之前读过的文件可能已被别的角色修改，用到时重新读。", "", "## 这一次的任务", ""]
    if job.change_id:
        status = project.change(job.change_id).status
        lines.append(f"变更：{job.change_id}《{status['title']}》，通道 {status['lane']}，阶段 {status['stage']}。")
        if job.unit:
            u = units.unit(project.change(job.change_id).trace, job.unit)
            kind = units.CLASS_TEXT[u.cls] if u else ""
            lines.append(f"你是工作单元 {job.unit}（角色 {job.role}，{kind}）：只做这个单元的任务、只写它的任务范围，提交信息带任务 ID；"
                         "别的单元的任务、文件和分支都不归你。")
    lines += [f"要做的事：{job.reason}。", ""]
    if job.details:
        lines += ["相关信息：", *[f"- {d}" for d in job.details], ""]
    lines.append(f"工作目录：{job.cwd}")
    return "\n".join(lines) + "\n"


def fingerprint(project: Project, job: Job) -> str:
    """这件事相关的仓库内容的指纹。会话前后指纹不变，说明这次会话没有任何进展。"""
    digest = hashlib.sha256()
    state = project.state_root
    roots, places = [state / "signals", state / "candidates"], {job.cwd}
    if job.candidate:  # 起草候选的需求文档：进展是这个候选和它存下的文档变了（别的候选、主检出的变化不算）
        roots, places = [state / "candidates" / job.candidate], set()
        own = state / "candidates" / f"{job.candidate}.yaml"
        digest.update(own.read_bytes() if own.is_file() else b"")
    if job.action == "onboard":  # 项目初始化：进展就是交了 proposal.json
        own, roots, places = job.cwd / "proposal.json", [], set()
        digest.update(own.read_bytes() if own.is_file() else b"")
    if job.change_id:
        ws = project.change(job.change_id).workspace
        roots += [ws / "contracts", ws / "scripts", ws / "changes" / job.change_id, state / "changes" / job.change_id]
        places.add(ws)
    # 同一个变更的几个工作单元并行工作时共用一份 status.yaml：别的单元把自己的任务标成完成，不能算这个单元的进展。
    # 否则一个什么都没做的会话，只要和它并行的会话有进展，就一直被记成“有进展”，轮不到交给人（结果还取决于谁先结束）
    own_status = state / "changes" / job.change_id / "status.yaml" if job.change_id and job.unit else None
    for base in roots:
        for path in sorted(p for p in base.rglob("*") if p.is_file()) if base.is_dir() else []:
            body = _own_view(project, job, path) if path == own_status else path.read_bytes()
            digest.update(path.as_posix().encode() + b"\0" + body + b"\0")
    outbox = job.cwd / OUTBOX
    if outbox.is_file():
        digest.update(outbox.read_bytes())
    for where in places:
        if where.is_dir():
            digest.update((git(where, "rev-parse", "HEAD") or "").encode() + b"\0")
            digest.update((git(where, "status", "--porcelain") or "").encode() + b"\0")
    return digest.hexdigest()


def _own_view(project: Project, job: Job, path: Path) -> bytes:
    """status.yaml 里和这个工作单元有关的部分：去掉别的单元的任务状态。读不了时按原样（宁可多算一次进展，不让指纹出错）。"""
    try:
        change = project.change(job.change_id)
        status = load_yaml(path)
        mine = {t["id"] for t in units.tasks(change.trace, job.unit)}
        if not isinstance(status, dict) or not isinstance(status.get("tasks"), dict):
            return path.read_bytes()
        view = {**status, "tasks": {k: v for k, v in status["tasks"].items() if k in mine}}
        view.pop("updated_at", None)  # 每次保存都变：别的单元一保存它就变了
        return json.dumps(view, ensure_ascii=False, sort_keys=True, default=str).encode()
    except Exception:  # noqa: BLE001
        return path.read_bytes()


# 会话的环境变量只给白名单里的：调度器所在的环境里可能有密钥、云厂商和 CI 的凭据、SSH agent 的套接字
SESSION_ENV = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LANGUAGE", "TERM", "TZ", "__CF_USER_TEXT_ENCODING",
               "CLAUDE_CONFIG_DIR")
NOT_FOR_SESSIONS = ("AIPM_TASK", "AIPM_CHANGE", "AIPM_UNIT", "AIPM_CANDIDATE", "AIPM_SIGNING_KEY", "AIPM_BRIDGE_KEY", "AIPM_WORK_ROOT",
                    "AIPM_CLAUDE_SETTINGS", "AIPM_DISCUSSION", "AIPM_DRAFT")


def session_env(project: Project) -> dict:
    """引擎自己的 AIPM_*（审批用的密钥、桥接密钥除外）、运行所必需的几个，加上项目在 agents.env 里列出的（名字，或以 * 结尾的前缀）。
    代码托管平台的令牌（forge.env 列出的）不给，agents.env 里列了也不给（第 21 节）。"""
    from . import forge  # 避免循环导入

    listed = [str(x) for x in (settings(project).get("env") or [])]
    secret = forge.secret_env(project)

    def wanted(name: str) -> bool:
        if name in NOT_FOR_SESSIONS or name in secret:
            return False
        if name in SESSION_ENV or name.startswith(("LC_", "AIPM_")):
            return True
        return any(name == x or (x.endswith("*") and name.startswith(x[:-1])) for x in listed)

    return {k: v for k, v in os.environ.items() if wanted(k)}


def guard_command(project: Project) -> str:
    """hook 里运行引擎用的命令。用绝对路径：会话改不了它找到的是哪个 aipm。"""
    configured = settings(project).get("aipm")
    if configured:
        return str(configured)
    found = shutil.which("aipm")
    return shlex.quote(found) if found else f"{shlex.quote(sys.executable)} -m aipm"


def claude_settings(project: Project, replace_sandbox: bool = False) -> Path:
    """给 Claude Code 会话的设置文件（--settings "$AIPM_CLAUDE_SETTINGS"）：引擎的三个 hook，加上 agents.claude_settings 里项目自己的设置。

    每次启动会话时从主检出的配置重新生成，放在主检出的 .aipm/agents/ 下，会话写不到。工作区里那份 .claude/settings.json
    会话也写不了（写入守卫），启动命令再用 --setting-sources user 不加载它，hook 就不会被会话自己改掉或绕开。

    replace_sandbox：这次会话在引擎的操作系统级隔离里，而且人在 aipm.yaml 写了 isolation.session.replace_claude_sandbox: true。
    这时关掉 Claude Code 自己的命令沙箱（沙箱里套不了第二层，开着的话每条 Bash 命令都起不来），由引擎的隔离代替。"""
    aipm = guard_command(project)
    # Claude Code 只把退出码 2 当作拒绝，别的非零退出码照样放行。守卫自己起不来（找不到 aipm、Python 出错）时也要拒绝
    hook = lambda kind: [{"type": "command", "command": f"{aipm} guard {kind} || exit 2"}]
    hooks = {"PreToolUse": [{"matcher": "Bash", "hooks": hook("bash")},
                            {"matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": hook("write")},
                            {"matcher": "Read|Glob|Grep|LS|NotebookRead", "hooks": hook("read")}]}
    extra = dict(settings(project).get("claude_settings") or {})
    for event, entries in (extra.pop("hooks", None) or {}).items():
        hooks.setdefault(event, []).extend(entries or [])
    if replace_sandbox:
        extra["sandbox"] = {**(extra["sandbox"] if isinstance(extra.get("sandbox"), dict) else {}), "enabled": False}
    path = project.root / LOCAL_DIR / "claude-settings.json"
    write_text(path, json.dumps({**extra, "hooks": hooks, "disableAllHooks": False}, ensure_ascii=False, indent=2))
    return path


def launch(project: Project, job: Job) -> dict:
    """启动一个 agent 会话并等它结束。同一件事已经有会话在跑时跳过。"""
    conf = settings(project)
    command = conf.get("command")
    if not command:
        raise AipmError("aipm.yaml 没有配置 agents.command（用来启动 agent 会话的命令）。")
    base = project.root / LOCAL_DIR
    slug = job.key.replace(":", "_")
    for d in ("locks", "prompts", "logs"):
        (base / d).mkdir(parents=True, exist_ok=True)
    with (base / "locks" / f"{slug}.lock").open("a+", encoding="utf-8") as lock:  # 不用 w：没拿到锁时不能清掉正在运行的那一个写的内容
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"key": job.key, "skipped": "已有会话在处理这件事"}
        lock.seek(0)
        lock.truncate()
        lock.write(json.dumps({"key": job.key, "role": job.role, "unit": job.unit, "started_at": now(), "pid": os.getpid()},
                              ensure_ascii=False))
        lock.flush()  # running_sessions 读它：暂缓之后显示还有哪些会话在收尾
        from . import discuss  # 避免循环导入
        talking = discuss.active(project, job.change_id or job.candidate)
        if talking:  # 先拿会话的锁再看讨论的标记（讨论那边先拿标记再看会话的锁）：两边总有一边看得到另一边（第 30 节）
            return {"key": job.key, "skipped": f"人在讨论 {job.change_id or job.candidate}（{talking.get('role') or '角色'}），讨论结束后再启动"}
        if job.action == "brief":  # 仲裁：先准备只含规格和测试的材料目录
            crs.brief(project.change(job.change_id), job.task)
        if job.action == "candidate_doc":  # 起草候选的需求文档：准备起草的目录（已有的、存下的文档或模板）
            from . import reqdoc  # 避免循环导入
            reqdoc.prepare_work_dir(project, job.candidate)
        # 配置了接续的角色：同一件事再次启动时接着上一次的会话，不用重新读一遍上游文档。接续只为省 token：
        # 缓存过期了、退回或恢复了、上一次失败了就新开（resume_decision）。reviewer 每次新开（配置里列了也不接续）
        resumable = job.role in (conf.get("resume_roles") or []) and job.role != "reviewer"
        last = load_state(project).get(job.key) or {}
        previous, fresh_reason = resume_decision(conf, load_state(project), job, now())
        billed = last.get("session_cost_usd") if previous else None  # 这个会话到上次为止的累计费用
        session = previous or str(uuid.uuid4())
        session_args = "--no-session-persistence" if not resumable else f"--resume {session}" if previous else f"--session-id {session}"
        prompt = prompt_for(project, job, resumed=bool(previous))
        prompt_file = base / "prompts" / f"{slug}.md"
        prompt_file.write_text(prompt, encoding="utf-8")
        env = session_env(project)
        # 操作系统级的隔离（第 26 节）：required 而用不上时不启动；隔离时会话里的 aipm 经代理执行
        plan = isolation.plan(project, "session")
        replace = plan.isolated and bool(plan.conf.get("session_replace_sandbox"))
        env.update(AIPM_ROLE=job.role, AIPM_STATE_ROOT=str(project.root), AIPM_PROMPT_FILE=str(prompt_file), AIPM_PROMPT=prompt,
                   AIPM_WORK_ROOT=str(job.cwd), AIPM_CLAUDE_SETTINGS=str(claude_settings(project, replace)))
        if job.unit:  # develop 的会话属于哪个工作单元：守卫、任务状态、待办箱按它判定只能做自己单元的事
            env["AIPM_UNIT"] = job.unit
        env["AIPM_SESSION_ARGS"] = session_args
        model, effort = model_for(project, job), str(unit_setting(conf, "efforts", job, ""))
        env.update(AIPM_MODEL=model, AIPM_EFFORT=effort)
        if job.change_id:
            env["AIPM_CHANGE"] = job.change_id
        if job.candidate:  # 守卫、待办箱、aipm candidate draft 按它判定只能写这一个候选的文档
            env["AIPM_CANDIDATE"] = job.candidate
        if plan.status == "refused":
            return {"key": job.key, "skipped": plan.label(), "isolation": "refused"}
        session_box = _isolate(project, job, plan, env, prompt_file) if plan.isolated else None
        if session_box is not None:
            command = session_box["command"]
        minutes = conf.get("max_minutes", 30)
        before = fingerprint(project, job)
        started, clock = now(), time.time()
        status = project.change(job.change_id).status if job.change_id else {}
        arrivals: list[tuple[str, str]] = []  # 输出的每一行和它到达的时间：缓存的埋点要每次请求的时间（03-workbench.md 9.7）
        try:  # 会话在自己的进程组里：超时时连同它启动的命令一起结束，正常结束后留下的后台进程也结束掉
            r = proc.stream(command, cwd=job.cwd, env=env, timeout=minutes * 60,
                            on_line=lambda line: arrivals.append((cachecost.stamp(time.time()), line)))
            code, output = r["exit"], r["stdout"] + r["stderr"]
            if r["timed_out"]:
                output += f"\n会话超过 {minutes} 分钟，已终止（连同它启动的进程）。"
        finally:
            if session_box is not None:  # 停下代理，把会话提交的对象核对后并进共享的对象库
                session_box["broker"].stop()
                shutil.rmtree(session_box["control"], ignore_errors=True)
        rejected = session_box["broker"].rejected if session_box is not None else []
        stale = isolation.clear_stale_lock(session_box["rules"].shared_lock) if session_box is not None else ""
        if session_box is not None:
            shutil.rmtree(session_box["scratch"], ignore_errors=True)
        if rejected:
            output += "\n[隔离：会话写下的这些 git 对象哈希对不上，没有并进共享的对象库：" + "；".join(rejected[:10]) + "]\n"
        if stale:
            output += f"\n[隔离：{stale}]\n"
        log = base / "logs" / f"{slug}-{started.replace(':', '')}.log"
        output = output if isinstance(output, str) else str(output)
        usage = read_usage(project, output)  # 用量的格式可以换（审查报告 G8）：读不出来时如实标明，不当成 0
        text = (usage.pop("text", None) or output) + (usage.pop("summary", None) or "")
        reported = usage.get("cost_usd")
        cost = own_cost(reported, billed)
        if cost != reported:
            text += f"[接续的会话：上面的费用是整个会话的累计，本次 {cost:.4f} 美元]\n"
        unread = usage.get("unreadable")
        if unread:
            text += f"\n[用量读不出：{unread}。按 {usage['assumed_usd']:g} 美元计入这个变更的费用上限]\n"
        unstarted = never_ran(code, usage, text)
        if unstarted:
            text += "\n[会话没有启动起来：失败了，而且模型一个 token 都没有用。不算这个角色没有进展，也不算一次返工]\n"
        log.write_text(text, encoding="utf-8")
        progressed = fingerprint(project, job) != before
        ended = now()
        cache = cachecost.session_cache(arrivals, cachecost.configured_ttl(command, env))
    return {"key": job.key, "role": job.role, "unit": job.unit, "batch": job.batch, "change_id": job.change_id,
            "candidate": job.candidate, "exit": code, "timed_out": code is None,
            "ok": code == 0 and not usage.get("is_error"), "progressed": progressed, "log": str(log), "started_at": started,
            "ended_at": ended, "not_started": unstarted,
            "cost_usd": cost, "tokens": usage.get("tokens"), "turns": usage.get("turns"), "model": usage.get("model"),
            "session": session if resumable else None, "resumed": bool(previous), "fresh_reason": fresh_reason,
            "quota": usage.get("quota"),
            "session_cost_usd": (billed if reported is None else reported) if resumable else None,
            "usage": "unreadable" if unread else "read", "usage_problem": unread,
            "cost_assumed_usd": usage.get("assumed_usd") if unread else None,
            "guarded": protections(project)["hooked"], "isolation": plan.status,
            "model_configured": model, "effort": effort, "seconds": round(time.time() - clock),
            "lane": status.get("lane"), "stage": status.get("stage"), "cache": cache}


NOT_STARTED_LIMIT = 2  # 同一件事连续几次没有启动起来就提醒人


def never_ran(code: int | None, usage: dict, text: str) -> str | None:
    """会话失败了，而且模型一个 token 都没有用：会话没有启动起来（登录失效、连不上模型接口、额度用完、模型的名字不对……）。
    返回会话自己的话，给人看。这不是角色的活没做好：带着同样的任务再启动它只会原样再失败一次，记成“没有进展”还会把账算到角色头上。

    只按用量判定，不认哪一家命令行的报错文字。超时的、读不出用量的不判定：不知道模型运行了没有。"""
    if code is None or usage.get("unreadable") or (code == 0 and not usage.get("is_error")):
        return None
    tokens = usage.get("tokens")
    if not isinstance(tokens, dict) or not tokens or any(tokens.values()):
        return None
    said = next((line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith(("{", "["))), "")
    return said[:500] or f"退出码 {code}，没有别的输出"


def startup_check(project: Project, outcomes: list[tuple[Job, dict]]) -> dict | None:
    """一轮会话之后：有没有没启动起来的（never_ran）。outcomes 是这一轮真的启动了的会话（Job，结果）。

    同一件事连续 NOT_STARTED_LIMIT 次没有启动起来：提醒人一次。是项目级的提醒，不暂停变更：问题不在变更里，原因消除后
    调度器照常启动它们，不用人逐个解除暂停。之后有一轮会话都启动起来了，引擎自己关掉这条提醒。
    返回还没消除的情况（jobs、signal；raised：这一轮刚提醒的信号），没有就返回 None。"""
    failed = [(j, r) for j, r in outcomes if r.get("not_started")]
    ran = [j for j, r in outcomes if not r.get("not_started")]
    closing = None
    with maintain.project_lock(project):
        state = load_state(project)
        trouble = state.get("_not_started") or {"jobs": {}, "signal": None}
        for j in ran:
            trouble["jobs"].pop(j.key, None)
        if ran and not failed:  # 这一轮都启动起来了：别的记录（例如已经取消的变更留下的）也不再作数
            trouble["jobs"] = {}
        for j, r in failed:
            entry = trouble["jobs"].setdefault(j.key, {"count": 0})
            entry.update(count=entry["count"] + 1, why=r["not_started"], log=r.get("log"), at=now())
        if trouble["jobs"]:
            state["_not_started"] = trouble
        else:
            closing = trouble.get("signal")
            state.pop("_not_started", None)
        save_state(project, state)
    if closing:
        _close_reminder(project, closing, "会话又能启动了")
    if not trouble["jobs"]:
        return None
    due = {k: e for k, e in trouble["jobs"].items() if e["count"] >= NOT_STARTED_LIMIT}
    if due and not trouble.get("signal"):
        first = next(iter(due.values()))
        why = f"会话启动不了：{first['why']}"
        sig = maintain.ingest(project, type="reminder", source="engine", change=None, severity="high",
                              summary=(f"{why}。连续 {first['count']} 次失败，模型一个 token 都没有用：不是哪个角色的活没做好，"
                                       f"没有算进它们的无进展和返工次数。受影响：{'、'.join(sorted(due))}。日志 {first.get('log')}。"
                                       "原因消除后 aipm dispatch 照常启动它们，这条提醒由引擎自己关闭")[:1500])
        log_event(project, "pause", why=why)
        with maintain.project_lock(project):
            state = load_state(project)
            state.setdefault("_not_started", trouble)["signal"] = sig["id"]
            save_state(project, state)
        trouble["signal"] = trouble["raised"] = sig["id"]
    return trouble


def _close_reminder(project: Project, signal_id: str, reason: str) -> None:
    """引擎关掉自己发的提醒（人已经处理掉的不动）。"""
    with maintain.project_lock(project):
        try:
            s = maintain.signal(project, signal_id)
        except AipmError:
            return
        if s["status"] == "new":
            s.update(status="dismissed", dismissed={"by": "engine", "at": now(), "reason": reason})
            maintain._save(project, "signal", s)


def _isolate(project: Project, job: Job, plan, env: dict, prompt_file: Path, command: str | None = None) -> dict:
    """把这次会话放进隔离：规则、代理、会话自己的 git 对象目录。改 env，返回包装好的命令和要收拾的东西。
    command：要包装的启动命令，不给时是 agents.command（讨论用自己的命令，第 30 节）。"""
    from . import broker  # 避免循环导入

    scratch, control = Path(isolation.run_dir(project)), isolation.control_dir()
    isolation.private_tmp(scratch)
    rules = isolation.rules_for(project, "session", Path(job.cwd), scratch, change=None,
                                readable=[prompt_file, Path(env["AIPM_CLAUDE_SETTINGS"])], conf=plan.conf)
    objects = Path(rules.env["GIT_OBJECT_DIRECTORY"]) if rules.env.get("GIT_OBJECT_DIRECTORY") else None
    if objects is not None:
        objects.mkdir(parents=True, exist_ok=True)
    identity = {k: env.get(k) for k in ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_UNIT", "AIPM_CANDIDATE", "AIPM_DRAFT", "AIPM_DISCUSSION",
                                        "AIPM_STATE_ROOT", "AIPM_WORK_ROOT")}
    proxy = broker.Broker(project, identity, Path(job.cwd), scratch, objects).start()
    env.update(rules.env)
    env.update(proxy.env())
    command = plan.runner.wrap(rules, command or settings(project)["command"], control, plan.conf.get("session_wrapper") or "")
    return {"command": command, "broker": proxy, "scratch": scratch, "control": control, "rules": rules}


def model_for(project: Project, job: Job) -> str:
    """这次会话用哪个模型：agents.models 里单独列出的角色用列出的；否则看变更的通道（agents.lane_models）；都没有就用默认的。

    一个变更全程用同一种模型，会话之间才能共用缓存。通道被升级后，之后的会话自动用新通道的模型。"""
    conf = settings(project)
    table = conf.get("models") or {}
    if job.unit and f"unit:{job.unit}" in table:  # 按工作单元的名字单独配置的
        return str(table[f"unit:{job.unit}"])
    if job.role in table:
        return str(table[job.role])
    lane = project.change(job.change_id).status["lane"] if job.change_id else None
    return str((conf.get("lane_models") or {}).get(lane) or table.get("default", ""))


def role_setting(conf: dict, key: str, role: str | None, fallback):
    """按角色取配置：agents.<key>.<role>，没有就取 agents.<key>.default。"""
    table = conf.get(key) or {}
    return table.get(role, table.get("default", fallback))


def unit_setting(conf: dict, key: str, job: Job, fallback):
    """develop 的会话先看按工作单元的名字配置的（agents.<key>."unit:<单元>"），再按角色（单元的种类）。"""
    table = conf.get(key) or {}
    if job.unit and f"unit:{job.unit}" in table:
        return table[f"unit:{job.unit}"]
    return role_setting(conf, key, job.role, fallback)


def own_cost(reported: float | None, billed: float | None) -> float | None:
    """这一次运行花的钱。reported 是会话报告的费用，billed 是接续的会话到上次为止的累计费用。

    Claude Code 2.1.277 起，接续的会话报告整个会话的累计费用，要减掉上次的。更早的版本只报本次的；
    报告值比上次的累计还小时按这种情况处理。token 用量和轮数一直是本次的，不用换算。"""
    if reported is None or billed is None or reported < billed:
        return reported
    return round(reported - billed, 6)


def parse_usage(output: str) -> dict:
    """从会话的 JSON 输出里取费用、token 用量和订阅额度的占用。不是 JSON 就什么也不取。

    两种输出格式都认：只有一条结果的（--output-format json），和逐行事件的（stream-json）。
    额度事件只在逐行事件的格式里有。"""
    data, quota = None, {}
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if "total_cost_usd" in d:
            data = d
        elif d.get("type") == "rate_limit_event":
            quota.update(_quota_windows(d.get("rate_limit_info") or d))
    if data is None:
        return {}
    u = data.get("usage") or {}
    tokens = {"input": u.get("input_tokens") or 0, "cache_write": u.get("cache_creation_input_tokens") or 0,
              "cache_read": u.get("cache_read_input_tokens") or 0, "output": u.get("output_tokens") or 0}
    models = list(data.get("modelUsage") or {})
    return {"cost_usd": data.get("total_cost_usd"), "tokens": tokens, "turns": data.get("num_turns"),
            "model": models[0] if models else None, "is_error": bool(data.get("is_error")), "quota": quota or None,
            "text": f"{data.get('result') or ''}\n\n[费用 {data.get('total_cost_usd')} 美元，{data.get('num_turns')} 轮，token {tokens}]\n"}


# ---------- 用量的格式（审查报告 G8，docs/design/02-engine.md 第 24 节） ----------

USAGE_FORMATS = ("claude-code", "aipm-usage", "command")
USAGE_FORMAT_NAME = "aipm-usage/1"
DEFAULT_UNREADABLE_USD = 1.0


def usage_settings(project: Project) -> dict:
    """agents.usage：format（claude-code，默认；aipm-usage：会话的输出里有一行约定的 JSON；command：项目的命令把输出转换成约定的 JSON）、
    command、timeout_seconds、unreadable_session_usd（读不出用量的会话按多少美元计入费用上限，默认 1）。
    配置写错了（problems）时，每个会话都按读不出处理：不会因为配置错了就不记费用。"""
    conf = settings(project).get("usage") or {}
    problems = []
    if not isinstance(conf, dict):
        conf, problems = {}, ["agents.usage 应当是一个映射"]
    fmt = str(conf.get("format") or "claude-code")
    if fmt not in USAGE_FORMATS:
        problems.append(f"agents.usage.format 是 {fmt}，只能是 {'、'.join(USAGE_FORMATS)}")
    command = str(conf.get("command") or "").strip()
    if fmt == "command" and not command:
        problems.append("agents.usage.format 是 command，但没有写 agents.usage.command")
    assumed = conf.get("unreadable_session_usd", DEFAULT_UNREADABLE_USD)
    if isinstance(assumed, bool) or not isinstance(assumed, (int, float)) or not math.isfinite(assumed) or assumed <= 0:
        # 写成 0 或负数等于读不出用量时不计费用，费用上限就形同虚设：不接受，按默认值计，并说明
        problems.append(f"agents.usage.unreadable_session_usd 是 {assumed!r}，必须是大于 0 的数，按 {DEFAULT_UNREADABLE_USD:g} 计")
        assumed = DEFAULT_UNREADABLE_USD
    timeout = conf.get("timeout_seconds", 60)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        timeout = 60
    return {"format": fmt, "command": command, "assumed": float(assumed), "timeout": float(timeout), "problems": problems}


def read_usage(project: Project, output: str) -> dict:
    """按配置的格式读会话的用量。读得出：cost_usd（这次会话报告的费用，非负的数）、tokens、turns、model、quota、is_error、text。
    读不出（没有约定的输出、格式不对、费用不是非负的数、转换命令超时或出错、配置写错）：unreadable 写明原因，
    assumed_usd 是按配置计入费用上限的金额。读不出不等于没有用量（审查报告 G8）。"""
    conf = usage_settings(project)
    if conf["problems"]:
        return _unreadable(conf, "用量的配置写错了：" + "；".join(conf["problems"]))
    if conf["format"] == "claude-code":
        usage, why = parse_usage(output), "输出里没有 Claude Code 的结果（启动命令要带 --output-format json 或 stream-json）"
    elif conf["format"] == "aipm-usage":
        usage, why = _usage_lines(output)
    else:
        usage, why = _usage_command(project, conf, output)
    cost = usage.get("cost_usd") if usage else None
    if usage and not _amount(cost):
        why = f"费用不是一个非负的数（{cost!r}）"
        usage = {k: v for k, v in usage.items() if k != "cost_usd"}
    if not usage or not _amount(usage.get("cost_usd")):
        return {**{k: v for k, v in (usage or {}).items() if k != "cost_usd"}, **_unreadable(conf, why)}
    return usage


def _amount(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _unreadable(conf: dict, why: str) -> dict:
    return {"unreadable": why, "assumed_usd": conf["assumed"]}


def _from_record(d: dict) -> dict:
    """约定格式（aipm-usage/1，schemas/usage.schema.json）的一条记录 → 引擎内部的用量。"""
    tokens = d.get("tokens") or {}
    quota = {name: {"percent": float(w["percent"]), "resets_at": w.get("resets_at")} for name, w in (d.get("quota") or {}).items()}
    return {"cost_usd": d.get("cost_usd"), "tokens": {k: int(tokens.get(k) or 0) for k in ("input", "cache_write", "cache_read", "output")}
            if tokens else None, "turns": d.get("turns"), "model": d.get("model"), "is_error": bool(d.get("is_error")),
            "quota": quota or None, "summary": f"\n[用量：{d.get('cost_usd')} 美元，{d.get('turns')} 轮（{USAGE_FORMAT_NAME}）]\n"}


def _record(d) -> tuple[dict, str]:
    if not isinstance(d, dict):
        return {}, "不是一个 JSON 对象"
    errors = schema_errors(d, "usage")
    return ({}, "不符合 aipm-usage/1：" + "；".join(errors[:3])) if errors else (_from_record(d), "")


def _usage_lines(output: str) -> tuple[dict, str]:
    """会话的输出里最后一行 {"format": "aipm-usage/1", ...}。有这样的行却不符合格式，按读不出处理，不往前找别的行。"""
    for line in reversed(output.splitlines()):
        line = line.strip()
        if not line.startswith("{") or USAGE_FORMAT_NAME not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            return {}, "约定格式的那一行不是合法的 JSON"
        if isinstance(d, dict) and d.get("format") == USAGE_FORMAT_NAME:
            return _record(d)
    return {}, f"输出里没有 {USAGE_FORMAT_NAME} 的一行"


def _usage_command(project: Project, conf: dict, output: str) -> tuple[dict, str]:
    """项目的转换命令：会话的输出在 {output} 文件里，命令在标准输出打印一个 aipm-usage/1 的 JSON。
    它处理的是 agent 会话的输出，所以和检查命令一样只经过 checks.run（白名单环境变量），在主检出里运行。"""
    from . import checks, isolation  # 避免循环导入

    with tempfile.TemporaryDirectory(prefix="aipm-usage-") as tmp:
        path = Path(tmp) / "session-output.txt"
        path.write_text(output, encoding="utf-8")
        try:
            r = checks.run(project, "usage", conf["command"], cwd=project.root, subs={"output": shlex.quote(str(path))},
                           timeout=conf["timeout"], reuse=False, where="主检出")
        except isolation.NotIsolated as e:  # 隔离用不上（mode: required）：没有运行，读不出（按估算计入费用上限）
            return {}, f"转换用量的命令没有运行：{e}"
    if r.timed_out:
        return {}, f"转换用量的命令超过 {conf['timeout']:g} 秒没有结束"
    if r.returncode != 0:
        return {}, f"转换用量的命令出错（退出码 {r.returncode}）：{r.tail(3)}"
    try:
        return _record(json.loads(r.stdout.strip() or "null"))
    except ValueError:
        return {}, "转换用量的命令输出的不是 JSON"


# ---------- 换了启动命令：哪些保护还在（审查报告 G8，第 24 节） ----------

# 不依赖会话工具的：引擎自己做的核对和限制，换什么启动命令都在
KEPT = ["会话的时限、并发数、连续没有进展就停（引擎按进程组结束会话）", "会话的环境变量白名单（签名密钥、平台令牌、发布凭据不给）",
        "人的操作要签名、闸门 G3 核对审批", "提交之后的核对：每个提交在任务范围里（V4）、上游文档和契约没被改（V5）、合并前按单元核对",
        "测试、证据、变异检查、独立审查等全部闸门", "待办箱按目录核对角色和单元", "费用上限（读不出用量时按 agents.usage.unreadable_session_usd 计）"]
# 靠 Claude Code 的 hook（--settings "$AIPM_CLAUDE_SETTINGS"）在工具调用之前判定的：没有 hook 就没有
HOOKED = ["写入守卫：写文件之前按角色、阶段、任务范围拦截（没有它，越权的写入要到提交之后由 V4、V5 发现）",
          "Bash 守卫：只放行清单里的程序，git 只读自己分支的历史，拦住人的命令（approve 等仍要签名，但别的都拦不住）",
          "读文件守卫：读不到别的工作区、主检出、引擎状态和私钥。验证类单元（test、e2e）看不到实现靠的就是它和 git 的读取限制",
          "会话改不了自己的 hook 配置（工作区里的 .claude/settings*.json、.mcp.json）"]


def protections(project: Project) -> dict:
    """现在的启动命令下，哪些保护在、哪些不在。agents.guard：claude-code（默认，命令里要用 --settings "$AIPM_CLAUDE_SETTINGS"）
    或 none（这个工具没有 hook 机制，明确承认不受守卫约束）。写了别的、或 claude-code 却没传设置文件，都按没有 hook 算。"""
    conf = settings(project)
    guard_kind = str(conf.get("guard") or "claude-code")
    command = str(conf.get("command") or "")
    hooked = guard_kind == "claude-code" and "AIPM_CLAUDE_SETTINGS" in command
    if hooked:
        why = ""
    elif guard_kind == "none":
        why = "agents.guard 是 none：这个启动命令的工具没有 hook 机制"
    elif guard_kind != "claude-code":
        why = f"agents.guard 是 {guard_kind}，引擎只认得 claude-code 和 none，按没有 hook 处理"
    else:
        why = "agents.command 没有用 --settings \"$AIPM_CLAUDE_SETTINGS\""
    return {"hooked": hooked, "why": why, "kept": list(KEPT), "lost": [] if hooked else list(HOOKED)}


QUOTA_NAMES = {"five_hour": "5 小时额度", "seven_day": "7 天额度", "seven_day_overage_included": "7 天额度（按模型）"}


def _quota_windows(info: dict) -> dict:
    """额度事件 → {窗口: {"percent": 已用百分比, "resets_at": 重置时间（秒）}}。

    事件里的占用是 0 到 1 的比例。优先用分窗口的数据；没有时，用事件顶层那个“当前起限制作用的窗口”。"""
    def one(w: dict) -> dict | None:
        value = w.get("utilization")
        if not isinstance(value, (int, float)):
            return None
        return {"percent": round(value * 100 if value <= 1 else value, 1), "resets_at": w.get("resetsAt")}

    found = {name: one(w) for name, w in (info.get("unifiedWindows") or {}).items() if isinstance(w, dict)}
    if not found and info.get("rateLimitType"):
        found = {info["rateLimitType"]: one(info)}
    return {name: w for name, w in found.items() if w}


def quota_text(quota: dict | None, used: dict | None = None) -> str:
    """给人看的额度说明，例如“5 小时额度 31%（这次 +2.5）”。"""
    parts = []
    for name, w in sorted((quota or {}).items()):
        delta = (used or {}).get(name)
        parts.append(f"{QUOTA_NAMES.get(name, name)} {w['percent']:g}%" + (f"（这次 +{delta:g}）" if delta else ""))
    return "，".join(parts)


def quota_hold(project: Project) -> str | None:
    """最近一次看到的额度占用达到 agents.quota_pause_percent 且还没到重置时间时，返回原因。这时不启动新会话。"""
    limits = settings(project).get("quota_pause_percent") or {}
    for name, w in sorted((load_state(project).get("_quota") or {}).items()):
        limit, resets = limits.get(name), w.get("resets_at")
        if limit and w["percent"] >= limit and (not resets or resets > time.time()):
            when = time.strftime("%m-%d %H:%M", time.localtime(resets)) if resets else "时间未知"
            return f"{QUOTA_NAMES.get(name, name)}已用 {w['percent']:g}%，达到 {limit}% 的暂缓线，{when} 重置后继续"
    return None


def spent(project: Project, change_id: str | None) -> float:
    """会话报告了的费用（读得出用量的）。"""
    return (load_state(project).get("_cost") or {}).get(change_id or "project", 0.0)


def unmetered(project: Project, change_id: str | None) -> dict:
    """读不出用量的会话：{"sessions": 次数, "seconds": 用时, "usd": 按配置计入费用上限的金额}。"""
    return dict((load_state(project).get("_unmetered") or {}).get(change_id or "project") or {"sessions": 0, "seconds": 0, "usd": 0.0})


def charged(project: Project, change_id: str | None) -> float:
    """计入费用上限的金额：报告了的费用，加上读不出用量的会话按 agents.usage.unreadable_session_usd 估的（审查报告 G8）。"""
    return round(spent(project, change_id) + unmetered(project, change_id).get("usd", 0.0), 4)


def over_budget(project: Project, change_id: str | None) -> float | None:
    """这个变更花掉的钱（含读不出用量的会话的估算）达到上限时，返回计入的金额。"""
    limit = settings(project).get("max_cost_usd_per_change")
    total = charged(project, change_id)
    return total if limit and total >= limit else None


def cost_pause(project: Project, change_id: str) -> tuple[float, float, str]:
    """变更的费用到了上限：暂停，等人决定（调度器和讨论共用）。返回（计入的金额，上限，其中估算的说明）。"""
    total, limit = charged(project, change_id), settings(project)["max_cost_usd_per_change"]
    meter = unmetered(project, change_id)
    guess = (f"（其中 {meter['sessions']} 次会话读不出用量，按 agents.usage.unreadable_session_usd 估了 {meter['usd']:g} 美元）"
             if meter.get("sessions") else "")
    why = f"agent 费用 {total:.2f} 美元，超过上限 {limit} 美元{guess}"
    pause(project, change_id, why, gate=handoff.COST, quote=f"agents.max_cost_usd_per_change = {limit}，已花 {total:.2f} 美元{guess}",
          commands=[f"aipm stats --change {change_id}", f"aipm resume --change {change_id} --reason \"<为什么值得继续>\"（费用清零后继续）",
                    f"aipm cancel --change {change_id} --reason \"<理由>\""],
          states=("in_progress", "awaiting_approval"))  # 等审批时只有签名之后的重新审查、讨论会启动会话（9.4、第 30 节）
    return total, limit, guess


def charge_discussion(project: Project, kind: str, key: str, cost: float | None, assumed: float | None, seconds: int) -> float:
    """讨论的一轮花的钱（02-engine.md 30.7）。变更的计入这个变更（_cost、_unmetered，和它的后台会话同一个上限）；
    候选、草稿还没有变更：记在项目上，同时按候选（_candidate_cost）、草稿（_draft_cost，键是 <草稿>@<建立时间>）各记一笔，
    建变更时转过去。读不出用量的一轮按 assumed（agents.usage.unreadable_session_usd）计。返回这个对象计入上限的金额。"""
    with maintain.project_lock(project):
        state = load_state(project)
        owner = key if kind == "change" else "project"
        if cost:
            totals = state.setdefault("_cost", {})
            totals[owner] = round(totals.get(owner, 0.0) + cost, 4)
        if assumed is not None:
            meter = state.setdefault("_unmetered", {}).setdefault(owner, {"sessions": 0, "seconds": 0, "usd": 0.0})
            meter["sessions"] += 1
            meter["seconds"] += int(seconds or 0)
            meter["usd"] = round(meter.get("usd", 0.0) + float(assumed), 4)
        own = None
        if kind in ("candidate", "draft") and (cost or assumed is not None):
            table = state.setdefault("_candidate_cost" if kind == "candidate" else "_draft_cost", {})
            own = table.setdefault(key, {"usd": 0.0, "sessions": 0, "seconds": 0, "unmetered_usd": 0.0})
            own["usd"] = round(own["usd"] + float(cost or 0.0), 4)
            if assumed is not None:
                own["sessions"] += 1
                own["seconds"] += int(seconds or 0)
                own["unmetered_usd"] = round(own["unmetered_usd"] + float(assumed), 4)
        save_state(project, state)
    if kind == "change":
        return charged(project, key)
    own = own or (load_state(project).get("_candidate_cost" if kind == "candidate" else "_draft_cost") or {}).get(key) or {}
    return round(float(own.get("usd") or 0.0) + float(own.get("unmetered_usd") or 0.0), 4)


@contextlib.contextmanager
def engine_lock(project: Project, job: Job):
    """调度器自己的动作（合并、建工作区、跟上主干……）执行期间拿着和会话一样的锁（.aipm/agents/locks/<件事>.lock）：
    讨论据此知道这个变更的工作区正在被引擎改动（running_sessions 看得到），不在这时打开（第 30 节）。拿不到时给 False。"""
    folder = project.root / LOCAL_DIR / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f"{job.key.replace(':', '_')}.lock").open("a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        lock.seek(0)
        lock.truncate()
        lock.write(json.dumps({"key": job.key, "role": None, "unit": None, "started_at": now(), "pid": os.getpid()}, ensure_ascii=False))
        lock.flush()
        yield True


# ---------- 待办箱：会话写不了主检出时的出路 ----------

def session_dir(state_root: Path) -> Path | None:
    """这个会话自己能写的目录：角色的工作区，或仲裁的材料目录。会话就在主检出里时返回 None。"""
    state_root = state_root.resolve()
    try:
        inside = Path.cwd().resolve().relative_to(state_root / ARBITRATION).parts
    except ValueError:
        inside = ()
    if len(inside) >= 2:  # arbiter 在材料目录里工作，那里没有 aipm.yaml，往上找会找到主检出
        return state_root / ARBITRATION / inside[0] / inside[1]
    try:  # 起草候选需求文档的 planner 在 .aipm/candidates/<候选>/ 里工作，同样往上找会找到主检出
        inside = Path.cwd().resolve().relative_to(state_root / CANDIDATE_WORK).parts
    except ValueError:
        inside = ()
    if inside:
        return state_root / CANDIDATE_WORK / inside[0]
    try:
        work_root = find_work_root()
    except AipmError:
        return None
    return None if work_root == state_root else work_root


def enqueue(work_root: Path, argv: list[str]) -> Path:
    path = work_root / OUTBOX
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": argv, "role": os.environ.get("AIPM_ROLE"), "change": os.environ.get("AIPM_CHANGE"),
                            "task": os.environ.get("AIPM_TASK"), "unit": os.environ.get("AIPM_UNIT"),
                            "candidate": os.environ.get("AIPM_CANDIDATE"), "at": now()},
                           ensure_ascii=False) + "\n")
    return path


def drain(project: Project, run_command) -> list[dict]:
    """执行各工作区和仲裁材料目录的待办箱里的命令。由调度器调用，它不受会话沙箱的限制。run_command(argv) 返回 (退出码, 输出)。"""
    done = []
    bases = (project.worktrees_root, project.root / ARBITRATION)  # 变更的工作区和角色的工作区都在 worktrees_root/<变更>/ 下
    paths = [p for base in bases if base.is_dir() for p in base.glob(f"*/*/{OUTBOX}")]
    drafting = project.root / CANDIDATE_WORK  # 起草候选需求文档的目录：<候选>/.aipm/outbox.jsonl
    paths += list(drafting.glob(f"*/{OUTBOX}")) if drafting.is_dir() else []
    from . import discuss  # 避免循环导入
    for path in sorted(paths):
        folder = path.parent.parent  # <目录>/.aipm/outbox.jsonl
        owner = folder.name if folder.parent.resolve() == drafting.resolve() else folder.parent.name
        if discuss.active(project, owner):  # 讨论开着：这里的命令是讨论的会话留下的，由讨论自己处理（第 30 节），调度器不代执行
            continue
        done += drain_one(project, path, run_command)
    return done


def drain_one(project: Project, path: Path, run_command) -> list[dict]:
    """执行一个待办箱里的命令（drain 的一个目录；候选的讨论结束一轮后处理自己的起草目录）。核对见 _outbox_refusal。"""
    done = []
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    path.unlink()
    for e in entries:
        refused = _outbox_refusal(project, path, e)
        if refused:  # 待办箱在会话自己的目录里：会话写得到它，所以里面写的身份和命令都不能直接当真
            done.append({"argv": e.get("argv"), "role": e.get("role"), "change": e.get("change"), "ok": False, "output": refused})
            continue
        saved = {k: os.environ.get(k) for k in ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_TASK", "AIPM_UNIT", "AIPM_CANDIDATE", "AIPM_STATE_ROOT")}
        try:
            for key, value in (("AIPM_ROLE", e.get("role")), ("AIPM_CHANGE", e.get("change")), ("AIPM_TASK", e.get("task")),
                               ("AIPM_UNIT", e.get("unit")), ("AIPM_CANDIDATE", e.get("candidate")),
                               ("AIPM_STATE_ROOT", str(project.root))):
                os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
            code, output = run_command(e["argv"])
        finally:
            for key, value in saved.items():
                os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
        done.append({"argv": e["argv"], "role": e.get("role"), "unit": e.get("unit"), "change": e.get("change"),
                     "candidate": e.get("candidate"), "ok": code == 0, "output": output.strip()})
    return done


def _outbox_refusal(project: Project, path: Path, entry: dict) -> str | None:
    """待办箱里的一条命令能不能代执行：要有角色（不代人执行任何命令），是 agent 能运行的命令，
    在角色自己的工作区里的只能是那个角色，--change 只能是这个目录所属的变更。"""
    role, argv = entry.get("role"), entry.get("argv")
    if not role or not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        return "待办箱里的命令没有角色或格式不对，没有执行。人的命令不经过待办箱"
    positional = [a for a in argv if not a.startswith("-")]
    if not any(tuple(positional[:len(k)]) == k for k in guard.AGENT_AIPM):
        return f"aipm {' '.join(positional[:2])} 不是 agent 能运行的命令，没有执行"
    folder = path.parent.parent  # <工作区>/.aipm/outbox.jsonl
    owner = folder.name
    change = folder.parent.name
    try:
        drafting = folder.resolve().parent == (project.root / CANDIDATE_WORK).resolve()
    except OSError:
        drafting = False
    if drafting:  # 起草候选需求文档的目录：只代这个候选的 planner 交它的文档（按目录核对，记录里写的候选不当真）
        if role != "planner" or entry.get("change"):
            return f"候选 {owner} 的起草目录里的待办箱只能代起草它的 planner 执行命令"
        if positional[:3] != ["candidate", "draft", owner]:
            return f"候选 {owner} 的起草目录里的待办箱只能执行 aipm candidate draft {owner}"
        entry["candidate"] = owner
        return None
    if entry.get("candidate"):
        return "只有候选的起草目录里的待办箱能代起草候选需求文档的 planner 执行命令"
    if owner != "change":  # 工作单元的工作区：只能代这个单元执行（审查报告 G1）。单元写在记录里，记录在会话够得着的地方，所以按目录核对
        trace = project.change(change).trace if change in project.change_ids() else None
        found = units.unit(trace, owner)
        named_unit = entry.get("unit") or role
        if owner in develop.ROLES and found is None and role != owner:
            return f"{owner} 的工作区里的待办箱不能代 {role} 执行命令"
        if found is not None and (role != found.role or named_unit != owner):
            return f"工作单元 {owner}（{found.role}）的工作区里的待办箱不能代 {named_unit}（{role}）执行命令"
        entry["unit"] = owner if found is not None else entry.get("unit")
    named = [a.split("=", 1)[1] for a in argv if a.startswith("--change=")]
    named += [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--change"]
    if any(c != change for c in [entry.get("change"), *named] if c):
        return f"{change} 的工作区里的待办箱只能对 {change} 执行命令"
    return None


def record(project: Project, job: Job, result: dict) -> tuple[int, bool]:
    """统计连续无进展的次数。返回 (次数, 是否达到上限)。失败和超时即使改了东西也算一次；没有启动起来的会话（never_ran）不算。"""
    limit = settings(project).get("max_no_progress", 2)
    with maintain.project_lock(project):
        state = load_state(project)
        entry = state.setdefault(job.key, {})
        entry.setdefault("runs", 0)
        entry.setdefault("no_progress", 0)
        entry["runs"] += 1
        if not result.get("not_started"):  # 没有启动起来的会话不算这件事没有进展（startup_check 另外记、另外提醒人）
            entry["no_progress"] = 0 if (result["ok"] and result["progressed"]) else entry["no_progress"] + 1
        entry["last"] = {k: result[k] for k in ("exit", "timed_out", "progressed", "log", "started_at")}
        entry.pop("session", None)  # 失败或超时的会话不接续，下次从头开始
        entry.pop("session_cost_usd", None)
        entry.pop("ended_at", None)
        if job.unit:
            entry["batch"] = list(job.batch)
        fresh = (state.get("_fresh") or {}).get(job.change_id or "project")
        # 退回、恢复之前就开始了的会话（暂缓时还在收尾的那一个）：不留下会话编号，之后新开
        before_fresh = bool(fresh and (result.get("started_at") or "") <= fresh["at"])  # 同一秒的也算：新开总是对的
        if result.get("session") and result["ok"] and not before_fresh:
            entry["session"] = result["session"]
            entry["ended_at"] = result.get("ended_at") or now()  # 接续只在缓存保留时长之内（resume_decision）
            if result.get("session_cost_usd") is not None:
                entry["session_cost_usd"] = result["session_cost_usd"]
        if result.get("cost_usd"):
            entry["cost_usd"] = round(entry.get("cost_usd", 0.0) + result["cost_usd"], 4)
            totals = state.setdefault("_cost", {})
            key = job.change_id or "project"
            totals[key] = round(totals.get(key, 0.0) + result["cost_usd"], 4)
        if result.get("usage") == "unreadable":  # 读不出用量：不记成 0，按会话数和用时记下，按配置的金额计入费用上限
            meter = state.setdefault("_unmetered", {}).setdefault(job.change_id or "project", {"sessions": 0, "seconds": 0, "usd": 0.0})
            meter["sessions"] += 1
            meter["seconds"] += int(result.get("seconds") or 0)
            meter["usd"] = round(meter.get("usd", 0.0) + float(result.get("cost_assumed_usd") or DEFAULT_UNREADABLE_USD), 4)
        if job.candidate and (result.get("cost_usd") or result.get("usage") == "unreadable"):
            # 起草候选的需求文档：记在项目上，另记一份属于哪个候选；批准成变更时转到变更上（move_candidate_cost）
            own = state.setdefault("_candidate_cost", {}).setdefault(job.candidate, {"usd": 0.0, "sessions": 0, "seconds": 0, "unmetered_usd": 0.0})
            own["usd"] = round(own["usd"] + float(result.get("cost_usd") or 0.0), 4)
            if result.get("usage") == "unreadable":
                own["sessions"] += 1
                own["seconds"] += int(result.get("seconds") or 0)
                own["unmetered_usd"] = round(own["unmetered_usd"] + float(result.get("cost_assumed_usd") or DEFAULT_UNREADABLE_USD), 4)
        if result.get("quota"):
            # 额度是整个账号共用的：和上一次看到的值相比涨了多少，记在这次会话和这个变更名下。
            # 并行的会话、同时在用的其他 Claude 客户端都会算进来，所以单次的数只是近似
            seen, used = state.setdefault("_quota", {}), {}
            for name, w in result["quota"].items():
                before = seen.get(name)
                if before and before.get("resets_at") == w.get("resets_at") and w["percent"] > before["percent"]:
                    used[name] = round(w["percent"] - before["percent"], 1)
                seen[name] = w
            result["quota_used"] = used
            totals = state.setdefault("_quota_used", {}).setdefault(job.change_id or "project", {})
            for name, delta in used.items():
                totals[name] = round(totals.get(name, 0.0) + delta, 1)
        save_state(project, state)
    log_event(project, "session" if job.kind == "agent" else "engine", job, **_session_fields(project, job, result),
              no_progress=entry["no_progress"])
    return entry["no_progress"], entry["no_progress"] >= limit


# ---------- 埋点：每次会话、每个引擎动作、每次暂停都记一行，供 aipm stats 汇总 ----------

def _events_file(project: Project) -> Path:
    return project.state_root / "agents" / "events.jsonl"


def move_draft_cost(project: Project, key: str, change_id: str) -> dict | None:
    """草稿交给引擎成了变更（aipm new --draft，做了一半也算）：讨论它花的钱从项目转到这个变更上，和候选一样。"""
    return move_candidate_cost(project, key, change_id, table="_draft_cost")


def move_candidate_cost(project: Project, candidate: str, change_id: str, table: str = "_candidate_cost") -> dict | None:
    """候选批准成了变更：起草它的需求文档花的钱从项目转到这个变更上（计入变更的费用上限）。返回转过去的，没有时 None。
    table：草稿交给引擎时是 _draft_cost（讨论草稿花的钱，键是 <草稿>@<建立时间>，第 30 节），做法一样。"""
    with maintain.project_lock(project):
        state = load_state(project)
        own = (state.get(table) or {}).pop(candidate, None)
        if not own:
            return None
        totals = state.setdefault("_cost", {})
        if own.get("usd"):
            totals["project"] = round(max(0.0, totals.get("project", 0.0) - own["usd"]), 4)
            totals[change_id] = round(totals.get(change_id, 0.0) + own["usd"], 4)
        if own.get("sessions"):
            meters = state.setdefault("_unmetered", {})
            src = meters.setdefault("project", {"sessions": 0, "seconds": 0, "usd": 0.0})
            dst = meters.setdefault(change_id, {"sessions": 0, "seconds": 0, "usd": 0.0})
            for k, v in (("sessions", own["sessions"]), ("seconds", own.get("seconds", 0)), ("usd", own.get("unmetered_usd", 0.0))):
                src[k] = round(max(0, src.get(k, 0) - v), 4) if k == "usd" else max(0, src.get(k, 0) - v)
                dst[k] = round(dst.get(k, 0) + v, 4) if k == "usd" else dst.get(k, 0) + v
        save_state(project, state)
    return own


def log_event(project: Project, type: str, job: Job | None = None, **fields) -> None:
    """追加一条记录。只追加不修改；在状态分支上，随状态一起提交和共享。和状态变化是同一份记录（history.py）。"""
    entry = {"type": type}
    if job:
        entry.update(key=job.key, change=job.change_id, role=job.role, reason=job.reason)
        if job.candidate:
            entry["candidate"] = job.candidate
        if job.unit:
            entry.update(unit=job.unit, batch=job.batch)
    entry.update({k: v for k, v in fields.items() if v is not None})
    history.log(project, entry)


def _session_fields(project: Project, job: Job, result: dict) -> dict:
    fields = {k: result.get(k) for k in ("ok", "exit", "timed_out", "progressed", "resumed", "fresh_reason", "seconds", "turns", "cost_usd", "tokens",
                                         "quota", "quota_used", "model", "model_configured", "effort", "lane", "stage", "log",
                                         "usage", "usage_problem", "cost_assumed_usd", "guarded", "isolation", "not_started",
                                         "started_at", "ended_at", "cache")}
    if job.change_id:
        change = project.change(job.change_id)
        fields["lane"], fields["stage_after"] = fields["lane"] or change.status["lane"], change.status["stage"]
        if job.role in ("architect", "reviewer"):  # 审查的走向：每次会话之后还剩几条阻断
            fields["review"], blockers = _review_state(change)
            fields["blockers_open"] = len(blockers)
    return fields


def events(project: Project, change_id: str | None = None) -> list[dict]:
    from . import archive  # 避免循环导入：归档了的记录也读（第 25.5 节）
    rows = archive.read(project, "events")
    return [r for r in rows if change_id in (None, r.get("change"))]


def stats(project: Project, change_id: str | None = None) -> dict:
    """把埋点汇总成三张表：按模型和角色、按变更、需要注意的事。"""
    rows = events(project, change_id)
    sessions = [r for r in rows if r["type"] == "session"]

    def total(group: list[dict]) -> dict:
        tokens = lambda k: sum((r.get("tokens") or {}).get(k, 0) for r in group)
        turns = [r["turns"] for r in group if r.get("turns")]
        return {"sessions": len(group), "failed": sum(1 for r in group if not r.get("ok")), "timed_out": sum(1 for r in group if r.get("timed_out")),
                "no_progress": sum(1 for r in group if not r.get("progressed")), "resumed": sum(1 for r in group if r.get("resumed")),
                "avg_turns": round(sum(turns) / len(turns), 1) if turns else None,
                "minutes": round(sum(r.get("seconds") or 0 for r in group) / 60, 1),
                "cost_usd": round(sum(r.get("cost_usd") or 0 for r in group), 2),
                # 读不出用量的会话（审查报告 G8）：如实标明，不算成 0 美元的会话
                "usage_unreadable": sum(1 for r in group if r.get("usage") == "unreadable"),
                "cost_assumed_usd": round(sum(r.get("cost_assumed_usd") or 0 for r in group), 2),
                "unguarded": sum(1 for r in group if r.get("guarded") is False),
                "cache_write": tokens("cache_write"), "cache_read": tokens("cache_read"), "output": tokens("output"),
                "quota_used": {w: round(sum((r.get("quota_used") or {}).get(w, 0) for r in group), 1)
                               for w in sorted({w for r in group for w in (r.get("quota_used") or {})})}}

    def grouped(key) -> dict:
        out: dict = {}
        for r in sessions:
            out.setdefault(key(r), []).append(r)
        return out

    by_model_role = [{"model": m, "role": role, **total(g)} for (m, role), g in
                     sorted(grouped(lambda r: (r.get("model") or r.get("model_configured") or "未知", r.get("role") or "")).items())]
    by_change, attention = [], []
    for cid, group in sorted(grouped(lambda r: r.get("change") or "项目").items()):
        reviews = [r for r in group if r.get("role") == "reviewer" and r.get("review") is not None and r.get("stage") == "architect"]
        row = {"change": cid, "lanes": list(dict.fromkeys(r["lane"] for r in group if r.get("lane"))),
               "models": sorted({r.get("model") or r.get("model_configured") or "未知" for r in group}), **total(group),
               "review_rounds": len(reviews), "blockers_after_each_review": [r.get("blockers_open", 0) for r in reviews]}
        if cid in project.change_ids():
            all_crs = crs.all_crs(project.change(cid))
            row["change_requests"] = {level: sum(1 for c in all_crs if c["level"] == level) for level in sorted({c["level"] for c in all_crs})}
        by_change.append(row)
    # 人工介入（审查报告 C5、C6）：角色上报的问题（每个算一次）、引擎交给人的暂停；偶发失败的每次判定
    questions = [r for r in rows if r["type"] == "question"]
    flaky_rows = [r for r in rows if r["type"] == "flaky"]
    seen = {row["change"] for row in by_change}
    for cid in sorted({r.get("change") for r in questions + flaky_rows if r.get("change")} - seen):
        by_change.append({"change": cid, "lanes": [], "models": [], **total([]), "review_rounds": 0, "blockers_after_each_review": []})
    for row in by_change:
        mine = lambda kind: [r for r in rows if r["type"] == kind and r.get("change") == row["change"]]
        row["escalations"] = len(mine("question"))
        row["handoffs"] = len(mine("pause"))
        row["flaky"] = len(mine("flaky"))
    for r in questions:
        attention.append(f"{r['at']} {r.get('change') or '项目'} {(r.get('actor') or {}).get('name') or r.get('role') or ''} 上报了问题 "
                         f"{r.get('question')}：{r.get('text') or r.get('why')}")
    for r in flaky_rows:
        word = {"let_through": "放过", "sent_back": "退回写它的角色", "handed_over": "交给人"}.get(r.get("verdict"), r.get("verdict"))
        attention.append(f"{r['at']} {r.get('change')} {r.get('gate')} 偶发失败：{r.get('test')}（失败 {r.get('failed')} 次、"
                         f"通过 {r.get('passed')} 次），{word}")
    interventions = {"escalations": len(questions), "answers": sum(1 for r in rows if r["type"] == "answer"),
                     "handoffs": sum(1 for r in rows if r["type"] == "pause")}
    for r in rows:
        who = f"{r.get('change') or '项目'} {r.get('role') or '引擎'}"
        if r["type"] == "pause":
            attention.append(f"{r['at']} {r.get('change') or '项目'} 被暂停：{r.get('why')}")
        elif r["type"] == "hold":
            attention.append(f"{r['at']} 暂缓启动会话：{r.get('why')}")
        elif r["type"] == "session" and r.get("timed_out"):
            attention.append(f"{r['at']} {who} 超时（{r.get('reason')}）。日志 {r.get('log')}")
        elif r["type"] == "session" and r.get("not_started"):
            attention.append(f"{r['at']} {who} 的会话没有启动起来（{r['not_started']}）。日志 {r.get('log')}")
        elif r["type"] == "session" and not r.get("ok"):
            attention.append(f"{r['at']} {who} 失败，退出码 {r.get('exit')}（{r.get('reason')}）。日志 {r.get('log')}")
        elif r["type"] == "session" and not r.get("progressed"):
            attention.append(f"{r['at']} {who} 没有进展（{r.get('reason')}）。日志 {r.get('log')}")
        elif r["type"] == "engine" and not r.get("ok"):
            attention.append(f"{r['at']} {who} 的动作没有完成（{r.get('reason')}）")
    for row in by_change:
        if row["usage_unreadable"]:
            attention.append(f"{row['change']} 有 {row['usage_unreadable']} 次会话读不出用量，按估算 {row['cost_assumed_usd']:g} 美元计入费用上限"
                             "（agents.usage）")
        if row["unguarded"]:
            attention.append(f"{row['change']} 有 {row['unguarded']} 次会话不受引擎的 hook 守卫约束（agents.command 或 agents.guard）")
        if row["review_rounds"] >= 2:
            attention.append(f"{row['change']} 的技术方案审查了 {row['review_rounds']} 轮，每轮之后未解决的阻断数：{row['blockers_after_each_review']}")
    # 讨论（第 30 节）：每个对象几轮、花了多少；缓存的埋点（03-workbench.md 9.7）：按和上一次的间隔分段，两种保留时长各算一遍
    turns = [r for r in rows if r["type"] == "discussion" and r.get("event") == "turn"]
    talks: dict = {}
    for r in turns:
        t = talks.setdefault(r.get("target") or "?", {"target": r.get("target"), "kind": r.get("kind"), "change": r.get("change"),
                                                       "turns": 0, "failed": 0, "cost_usd": 0.0, "usage_unreadable": 0,
                                                       "cost_assumed_usd": 0.0, "minutes": 0.0})
        t["turns"] += 1
        t["failed"] += 0 if r.get("ok") else 1
        t["cost_usd"] = round(t["cost_usd"] + (r.get("cost_usd") or 0), 4)
        t["usage_unreadable"] += 1 if r.get("usage") == "unreadable" else 0
        t["cost_assumed_usd"] = round(t["cost_assumed_usd"] + (r.get("cost_assumed_usd") or 0), 4)
        t["minutes"] = round(t["minutes"] + (r.get("seconds") or 0) / 60, 1)
    for t in talks.values():
        if t["usage_unreadable"]:
            attention.append(f"讨论 {t['target']} 有 {t['usage_unreadable']} 轮读不出用量，按估算 {t['cost_assumed_usd']:g} 美元计入费用上限")
    return {"by_model_role": by_model_role, "by_change": by_change, "attention": attention, "events": len(rows),
            "interventions": interventions, "flaky": len(flaky_rows),
            "discussions": [talks[k] for k in sorted(talks)],
            "cache": cachecost.compare(rows, settings(project).get("cache_pricing"))}


pause = handoff.pause  # 交给人只有这一个函数（handoff.py）：暂停、记下闸门、原话和人能运行的命令、发提醒信号


def stall(project: Project, job: Job, count: int) -> str:
    """同一件事连续几次没有进展：停下来交给人，不再反复启动。"""
    why = f"连续 {count} 次没有进展：{job.role or '引擎'}（{job.reason}）"
    if job.change_id:
        last = (load_state(project).get(job.key) or {}).get("last") or {}
        # 人签名之后的重新审查（9.4）：审查者在等审批的变更上运行，它没有进展同样交给人；暂停让那次签名作废（rereview.normalize）
        states = ("in_progress", "awaiting_approval") if job.role == "reviewer" else ("in_progress",)
        return pause(project, job.change_id, why, gate=handoff.STALL, quote=[job.reason, *job.details[:5]],
                     commands=[f"看日志 {last.get('log') or '.aipm/agents/logs/'}",
                               *handoff.default_commands(job.change_id)], states=states)
    log_event(project, "pause", job, why=why)  # 项目级的事（整理信号、起草候选的需求文档）：没有变更可以暂停，提醒人
    if job.candidate:  # 候选的需求文档记为起草失败：评审页、aipm candidate show 据此显示，不能批准
        from . import reqdoc  # 避免循环导入
        try:
            reqdoc.set_state(project, job.candidate, "failed", f"planner 连续 {count} 次没有进展")
        except AipmError:
            pass  # 候选已经处理掉了（批准、否决、合并）
    sig = maintain.ingest(project, type="reminder", source="engine", change=None, severity="high",
                          summary=f"项目：{why}。看日志后用 aipm dispatch --retry {job.key} 重新尝试")
    return sig["id"]
