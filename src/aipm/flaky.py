"""测试的偶发失败（审查报告 C6）：同一个提交上失败过、重跑又通过了的测试。

测试只跑一次就定结论时，一个时过时不过的测试会把 dev 反复退回，直到返工次数用完。这里在失败时于同一个提交、
同一个工作区里重跑，区分稳定失败和偶发失败，并按归属处理偶发的那些（规则见 docs/design/02-engine.md 19.3）：

- 稳定失败的测试永远不会被判成偶发：重跑之后测试命令一次都没有通过，就按失败处理（和以前一样）。
  重跑次数和总时间有上限（aipm.yaml 的 flaky_tests.reruns、max_seconds）。
- 这次变更自己新写或改过的测试偶发失败，是这次变更的问题：退回写它的角色（deploy 阶段没有写测试的角色，交给人），不放过。
- 以前就有的测试偶发失败：不退回，记录下来、发提醒给人，变更继续；同一个测试偶发的次数超过 flaky_tests.max_per_test 后不再放过，交给人。
- 分不清是哪个测试（测试命令没有写出逐个用例的结果）：不放过，交给人。

每一次判定都记进变更的 status.yaml（flaky）和流转记录（type: flaky），aipm status、aipm stats 里看得到。
只有引擎据以行动的闸门运行（history.gate_purpose）才记；aipm check、调度器决定启动谁时只算不记。

“必须失败”的核对（V7 在改动之前的代码上、V9 在出问题的提交上）不用这里的规则，见 evidence.repeat 和 19.3：
在同一份代码上运行 1 + reruns 次，每次都失败才算失败，每次都通过才算通过，有失败有通过算“不稳定”（测试本身不可靠，退回写它的角色）。
发布后检查、健康探测不重跑：它们有自己的阈值，失败照旧回滚。
"""
from __future__ import annotations

import time

from . import permissions, units
from .repo import Change, Project, git, now, origin_commit

DEFAULTS = {"reruns": 2, "max_seconds": 900, "max_per_test": 2}
WHOLE = "*"  # 没有逐个用例的结果时，记录里的“测试”
TAG = "[偶发]"  # 提醒信号的摘要以它开头，同一个测试已有没处理的提醒时不再另发


def settings(project: Project) -> dict:
    conf = {**DEFAULTS, **((project.config.get("flaky_tests") or {}))}
    return {"reruns": max(0, int(conf["reruns"])), "max_seconds": max(0, float(conf["max_seconds"])),
            "max_per_test": max(0, int(conf["max_per_test"]))}


# ---------- 运行 ----------

def _read(report: str | None) -> tuple[dict[str, str] | None, dict[str, str]]:
    """逐用例结果（JUnit XML 或约定的 JSON）→ （{用例: passed | skipped | failed}，{用例: 文件}）。文件来自结果里写了的（有的框架写）。"""
    from . import evidence  # 避免循环导入

    cases = evidence.parse_report(report)
    return (None, {}) if cases is None else (dict(cases), dict(cases.files))


def run_suite(change: Change) -> list[dict]:
    """运行测试命令；失败时在同一个提交上重跑，直到通过、次数或时间用完。返回每一次运行：{ok, note, cases, files, seconds}。

    第一次可以复用这个进程里同一个提交上的结果（checks.run）；重跑每次都真的运行，不然重跑就没有意义。"""
    from . import develop  # 避免循环导入

    conf = settings(change.project)
    runs: list[dict] = []
    started = time.time()
    while True:
        clock = time.time()
        ok, note, report = develop.run_tests(change, reuse=not runs)
        cases, files = _read(report)
        runs.append({"ok": ok, "note": note, "cases": cases, "files": files, "seconds": round(time.time() - clock, 1)})
        if ok or len(runs) > conf["reruns"] or time.time() - started >= conf["max_seconds"]:
            return runs


# ---------- 归属 ----------

def _test_files(change: Change) -> list[str]:
    config = change.project.config
    globs = permissions.named(config, "unit_tests") + permissions.named(config, "e2e_tests")
    listed = (git(change.workspace, "ls-files", "-z") or "").split("\0")
    return [f for f in listed if permissions.matches(f, globs)]


def case_file(key: str, files: dict[str, str], known: list[str]) -> str | None:
    """用例在哪个测试文件里：JUnit 写了 file 就用它；否则按 classname 对路径（pytest 的写法：tests.unit.test_x.TestY）。"""
    if key in files:
        return files[key]
    classname = key.split("::", 1)[0].replace(".", "/")
    for path in sorted(known, key=len, reverse=True):
        stem = path.rsplit(".", 1)[0]
        if classname == stem or classname.startswith(stem + "/"):
            return path
    return None


def _own(change: Change, key: str, path: str | None, match=None) -> tuple[bool | None, str | None, str | None]:
    """（是不是这次变更自己新写或改过的测试，登记的测试的唯一编号，写它的工作单元）。分不清时第一项是 None。

    用例属于哪个登记的测试按唯一编号认（evidence.Matcher，审查报告 G3）：这次变更登记的测试算这次变更的；
    以前交付的测试的用例，所在的文件没被这次变更改过就是以前的测试；其余的，这次变更改过的测试文件里的用例算这次变更的。"""
    from . import evidence  # 避免循环导入

    trace = change.trace or {}
    task_of = {t["id"]: t.get("task") for t in trace.get("tests") or []}
    owned, _ = match.owners(key, path) if match else ([], [])
    for r in owned:
        if r.change == change.id:
            found = units.of_task(trace, task_of.get(r.id))
            return True, r.qid, found.id if found else None
    if path is None:
        return None, owned[0].qid if owned else None, None
    base = origin_commit(change.status)  # 从起点算：退回再回来时第一轮改过的文件也是这次变更的
    diff = git(change.workspace, "diff", "--name-only", "-z", base, "HEAD") if base else None
    if diff is None:  # 判定不了这次变更改过哪些文件：分不清，不能当成“以前的测试”放过（审查报告 G6）
        return None, None, None
    touched = {f for f in diff.split("\0") if f}
    earlier = owned[0].qid if owned else None
    if path not in touched:
        return False, earlier, None
    found = [u for u in units.with_tasks(trace) if any(permissions.matches(path, t.get("scope") or []) for t in units.tasks(trace, u.id))]
    writers = [u.id for u in found if u.verifies] or [u.id for u in found]
    return True, earlier, writers[0] if writers else None


def seen_before(project: Project, test: str, case: str | None = None) -> int:
    """这个测试以前被判为偶发过几次（全部变更的记录）。只读状态文件，不读流转记录。
    test 是登记的测试的唯一编号（CHG-0003:TS-01）或用例；记录里的 case 是用例。旧的记录只有用例，也按用例认。"""
    if test == WHOLE:
        return 0
    names = {test, case} - {None}
    return sum(1 for cid in project.change_ids() for f in project.change(cid).status.get("flaky") or []
               if f["test"] in names or f.get("case") in names)


# ---------- V2、R1 ----------

def suite_result(change: Change, gate: str, title: str):
    """运行测试命令（重跑区分偶发），给出 V2 或 R1 的结论。失败归谁写在 Result.owned 里，要记下来的写在 Result.findings 里。"""
    from .gates import Result  # 避免循环导入

    runs = run_suite(change)
    first, last = runs[0], runs[-1]
    if first["ok"]:
        return Result(gate, title, "pass", [first["note"]])
    if not last["ok"]:  # 一次都没有通过：稳定失败，和以前一样
        note = first["note"]
        if len(runs) > 1:
            steady = _always_failed(runs)
            note += (f"\n同一个提交上又重跑了 {len(runs) - 1} 次，都失败，按稳定失败处理"
                     + (f"（每次都失败的用例：{'、'.join(k.split('::', 1)[-1] for k in steady[:5])}）" if steady else ""))
        r = Result(gate, title, "fail", [note])
        if gate == "V2":
            r.owned = _stable_owners(change, runs, note)
        return r
    return _flaky_result(change, gate, title, runs)


def _stable_owners(change: Change, runs: list[dict], note: str) -> dict[str, list[str]] | None:
    """稳定失败落到哪些实现类的工作单元上（审查报告 G1）：每次都失败的用例都认得出是这次变更登记的测试时，
    退回任务覆盖了这些测试所验证的验收标准的实现类单元；认不出（没有逐用例结果、失败的是以前的测试或没登记的用例）时
    返回 None，按 gates.OWNERS 交给全部实现类的单元（owners._suite）。"""
    from . import evidence, owners  # 避免循环导入

    steady = _always_failed(runs)
    if not steady:
        return None
    files = {k: f for r in runs for k, f in (r.get("files") or {}).items()}
    match = evidence.Matcher(evidence.registry(change), steady, files)
    verifies = {t["id"]: set(t.get("verifies") or []) for t in (change.trace or {}).get("tests") or []}
    acs: set[str] = set()
    for key in steady:
        own = [r for r in match.owners(key, case_file(key, files, _test_files(change)))[0] if r.change == change.id]
        if not own:
            return None
        acs |= {a for r in own for a in verifies.get(r.id, ())}
    found = owners.implementers(change, acs)
    return {f"unit:{u}": [note] for u in found} or None


def _always_failed(runs: list[dict]) -> list[str]:
    reported = [r["cases"] for r in runs if r["cases"] is not None]
    if not reported:
        return []
    return sorted(k for k in reported[0] if all(c.get(k) == "failed" for c in reported))


def _flaky_result(change: Change, gate: str, title: str, runs: list[dict]):
    """测试命令失败过、重跑又通过了。按用例分出偶发的那些，按归属处理。"""
    from .gates import Result  # 避免循环导入

    project, conf = change.project, settings(change.project)
    head = git(change.workspace, "rev-parse", "HEAD")
    failed_runs = [r for r in runs if not r["ok"]]
    where = "变更的工作区（同一个提交）"
    tally: dict[str, list[int]] = {}
    files: dict[str, str] = {}
    for r in runs:
        files.update(r["files"])
        if r["cases"] is None:
            continue
        for k, state in r["cases"].items():
            entry = tally.setdefault(k, [0, 0])
            if state == "failed":
                entry[0] += 1
            elif state == "passed":
                entry[1] += 1
    if not runs[-1]["cases"]:  # 通过的那次没写结果：退出码 0，所有用例都算通过了一次
        for entry in tally.values():
            entry[1] += 1
    flaky = {k: v for k, v in tally.items() if v[0]}
    counts = f"测试命令运行了 {len(runs)} 次，前 {len(failed_runs)} 次失败、最后一次通过"
    if not flaky:  # 失败的那几次没有写出逐个用例的结果：分不清是哪个测试，不能悄悄放过
        msg = (f"{counts}（同一个提交 {(head or '')[:10]}），但测试命令没有写出逐个用例的结果，分不清是哪个测试偶发失败，"
               "引擎不放过，交给人。让 commands.test 把 JUnit XML 写到 {report}（或环境变量 AIPM_TEST_REPORT），引擎就能逐个判断。"
               f"第一次失败的输出：{failed_runs[0]['note'][-600:]}")
        finding = {"gate": gate, "test": WHOLE, "file": None, "commit": head, "failed": len(failed_runs), "passed": 1,
                   "own": None, "verdict": "handed_over", "where": where}
        r = Result(gate, title, "fail", [msg], owned={"human": [msg]})
        r.findings = [finding]
        return r
    from . import evidence  # 避免循环导入

    known = _test_files(change)
    match = evidence.Matcher(evidence.registry(change), list(tally), files)
    owned: dict[str, list[str]] = {}
    findings, passed_notes = [], []
    for key, (bad, good) in sorted(flaky.items()):
        path = case_file(key, files, known)
        own, test_id, unit = _own(change, key, path, match)
        name = f"{test_id or path or key}：用例 {key.split('::', 1)[-1]}"
        said = f"{name} 时过时不过：同一个提交 {(head or '')[:10]} 上失败 {bad} 次、通过 {good} 次"
        finding = {"gate": gate, "test": test_id or key, "case": key, "file": path, "commit": head, "failed": bad, "passed": good,
                   "own": own, "where": where}
        if own is None:
            msg = (f"{said}。认不出它在哪个测试文件里，分不清是不是这次变更写的测试，引擎不放过，交给人"
                   "（测试结果里写上 file 属性，或用例的 classname 对得上文件路径，引擎就能分清）")
            owner, finding["verdict"] = "human", "handed_over"
        elif own:
            msg = (f"{said}。这是这次变更自己新写或改过的测试，偶发失败也是这次变更的问题，不能放过："
                   "找出不稳定的原因（时间、顺序、随机数、共享状态、外部依赖），改到每次结果都一样")
            if gate == "V2" and unit:
                owner, finding["verdict"] = f"unit:{unit}", "sent_back"
            else:
                owner, finding["verdict"] = "human", "handed_over"
                msg += "。deploy 阶段没有写测试的角色，交给人" if gate != "V2" else "。找不到写它的角色，交给人"
        else:
            times = seen_before(project, test_id or key, key) + 1
            if times > conf["max_per_test"]:
                msg = (f"{said}。这是以前就有的测试，算上这次已经偶发 {times} 次，超过 flaky_tests.max_per_test"
                       f"（{conf['max_per_test']}），不再放过，交给人：修好或换掉这个测试")
                owner, finding["verdict"] = "human", "handed_over"
            else:
                finding["verdict"] = "let_through"
                passed_notes.append(f"{said}（以前就有的测试，第 {times} 次偶发，上限 {conf['max_per_test']} 次）")
                findings.append(finding)
                continue
        owned.setdefault(owner, []).append(msg)
        findings.append(finding)
    if owned:
        messages = [m for ms in owned.values() for m in ms]
        r = Result(gate, title, "fail", messages, owned=owned)
    else:
        r = Result(gate, title, "pass", [f"{counts}。偶发失败的是以前就有的测试，不退回，已记录并提醒人：" + "；".join(passed_notes)])
    r.findings = findings
    return r


# ---------- 记下来 ----------

def record(change: Change, results) -> list[str]:
    """把这次闸门运行里观察到的偶发失败记进 status.yaml（flaky）和流转记录，放过的发提醒给人。返回信号 ID。

    只在引擎据以行动的闸门运行里调用（gates._record）。同一个测试已有没处理的提醒时不再另发，记录里写那一条。"""
    return record_findings(change, [f for r in results for f in getattr(r, "findings", None) or []])


def record_findings(change: Change, findings: list[dict]) -> list[str]:
    """同上，直接给观察到的偶发失败（调度器决定启动谁时的那次运行：引擎据以行动的，也要记下来）。"""
    from . import history, maintain  # 避免循环导入

    found = [dict(f) for f in findings]
    if not found:
        return []
    project, signals = change.project, []
    conf = settings(project)
    for f in found:
        f["at"] = now()
        f["signal"] = None
        if f["verdict"] == "let_through":
            label = f"{TAG} {f['test']}"
            open_one = next((s for s in maintain.signals(project) if s["type"] == "reminder" and s["status"] == "new"
                             and s["summary"].startswith(label + " ")), None)
            if open_one is None:
                times = seen_before(project, f["test"], f.get("case")) + 1
                open_one = maintain.ingest(
                    project, type="reminder", source="engine", change=change.id, severity="medium",
                    summary=f"{label} 在 {change.id} 的 {f['gate']} 里时过时不过（提交 {(f['commit'] or '')[:10]}，失败 {f['failed']} 次、"
                            f"通过 {f['passed']} 次）。这是以前就有的测试，这次放过了、变更照常继续；算上这次已偶发 {times} 次，"
                            f"超过 {conf['max_per_test']} 次后不再放过。请安排修好它（可以作为一条需求进候选池），处理后用 aipm signal dismiss 关闭")
            f["signal"] = open_one["id"]
            signals.append(open_one["id"])
    with change.locked_status() as status:
        status.setdefault("flaky", []).extend(found)
    for f in found:
        history.record(project, "flaky", change=change.id, gate=f["gate"], test=f["test"], file=f.get("file"), commit=f["commit"],
                       failed=f["failed"], passed=f["passed"], own=f["own"], verdict=f["verdict"], where=f.get("where"),
                       refs=history._refs(signals=f.get("signal"), commits=f["commit"]))
    return signals


def lines(status: dict) -> list[str]:
    """给人看的：这个变更里每一次偶发失败的判定。"""
    word = {"let_through": "放过（以前就有的测试）", "sent_back": "退回写它的角色", "handed_over": "交给人"}
    return [f"{f['at']} {f['gate']} {f['test']}：失败 {f['failed']} 次、通过 {f['passed']} 次，提交 {(f['commit'] or '')[:10]}，"
            f"{word.get(f['verdict'], f['verdict'])}" + (f"（提醒 {f['signal']}）" if f.get("signal") else "")
            for f in status.get("flaky") or []]
