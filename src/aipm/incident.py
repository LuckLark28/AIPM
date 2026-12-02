"""事故之后：自动回滚成功后由引擎建立修复变更，核对复现测试，跟踪到修复上线并确认可用。

一次事故（健康探测或监控项判定、由某次发布引起）的后续记在状态分支的 health/followups/<信号>.json 里，
和 health/incidents.jsonl（发现到恢复）分开存：后者只追加，这里随修复的进展更新。aipm health report 把两者合在一起，
对照 1 小时的修复目标（monitoring.health.targets.fix_minutes）。

结局只有四种，每次事故最后一定落在其中一种：
- pending：引擎正在自动修复（修复变更还在进行）。
- fixed：修复发布上线，发布之后探测确认可用。
- handed_to_human：自动修复没有走通（复现不了、修不好、修复的发布又出事故、回滚失败、回滚后仍不可用、没开启……），原因写明。
- infrastructure：不是哪次发布引起的，不回滚、不修复，交给人。

规则见 docs/design/02-engine.md 第 17 节。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import checks, proc, steps
from .maintain import parse_time, project_lock
from .repo import Change, Project, command_env, git, now, remove, write_text

DEFAULTS = {"enabled": False, "reproduce_attempts": 2, "fix_attempts": 3, "max_auto_fixes_per_change": 1}
FINAL = ("fixed", "handed_to_human", "infrastructure")


def settings(project: Project) -> dict:
    """monitoring.incident_fix。没有这一节的旧配置不自动修复：开启要明确写 enabled: true。"""
    return {**DEFAULTS, **((project.config.get("monitoring") or {}).get("incident_fix") or {})}


def _dir(project: Project) -> Path:
    return project.state_root / "health" / "followups"


def load(project: Project, signal: str) -> dict | None:
    path = _dir(project) / f"{signal}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def save(project: Project, record: dict) -> dict:
    """事故的后续记录唯一的写入途径。流转记录在这里产生：判定时记下内容，之后记每次变化（回滚、恢复、建立修复、上线、确认、交给人）。"""
    from . import history  # 避免循环导入

    path = _dir(project) / f"{record['signal']}.json"
    before = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    refs = history._refs(changes=[record.get("change"), record.get("fix_change")], commits=record.get("commit"))
    history.save(project, path, json.dumps(record, ensure_ascii=False, indent=2),
                 history.object_events("followup", record["signal"], before, record, refs=refs))
    return record


def records(project: Project) -> list[dict]:
    d = _dir(project)
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("SIG-*.json"), key=_by_number)] if d.is_dir() else []


def _by_number(p: Path):
    """按编号排（SIG-0010 在 SIG-0009 之后；编号的位数可能不一样）。"""
    digits = p.stem.split("-", 1)[1]
    return (int(digits) if digits.isdigit() else 0, p.stem)


def for_fix(project: Project, change_id: str) -> dict | None:
    """这个变更是哪次事故的修复。"""
    return next((r for r in records(project) if r.get("fix_change") == change_id), None)


def history_engine(reason: str):
    from . import history  # 避免循环导入
    return history.engine(reason)


def log(project: Project, type: str, **fields) -> None:
    from . import agents  # 避免循环导入
    agents.log_event(project, type, **fields)


def open_record(project: Project, *, signal: str, kind: str, source: str, change: str | None, commit: str | None,
                detected_at: str, detail: str, released_at: str | None = None, rule: dict | None = None,
                why: str | None = None) -> dict:
    """事故判定的那一刻建立后续记录。基础设施故障当场就有结局：交给人，不修复。

    attempts：逐个回滚的进度（第 25 节），每一次回滚要回滚哪个发布、结果、回滚之后恢复了没有；中断之后从这里接着做。
    change、commit 先是第一个嫌疑（线上的那次发布），逐个回滚之后恢复了，改成回滚它之后恢复的那一次。"""
    record = {"signal": signal, "kind": kind, "source": source, "change": change, "commit": commit, "released_at": released_at,
              "detected_at": detected_at, "detail": detail[:500], "rollback": None, "first_rollback_at": None,
              "recovered_at": None, "attribution": rule, "attempts": [], "alerted_at": None, "fix_creating": None,
              "fix_change": None, "fix_created_at": None, "fix_released_at": None, "fix_release_via": None,
              "fix_confirmed_at": None, "outcome": "pending", "cause": None, "reason": None, "handed_at": None,
              "notified": None, "later_incidents": []}
    if kind == "infrastructure":
        record.update(outcome="infrastructure", cause="infrastructure", handed_at=detected_at,
                      reason=f"不是哪次发布引起的（{why or '线上的版本已经稳定运行超过归因时限，或引擎没有记录过发布'}）：不回滚、不修复，交给人")
    save(project, record)
    log(project, "incident", incident=signal, change=change, kind=kind, source=source, commit=commit, at=detected_at)
    return record


# ---------- 判定事故：先写开始记录，中断之后接着做（第 25.1 节） ----------
# 事故信号、健康探测的“进行中的事故”、后续记录、告警是几次分开的写入。先把要写的全部内容（连同预先定好的信号编号）
# 写进 health/starting/<信号>.json，再逐项写；每一项写之前先看是不是已经写过了。中断之后下一次 health check、
# monitor run 从开始记录接着写完，不会少一项，也不会多建一条信号。

def _starting_dir(project: Project) -> Path:
    return project.state_root / "health" / "starting"


def starting(project: Project) -> list[dict]:
    d = _starting_dir(project)
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("SIG-*.json"))] if d.is_dir() else []


def begin(project: Project, *, source: str, kind: str, change: str | None, commit: str | None, released_at: str | None,
          detected_at: str, first_failure_at: str, detail: str, summary: str, monitor: str | None = None,
          rule: dict | None = None, why: str | None = None) -> dict:
    """判定了一次事故：记下信号、（健康探测的）进行中的事故、后续记录，运行 on_incident。返回后续记录。"""
    from . import maintain  # 避免循环导入

    with project_lock(project):
        sig = maintain.new_id(project, "SIG")  # 信号还没写，编号先占住（开始记录也算已用的编号）
        journal = {"signal": sig, "source": source, "kind": kind, "change": change, "commit": commit, "released_at": released_at,
                   "detected_at": detected_at, "first_failure_at": first_failure_at, "detail": detail[:500],
                   "summary": summary, "monitor": monitor, "rule": rule, "why": why, "at": now()}
        write_text(_starting_dir(project) / f"{sig}.json", json.dumps(journal, ensure_ascii=False, indent=2))
    steps.reached("journal")
    return finish_begin(project, journal)


def finish_begin(project: Project, j: dict) -> dict:
    """按开始记录把判定事故的几项写完（已经写过的跳过）。begin 和中断之后的接着做都走这里。"""
    from . import health, maintain  # 避免循环导入

    sig = j["signal"]
    if not (project.state_root / "signals" / f"{sig}.yaml").is_file():
        maintain.ingest(project, type="incident", source=j["source"], change=j["change"], monitor=j.get("monitor"),
                        severity="high", at=j["detected_at"], summary=j["summary"], id=sig)
    steps.reached("signal")
    if j["source"] == "health":
        if health.open_incident(project) is None:
            release = {"change_id": j["change"], "at": j["released_at"], "commit": j["commit"]} if j["kind"] == "change" else None
            health.start_incident(project, j["first_failure_at"], j["detected_at"], j["detail"], release, sig)
        steps.reached("open")
    record = load(project, sig) or open_record(
        project, signal=sig, kind=j["kind"], source=j["source"], change=j["change"], commit=j["commit"],
        detected_at=j["detected_at"], detail=j["detail"], released_at=j.get("released_at"), rule=j.get("rule"), why=j.get("why"))
    steps.reached("followup")
    if not record.get("alerted_at"):
        maintain.notify_incident(project, [sig])  # 告警在回滚之前：人先知道，引擎接着回滚
        steps.reached("alerted")
        record = update(project, sig, alerted_at=now()) or record
    remove(_starting_dir(project) / f"{sig}.json")
    return record


def update(project: Project, signal: str, **fields) -> dict | None:
    with project_lock(project):
        record = load(project, signal)
        if record is None:
            return None
        record.update(fields)
        return save(project, record)


def hand_over(project: Project, signal: str, cause: str, reason: str, change_id: str | None = None) -> dict | None:
    """自动修复走不下去：结局记为交给人，写明原因，用 on_urgent 通知一次。已经有结局的不改（第一个结局为准）。"""
    record = load(project, signal)
    if record is None or record["outcome"] in FINAL:
        return record
    record = update(project, signal, outcome="handed_to_human", cause=cause, reason=reason[:900], handed_at=now())
    log(project, "handed_to_human", incident=signal, change=change_id or record.get("fix_change") or record.get("change"),
        cause=cause, why=reason[:300])
    if not record.get("notified"):
        ok = notify_urgent(project, change_id or record.get("fix_change") or record.get("change"), signal,
                           f"事故 {signal} 的自动修复交给人：{reason}")
        update(project, signal, notified={"at": now(), "ok": ok})
    original = record.get("change")
    if original and original in project.change_ids():
        with history_engine(f"事故 {signal} 的自动修复交给人"), project.change(original).locked_status() as status:
            if status["state"] == "blocked":
                status["blocked_reason"] = (f"已回滚（事故 {signal}），自动修复交给人：{reason}"[:900] +
                                            "。下一步由人决定：查明原因后 aipm resume（人确认过的发布确认仍然有效时回到等待发布，"
                                            "否则回到 deploy 重新确认；按策略的确认不会再用），或 aipm regress / aipm cancel")
    return record


def notify_urgent(project: Project, change_id: str | None, signal: str | None, reason: str) -> bool | None:
    """运行 monitoring.on_urgent（通知值班的人、或启动处理）。没有配置返回 None。确定性脚本，不经过 AI。"""
    hook = (project.config.get("monitoring") or {}).get("on_urgent")
    if not hook:
        return None
    try:  # 它可能有意在后台接着处理（例如启动调度器），正常结束时不清理，只在超时时结束整个进程组
        r = proc.run(hook, cwd=project.root, timeout=600, reap=False,
                     env=command_env(project, AIPM_URGENT_CHANGE=change_id or "", AIPM_URGENT_SIGNAL=signal or "",
                                     AIPM_URGENT_REASON=reason[:2000]))
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def auto_fixes_for(project: Project, change_id: str) -> int:
    """同一个变更的发布引起的事故，引擎已经自动发起过几次修复。"""
    return sum(1 for r in records(project) if r.get("change") == change_id and r.get("fix_change"))


def start_commit(project: Project, bad: str) -> tuple[str, bool]:
    """修复从哪里开始：回滚之后主干仍包含出问题的提交时从主干切出；主干被回滚命令退回去了，就从出问题的提交切出，
    这样修复是“原来的改动加上修正”，发布时快进主干、重新带上原来的改动。返回（起点，主干是否仍包含它）。"""
    trunk = git(project.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{project.base}^{{commit}}")
    contains = bool(trunk) and git(project.root, "merge-base", "--is-ancestor", bad, trunk) is not None
    return (trunk if contains else bad), contains


def evidence_lines(status: dict) -> list[str]:
    """修复变更的证据，原样带给每个角色。"""
    inc = status.get("incident") or {}
    if not inc:
        return []
    r = inc["responsible"]
    rb = inc["rollback"]
    return [
        f"这是引擎为事故 {inc['signal']} 自动建立的修复（{inc['detected_at']} 判定）。",
        f"探测失败的内容：{inc['probe']}",
        f"该负责的发布：{r['change']} 在 {r['released_at']} 发布的提交 {r['commit']}（出问题的提交）",
        f"回滚：{'成功' if rb['ok'] else '失败'}（{rb['by']}，{rb['at']}）。{rb['detail'][:300]}",
        ("修复从主干切出：回滚之后主干仍包含出问题的提交" if inc["trunk_had_bad_commit"] else
         f"修复从出问题的提交 {r['commit'][:10]} 切出：回滚命令把主干退回了发布之前，这次修复发布时会把原来的改动连同修正一起带上线"),
        "要求：先写一个能复现这个故障的测试（登记为 TS-01，baseline: fail）。引擎会在出问题的提交上运行它，必须失败；修复之后必须通过。"
        "复现不了的，不要硬写一个与故障无关的测试：几次核对不过后交给人。",
    ]


# ---------- 复现测试：在出问题的提交上失败，修复后通过（闸门 V9） ----------

def reproduction(change: Change, suite_passed: bool | None = None, findings: list[dict] | None = None) -> tuple[str, list[str]]:
    """返回（pass | fail，说明）。针对某个测试的说明以它的 ID 开头，调度器据此退回给写它的角色。

    在出问题的那个提交的完整内容上，放上这次登记的测试文件，运行 commands.test_report：
    登记为改动之前会失败（baseline: fail，hotfix 的默认）的测试，必须有用例、而且失败了；跑不起来（结果里没有它的用例）不算复现。
    在变更的工作区里（修复之后）同一批用例必须都通过。

    出问题的提交上是“必须失败”的核对，按“稳定才算数”（02-engine.md 19.3）：运行 1 + flaky_tests.reruns 次，
    每次都失败才算复现，每次都通过才算没复现，有失败有通过算不稳定（不算复现，也不说没复现，退回写它的角色）。
    suite_passed、findings 的意思同 evidence.check。"""
    from . import evidence  # 避免循环导入

    inc = change.status.get("incident")
    if not inc:
        return "pass", ["不是引擎为事故自动建立的修复，不适用"]
    trace = change.trace or {}
    tests = [t for t in trace.get("tests") or [] if evidence.expectation(t, trace) == "fail"]
    if not tests:
        return "fail", ["还没有登记复现测试：trace.yaml 的 tests 里没有改动之前应当失败的测试（hotfix 的范围由 aipm hotfix scope 划定）"]
    if not (change.project.config.get("commands") or {}).get("test_report"):
        return "fail", ["aipm.yaml 没有配置 commands.test_report：引擎没法在出问题的提交上核对复现测试，交给人"]
    root, bad = change.workspace, inc["responsible"]["commit"]
    if git(root, "rev-parse", "--verify", "--quiet", f"{bad}^{{commit}}") is None:
        return "fail", [f"出问题的提交 {bad[:10]} 在仓库里找不到，没法核对复现测试"]
    paths = list(dict.fromkeys(t["path"] for t in tests))
    missing = [t for t in tests if not (root / t["path"]).is_file()]
    if missing:
        return "fail", [f"{t['id']}：复现测试文件 {t['path']} 不存在" for t in missing]
    head = git(root, "rev-parse", "HEAD")
    fixed, error = evidence.run(change, root, paths, where="变更的工作区（修复之后）")
    if fixed is None:
        return "fail", [f"在修复后的代码上运行复现测试出错：{error}"]
    if "failed" in fixed.values():  # 修复还没做好是 dev 的事（V2），不退回写测试的角色；V2 过了却没过的，重跑区分偶发
        return evidence._rerun_now(change, root, paths, fixed, suite_passed, tests, findings, "V9", head)
    with tempfile.TemporaryDirectory(prefix="aipm-reproduce-") as tmp:
        tree = Path(tmp) / "tree"
        if not checks.export(change.project, root, bad, tree, change=change, purpose="V9 出问题的提交"):
            return "fail", [f"摆不出出问题的提交 {bad[:10]} 的内容"]
        for rel in paths:
            (tree / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / rel, tree / rel)
        brokens, error = evidence.repeat(change, tree, paths, evidence.times(change), where="出问题的提交")
    if brokens is None:
        return "fail", [f"{tests[0]['id']}：在出问题的提交 {bad[:10]} 上运行复现测试出错：{error}"]
    errors = []
    registered = evidence.registry(change)  # 用例按唯一编号认（审查报告 G3）：同一个文件里以前交付的同号测试不会被当成复现测试
    for t in tests:
        reg = evidence.find(change, t["id"])
        after, rivals = evidence.Matcher(registered, fixed, fixed.files, paths).cases(reg, fixed) if reg else ([], [])
        seen = sorted({k for broken in brokens for k in broken})
        files = {k: f for broken in brokens for k, f in getattr(broken, "files", {}).items()}
        before = evidence.Matcher(registered, seen, files, paths).cases(reg, seen)[0] if reg else []
        names = lambda keys: "、".join(k.split("::", 1)[1] for k in keys[:5])
        if not after:
            errors.append(evidence.missing_line(change, reg, rivals) if reg else f"{t['id']}：登记得不完整，认不出它的用例")
        elif any(fixed[k] != "passed" for k in after):
            errors.append(f"{t['id']}：修复之后有用例被跳过了：{names([k for k in after if fixed[k] != 'passed'])}")
        # 一次运行里有用例失败，这次就算失败；结果里没有它的用例（跑不起来）不算失败
        failed, passed = evidence.outcomes(brokens, before, lambda broken, ks: any(broken.get(k) == "failed" for k in ks))
        ran = sum(1 for broken in brokens if any(k in broken for k in before))
        if not before or not ran:
            errors.append(f"{t['id']}：在出问题的提交 {bad[:10]} 上跑不起来（结果里没有它的用例），不算复现。"
                          "复现测试只能依赖出问题的提交里已有的东西，断言故障表现出来的行为")
        elif failed and passed:
            errors.append(evidence.unstable_line(t["id"], f"出问题的提交 {bad[:10]} ", failed, passed,
                                                 "。不算复现，也不算没复现：复现测试要在出问题的提交上每次都失败"))
            if findings is not None:
                findings.append({"gate": "V9", "test": evidence.qualified(change.id, t["id"]), "file": t["path"], "commit": bad,
                                 "failed": failed, "passed": passed, "own": True, "verdict": "sent_back", "where": "出问题的提交"})
        elif not failed:
            errors.append(f"{t['id']}：在出问题的提交 {bad[:10]} 上也通过了（{names(before)}"
                          + (f"，运行了 {passed} 次" if passed > 1 else "") + "），没有复现故障。"
                          f"对照事故的证据（{inc['probe'][:200]}）写出在那个提交上会失败的断言")
    if errors:
        return "fail", errors
    return "pass", [f"复现测试在出问题的提交 {bad[:10]} 上失败、在修复后通过：{'、'.join(t['id'] for t in tests)}"]


# ---------- 修复上线和确认 ----------

def released(project: Project, change: Change, at: str, via: str) -> None:
    record = for_fix(project, change.id)
    if record and not record.get("fix_released_at"):
        update(project, record["signal"], fix_released_at=at, fix_release_via=via)
    if record:
        log(project, "fix_released", incident=record["signal"], change=change.id, via=via, at=at)


def confirm(project: Project, change_id: str, at: str) -> list[str]:
    """修复发布之后探测正常：事故的结局记为已修复，被回滚的原变更由引擎收尾。"""
    record = for_fix(project, change_id)
    if record is None or record.get("fix_confirmed_at") or not record.get("fix_released_at"):
        return []
    took = (parse_time(at) - parse_time(record["detected_at"])).total_seconds()
    fields = {"fix_confirmed_at": at, "seconds_to_fix": took}
    if record["outcome"] == "pending":
        fields["outcome"] = "fixed"
    update(project, record["signal"], **fields)
    log(project, "fix_confirmed", incident=record["signal"], change=change_id, at=at, seconds_to_fix=took)
    notes = [f"修复 {change_id} 上线后探测正常：事故 {record['signal']} 从判定到修复上线 {took / 60:.1f} 分钟"]
    return notes + close_original(project, record)


def confirm_pending(project: Project, at: str) -> list[str]:
    """探测正常时：已经发布、还没确认的修复，线上就是它的，确认可用。"""
    from . import health  # 避免循环导入

    live = health.live_release(project)
    notes = []
    for r in records(project):
        if r.get("fix_change") and r.get("fix_released_at") and not r.get("fix_confirmed_at") \
                and live and live["change_id"] == r["fix_change"]:
            notes += confirm(project, r["fix_change"], at)
    return notes


def _after_deploy(change: Change) -> tuple[str, bool]:
    """deploy 之后的阶段和状态：有 maintain 阶段的进入观察，没有的就完成。"""
    stages = change.lane["stages"]
    i = stages.index("deploy") if "deploy" in stages else len(stages) - 1
    return (stages[i + 1], False) if i + 1 < len(stages) else (stages[i], True)


def close_original(project: Project, record: dict) -> list[str]:
    """修复（原来的改动加上修正）上线了：被回滚、停在 deploy 的原变更跟着算已发布。有 maintain 阶段的进入观察，没有的完成。"""
    original = record.get("change")
    if not original or original not in project.change_ids():
        return []
    change = project.change(original)
    why = f"事故 {record['signal']} 的修复 {record.get('fix_change')} 上线并确认可用，{original} 的改动随之重新上线，引擎收尾"
    with history_engine(why), change.locked_status() as status:
        if status["stage"] != "deploy" or status["state"] != "blocked":
            return []
        stage, done = _after_deploy(change)
        status["stage"], status["state"], status["blocked_reason"] = stage, "done" if done else "in_progress", None
    log(project, "original_closed", incident=record["signal"], change=original, fix=record["fix_change"])
    return [f"{original} 的改动随修复 {record['fix_change']} 重新上线，引擎已收尾：" + ("变更完成" if done else f"进入 {stage} 阶段")]


def after_rollback(project: Project, change: Change, signal: str | None = None) -> list[str]:
    """一个修复被回滚了：原来的改动也随之下线。已经被引擎收尾的原变更重新打开，停在 deploy，交给人。"""
    record = for_fix(project, change.id)
    if record is None:
        return []
    original = record.get("change")
    notes = []
    if original and original in project.change_ids():
        from . import handoff  # 避免循环导入

        with history_engine(f"修复 {change.id} 被回滚，{original} 的改动随之下线"), project.change(original).locked_status() as status:
            if status["state"] not in ("cancelled", "blocked"):
                handoff.pause(project, original, f"随修复 {change.id} 一起被回滚：线上已退回 {original} 发布之前的版本。下一步由人决定",
                              status=status, gate=handoff.ROLLBACK, stage="deploy", signal=signal,
                              quote=f"事故 {record['signal']} 的修复 {change.id} 被回滚",
                              states=("in_progress", "awaiting_approval", "awaiting_release", "awaiting_evaluation", "done"))
                notes.append(f"{original} 的改动随修复 {change.id} 一起下线，已重新打开并暂停")
    return notes


def sync(project: Project) -> list[str]:
    """修复变更停下来了（暂停、取消）：事故的结局记为交给人。调度器每一轮、健康探测每一次都会核对，修复卡住时不空转。"""
    notes = []
    for r in records(project):
        if r["outcome"] != "pending" or not r.get("fix_change") or r["fix_change"] not in project.change_ids():
            continue
        status = project.change(r["fix_change"]).status
        if status["state"] == "blocked":
            hand_over(project, r["signal"], "fix_blocked", f"修复变更 {r['fix_change']} 停下来了：{status['blocked_reason']}")
            notes.append(f"事故 {r['signal']} 的修复 {r['fix_change']} 停下来了，交给人")
        elif status["state"] == "cancelled":
            hand_over(project, r["signal"], "fix_cancelled", f"修复变更 {r['fix_change']} 被取消")
            notes.append(f"事故 {r['signal']} 的修复 {r['fix_change']} 被取消，交给人")
    return notes


def timeline(project: Project, signal: str) -> list[dict]:
    """从埋点还原一次事故：告警 → 回滚 → 建立修复变更 → 复现 → 修复 → 发布 → 确认（或交给人）。"""
    from . import agents  # 避免循环导入

    record = load(project, signal) or {}
    fix = record.get("fix_change")
    rows = []
    for e in agents.events(project):
        if e.get("incident") == signal or (fix and e.get("change") == fix and e.get("type") in ("release_decision", "release", "reproduction", "fix_developed")):
            rows.append({k: e.get(k) for k in ("at", "type", "change", "ok", "cause", "why", "via") if e.get(k) is not None})
    return rows

