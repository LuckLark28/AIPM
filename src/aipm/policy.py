"""什么条件下可以不经人确认发布：主检出 aipm.yaml 的 auto_release 策略。

只覆盖一种情况：引擎为事故自动建立的 hotfix（修复变更）。策略开启、下面的条件全部满足时，引擎在发布确认这一步
代替人做决定，把决定连同依据（当时的策略和每个条件的结果）记进审批记录（via: policy），然后由调度器执行发布。
任何一条不满足就照常等人确认，并用 monitoring.on_urgent 通知人。

这不是人的批准，不签名，也不冒充签名：审批记录写明 by: engine、via: policy。核对它的办法是重新判定：
- 每次过闸门（G3）：记录的策略摘要和记录的策略一致、开启了、条件齐全且都满足；“来源是引擎判定的事故”这一条当场重新核对
  （变更、信号、事故的后续记录、被回滚的发布互相对得上）；发布确认记的提交和方案的哈希对得上。不运行测试。
- 发布之前（deploy ready / deploy run / 调度器执行发布）：主检出现在的策略和决定时的一致，并在要发布的提交上把全部条件
  重新判定一遍，包括重新运行 deploy 阶段的闸门和复现测试。不满足就转给人确认。
策略是对事实的确定性判定，所以伪造一条“按策略发布”的记录，只有在事实确实满足策略时才能通过，那时引擎自己也会做同样的决定。
防不住什么见 02-engine.md 17.4。
"""
from __future__ import annotations

import hashlib
import json

from .repo import Change, Project, git_show, now, sha256

CONDITIONS = [
    ("engine_incident", "来源是引擎判定的事故：这个变更是引擎在事故回滚之后自动建立的修复，变更、事故信号、事故的后续记录和被回滚的发布互相对得上"),
    ("first_attempt", "引擎从头到尾自己走通、第一次尝试发布：事故的结局还是“修复中”（没有交给过人）；这个变更在 deploy 阶段还没有任何确认、驳回、"
                      "撤回或作废的记录（人介入过、之前的确认作废过，之后都由人确认）；还没有发布或回滚过（一条按策略的决定只用于一次发布尝试）"),
    ("reproduced", "复现测试经引擎核对：在出问题的提交上失败，在这次要发布的提交上通过（闸门 V9，当场重新运行）"),
    ("gates_passed", "全部闸门通过：deploy 阶段的闸门在这次要发布的提交上通过，登记的测试在离开 develop 时由引擎核对通过，工作区没有未提交的改动、没有落后于主干"),
    ("within_hotfix_limits", "改动在 hotfix 通道的规模和路径限制之内（lanes.yaml 里 hotfix 的 limits，没有命中升级规则）"),
    ("rollback_ready", "回滚方案可用：要发布的提交里的回滚命令和脚本齐全（配置了演练的演练通过），而且这次事故里引擎已经成功执行过一次回滚"),
    ("same_release_procedure", "发布、发布后检查、回滚的命令和它们直接引用的脚本，和事故里那次发布（人确认过，发布和回滚都执行成功过）用的相同（变更号除外）。"
                               "releaser 写的新命令、改过的脚本没有人看过，不能不经人确认就由引擎执行"),
]
IDS = [c for c, _ in CONDITIONS]
# 第八个条件（第 26 节）：不经人确认的发布要建立在隔离之上。没有隔离时，agent 写的代码能伪造状态（事故记录、发布和回滚记录），
# “来源是引擎判定的事故”这一条就靠不住。auto_release.require_isolation 没写时按 true；写 false 只用于演练，每次判定都写明
ISOLATED = ("isolated", "检查命令和会话在通过自检的操作系统级隔离里运行：isolation.mode 是 required，检查命令和会话的自检都通过"
                        "（对现在的配置、平台、引擎版本有效），这个修复变更的每个会话都记为在隔离里运行")
SKIPPED = "前面不需要运行任何东西的条件没有满足，没有判定（不运行闸门和测试）"
ARTIFACTS = ("deploy-plan.yaml", "release")


def settings(project: Project) -> dict:
    return project.config.get("auto_release") or {}


def enabled(project: Project) -> bool:
    """没有 auto_release 这一节的旧配置不自动发布：开启要明确写 incident_hotfix: true。"""
    return settings(project).get("incident_hotfix") is True


def applies(change: Change) -> bool:
    """策略只管引擎为事故自动建立的 hotfix。"""
    return change.status["lane"] == "hotfix" and bool(change.status.get("incident"))


def requires_isolation(project: Project) -> bool:
    """按策略发布要不要建立在隔离之上。没写时要（新旧项目都一样）；只有明确写 require_isolation: false 才不要。"""
    return settings(project).get("require_isolation", True) is not False


def ids(project: Project) -> list[str]:
    """这个项目的策略要判定的条件：原有的七个，要求隔离时加上 isolated。原有的七个一条都减不掉。"""
    return IDS + ([ISOLATED[0]] if requires_isolation(project) else [])


def snapshot(project: Project) -> dict:
    """决定所依据的策略：开关、条件（写在引擎里，配置减不掉）、hotfix 通道的限制、要不要隔离。"""
    lanes = project.lanes
    return {"version": 1, "incident_hotfix": enabled(project), "conditions": ids(project),
            "hotfix_limits": (lanes.get("hotfix") or {}).get("limits") or {}, "require_isolation": requires_isolation(project)}


def isolation_problems(change: Change) -> list[str]:
    """isolated：不运行任何东西，只看配置、缓存的自检结果和这个变更的会话记录。"""
    from . import agents, isolation  # 避免循环导入

    project = change.project
    conf = isolation.settings(project)
    if not conf["configured"]:
        return ["aipm.yaml 没有 isolation 这一节：检查命令和会话不在隔离里，agent 写的代码能伪造状态"]
    out = []
    if conf["mode"] != "required":
        out.append(f"isolation.mode 是 {conf['mode']}：隔离用不上时会照常不隔离地运行，事故的记录可能被伪造过")
    for purpose in isolation.PURPOSES:
        plan = isolation.plan(project, purpose, run_selftest=False)
        if not plan.isolated:
            out.append(f"{'检查命令' if purpose == 'check' else '会话'}：{plan.label() or plan.why}")
    loose = [e for e in agents.events(project, change.id) if e.get("type") == "session" and e.get("isolation") != "isolated"]
    if loose:
        out.append(f"这个修复变更有 {len(loose)} 个会话没有记为在隔离里运行（第一个：{loose[0].get('role')}，{loose[0].get('at')}）")
    return out


def digest(snap) -> str:
    return hashlib.sha256(json.dumps(snap, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _cond(id: str, problems: list[str], passed: str) -> dict:
    return {"id": id, "ok": not problems, "detail": ("；".join(problems) if problems else passed)[:1500]}


def origin_problems(change: Change) -> list[str]:
    """“来源是引擎判定的事故”：几处各自记下的事实互相对得上。只读状态，便宜，G3 每次都核对。"""
    from . import incident, maintain  # 避免循环导入

    project, status = change.project, change.status
    inc = status.get("incident")
    if not inc:
        return ["不是引擎为事故自动建立的修复变更"]
    out = []
    if status["lane"] != "hotfix":
        out.append(f"通道是 {status['lane']}，不是 hotfix")
    if status["origin"]["type"] != "incident" or inc["signal"] not in status["origin"]["refs"]:
        out.append("变更的来源不是这次事故的信号")
    if (status.get("lane_history") or [{}])[0].get("by") != "engine":
        out.append("变更不是引擎建立的")
    try:
        sig = maintain.signal(project, inc["signal"])
    except Exception:
        sig = None
    if not sig or sig["type"] != "incident" or sig["source"] not in ("health", "monitor"):
        out.append(f"{inc['signal']} 不是健康探测或监控项判定的事故信号")
    record = incident.load(project, inc["signal"])
    resp = inc["responsible"]
    if not record or record.get("fix_change") != change.id or record.get("change") != resp["change"] or record.get("commit") != resp["commit"]:
        out.append(f"事故 {inc['signal']} 的后续记录和这个变更对不上")
    if resp["change"] not in project.change_ids():
        out.append(f"该负责的变更 {resp['change']} 不存在")
    else:
        seen_deploy = rolled = False
        for r in project.change(resp["change"]).status.get("releases") or []:
            if r["action"] == "deploy" and r["ok"] and r["commit"] == resp["commit"]:
                seen_deploy, rolled = True, False
            elif seen_deploy and r["action"] == "rollback" and r["ok"] and r["by"] in ("health", "monitor"):
                rolled = True
        if not (seen_deploy and rolled):
            out.append(f"{resp['change']} 没有发布过 {resp['commit'][:10]}、之后又被引擎自动回滚")
    return out


# 发布方案里只给人看的说明字段：可以和事故里那次发布的不同。其余字段（命令、演练命令、灰度步骤，以及以后新增的任何字段）
# 默认都要相同：引擎会执行或据此行动的东西，没有人看过就不能由引擎执行
DESCRIPTIVE = ("change_id", "summary", "steps", "data_loss")


def _executable(plan, change_id: str):
    def walk(v):
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items() if k not in DESCRIPTIVE}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v.replace(change_id, "<变更>").strip() if isinstance(v, str) else v
    return walk(plan)


def _strings(v):
    if isinstance(v, dict):
        for x in v.values():
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)
    elif isinstance(v, str):
        yield v


def _show(project: Project, commit: str, path: str) -> bytes | None:
    return git_show(project.root, commit, path)


def procedure_problems(change: Change, commit: str) -> list[str]:
    """要发布的提交里的发布方案，和事故里那次发布（人确认过，发布和回滚都执行成功过）的比：
    去掉说明字段（DESCRIPTIVE）、变更号换成占位之后完全一样；方案里出现的每条命令直接引用的脚本，在两个提交里内容一样。
    都从提交里读（git show），不读工作区：实际执行的是提交里的那一份。不运行任何东西。"""
    from . import release  # 避免循环导入

    project, inc = change.project, change.status.get("incident") or {}
    resp = inc.get("responsible") or {}
    if resp.get("change") not in project.change_ids():
        return ["找不到事故里那次发布的变更"]
    old = release.load_plan(project.change(resp["change"]), resp["commit"])
    new = release.load_plan(change, commit)
    if not old or not new:
        return ["找不到事故里那次发布的方案，或要发布的提交里的发布方案"]
    before, after = _executable(old, resp["change"]), _executable(new, change.id)
    if before != after:
        show = lambda v: json.dumps(v, ensure_ascii=False, sort_keys=True)[:400]
        return [f"发布方案里引擎会执行或据此行动的内容（除 {'、'.join(DESCRIPTIVE)} 这些说明之外）和事故里那次发布的不同："
                f"现在是 {show(after)}，那次是 {show(before)}"]
    out = []
    for text in sorted(set(_strings(after))):
        script = release.script_path(text)
        if script and (_show(project, resp["commit"], script) is None or _show(project, resp["commit"], script) != _show(project, commit, script)):
            out.append(f"脚本 {script} 在要发布的提交里和事故里那次发布用的不同")
    return out


def attempt_problems(change: Change, rec: dict | None = None, before_release: bool = True, records: list[dict] | None = None) -> list[str]:
    """first_attempt：按策略的决定只用于引擎从头到尾自己走通、第一次尝试发布。不运行任何东西。

    rec 是一条已经记下的按策略的决定（G3 和发布前核对时），没有时是正要做的决定。before_release：判定时和发布之前为真，
    这时还要求事故的结局仍是“修复中”、还没有任何发布或回滚记录；G3 事后核对时为假，只看这条决定是不是记在人介入或作废之后、
    是不是被用于了第二次发布尝试。"""
    from . import incident  # 避免循环导入

    status = change.status
    records = (status.get("approvals") or []) if records is None else records
    out = []
    i = len(records)
    if rec is not None:  # 这条决定在记录里的位置（按内容找：调用方拿到的可能是另一次读出来的副本）
        i = next((k for k in range(len(records) - 1, -1, -1) if records[k] == rec), len(records))
    prior = [r for r in records[:i] if r["stage"] == "deploy"
             and not (rec is not None and r.get("via") == "policy" and r["at"] == rec["at"])]
    if prior:
        what = "、".join(dict.fromkeys(f"{r['by']} 的{ {'approved': '确认', 'rejected': '驳回或撤回', 'superseded': '作废'}.get(r['decision'], r['decision'])}"
                                       for r in prior))
        out.append(f"这个变更在 deploy 阶段之前已经有过记录（{what}）：人介入过、或之前的确认作废过，之后的发布只能由人确认")
    releases = status.get("releases") or []
    if before_release:
        sig = (status.get("incident") or {}).get("signal")
        record = incident.load(change.project, sig) if sig else None
        if record is None or record["outcome"] != "pending":
            out.append(f"事故 {sig} 的结局已经是 {(record or {}).get('outcome')}（{(record or {}).get('reason') or ''}）：交给过人，修复的发布只能由人确认")
        if releases:
            out.append(f"这个变更已经有过 {len(releases)} 条发布或回滚记录：一条按策略的决定只用于一次发布尝试，之后的发布只能由人确认")
    elif rec is not None:
        later = [r for r in records[i + 1:] if r["stage"] == "deploy" and r["artifact"] == "release"]
        attempts = sum(1 for r in releases if r["action"] == "deploy")
        if not later and attempts > 1:
            out.append(f"这条按策略的决定被用于了 {attempts} 次发布尝试：它只对第一次有效")
    return out


def evaluate(change: Change, results=None, commit: str | None = None, rec: dict | None = None) -> list[dict]:
    """在要发布的提交上判定每个条件，按 IDS 的顺序返回。

    先判定不需要运行任何东西的条件（来源、第一次尝试、发布方式没变）；有一条不满足就不再运行闸门和测试，
    其余条件记为没有判定。results 是这个提交上 deploy 阶段的闸门结果，没有时在这里运行。"""
    from . import develop, gates, incident, lanes, workspace  # 避免循环导入

    status = change.status
    commit = commit or workspace.head(change)
    conds = {"engine_incident": _cond("engine_incident", origin_problems(change), "引擎在事故回滚之后自动建立的修复，来源核对一致"),
             "first_attempt": _cond("first_attempt", attempt_problems(change, rec), "没有人介入过，第一次尝试发布"),
             "same_release_procedure": _cond("same_release_procedure", procedure_problems(change, commit) if commit else ["找不到要发布的提交"],
                                             "发布方案里引擎会执行的内容和引用的脚本，和事故里那次发布的相同")}
    wanted = ids(change.project)
    if ISOLATED[0] in wanted:
        conds["isolated"] = _cond("isolated", isolation_problems(change), "检查命令和会话都在通过自检的隔离里运行")
    if not all(c["ok"] for c in conds.values()):
        skipped = {"id": "", "ok": False, "detail": SKIPPED}
        return [conds.get(i) or {**skipped, "id": i} for i in wanted]
    if results is None:
        results = gates.run(change, "deploy")
    rep, messages = incident.reproduction(change)
    conds["reproduced"] = {"id": "reproduced", "ok": rep == "pass", "detail": "；".join(messages)[:1500]}
    failed = [f"{r.id} {r.title}：{'；'.join(r.messages)[:200]}" for r in results if r.status == "fail"]
    tests = status.get("tests") or {}
    if not tests or any(t["status"] != "passing" for t in tests.values()):
        failed.append("登记的测试没有在离开 develop 时由引擎核对通过（V7）")
    if develop.dirty_files(change):
        failed.append("变更的工作区里有未提交的改动")
    if workspace.behind(change):
        failed.append(f"变更分支落后于主干 {change.project.base}")
    conds["gates_passed"] = _cond("gates_passed", failed, "deploy 阶段的闸门全部通过，登记的测试已由引擎核对通过")
    limits = []
    if status["lane"] != "hotfix":
        limits.append(f"通道是 {status['lane']}")
    v = lanes.verify(change)
    if not v["determinable"]:
        limits.append("判定不了改动规模")
    limits += [f"命中升级规则：{e['reason']}" for e in v["escalations"]] + v["violations"]
    conds["within_hotfix_limits"] = _cond("within_hotfix_limits", limits, "改动在 hotfix 的限制之内")
    rollback = [f"R5 {r.title}：{'；'.join(r.messages)[:300]}" for r in results if r.id == "R5" and r.status != "pass"]
    if not any(r.id == "R5" for r in results):
        rollback.append("没有核对发布方案（R5）")
    if not (status.get("incident") or {}).get("rollback", {}).get("ok"):
        rollback.append("这次事故里引擎没有成功回滚过")
    conds["rollback_ready"] = _cond("rollback_ready", rollback, "回滚命令和脚本齐全，事故里已经成功回滚过一次")
    return [conds[i] for i in wanted]


def record(change: Change, status: dict, conditions: list[dict], commit: str) -> None:
    """记下引擎按策略做的发布确认。和人的确认一样记两条（发布方案、提交），但没有签名，带着依据。"""
    snap = snapshot(change.project)
    policy = {"hash": digest(snap), "snapshot": snap, "conditions": conditions}
    plan = change.path("deploy-plan.yaml")
    at = now()
    comment = f"按 auto_release 策略自动确认发布（事故 {status['incident']['signal']}）"
    common = {"stage": "deploy", "decision": "approved", "by": "engine", "at": at, "comment": comment, "via": "policy", "policy": policy}
    if plan.is_file():
        status["approvals"].append({**common, "artifact": "deploy-plan.yaml", "sha256": sha256(plan)})
    status["approvals"].append({**common, "artifact": "release", "commit": commit,
                                "sha256": hashlib.sha256(commit.encode()).hexdigest()})


def record_problem(change: Change, rec: dict, records: list[dict]) -> str | None:
    """一条按策略记下的发布确认能不能当真（G3）。只做不运行测试的核对；发布前的完整核对在 recheck。"""
    project = change.project
    if rec["decision"] != "approved":
        return f"策略只会确认发布，不会记为 {rec['decision']}"
    if rec["stage"] != "deploy" or rec["artifact"] not in ARTIFACTS:
        return "策略只会确认发布"
    if rec.get("by") != "engine" or rec.get("signed"):
        return "按策略的决定由引擎记下，不是人的批准，不带签名"
    policy = rec.get("policy") or {}
    snap = policy.get("snapshot")
    if not isinstance(snap, dict) or digest(snap) != policy.get("hash"):
        return "记录里的策略和它的摘要对不上"
    # 条件：原有的七个一条不少；记录说要求隔离（第 26 节之后的默认）时还要有 isolated。没有 require_isolation 的是之前的记录
    wanted = IDS + ([ISOLATED[0]] if snap.get("require_isolation", False) is not False else [])
    if snap.get("incident_hotfix") is not True or snap.get("conditions") != wanted:
        return "记录里的策略没有开启自动发布，或条件不全"
    conds = policy.get("conditions") or []
    if [c.get("id") for c in conds] != wanted or not all(c.get("ok") is True for c in conds):
        return "记录里的条件不全，或有没满足的条件"
    # 策略后来改了不让记录失效（它是按当时的策略做的决定）；还没发布的，发布之前 recheck 按现在的策略重新判定
    problems = origin_problems(change)
    if problems:
        return "来源核对不过：" + "；".join(problems)
    problems = attempt_problems(change, rec, before_release=False, records=records)
    if problems:
        return "不是第一次、没人介入过的发布尝试：" + "；".join(problems)
    if rec["artifact"] == "release":
        if not rec.get("commit") or hashlib.sha256(rec["commit"].encode()).hexdigest() != rec["sha256"]:
            return "记录的提交和哈希对不上"
        return None
    pair = next((r for r in records if r.get("via") == "policy" and r["artifact"] == "release" and r["at"] == rec["at"]), None)
    if pair is None:
        return "没有和它同时记下的发布确认"
    found = git_show(project.root, pair["commit"], f"changes/{change.id}/deploy-plan.yaml")
    if found is None or hashlib.sha256(found).hexdigest() != rec["sha256"]:
        return "记录的发布方案不是被确认的提交里的那一份"
    return None


def recheck(change: Change, rec: dict) -> list[str]:
    """发布之前：先核对不需要运行任何东西的（策略没改、工作区在被确认的提交上、来源、第一次尝试、发布方式没变），
    都满足了才在要发布的提交上重新运行 deploy 闸门和复现测试，把其余条件判定一遍。返回不满足的原因。"""
    from . import workspace  # 避免循环导入

    problems = []
    if not enabled(change.project):
        problems.append("主检出的 aipm.yaml 现在没有开启 auto_release.incident_hotfix")
    if (rec.get("policy") or {}).get("hash") != digest(snapshot(change.project)):
        problems.append("策略在决定之后改过")
    if workspace.head(change) != rec.get("commit"):
        problems.append("变更的工作区不在被确认的提交上")
    if problems:
        return problems
    return [f"{c['id']}：{c['detail']}" for c in evaluate(change, None, rec["commit"], rec) if not c["ok"]]
