"""测试证据：追溯链里登记的每个测试，是不是真的存在、通过了、并且验证到了这次改动（闸门 V7）。

测试命令的退出码为 0 只说明“跑到的用例没有失败”。测试文件被换成一个什么都不验证的占位用例，退出码照样是 0。
这里逐个核对登记的测试，依据是两份逐用例的结果（JUnit XML）：

1. 在当前代码上：每个登记的测试都要有名字里带它的 ID 的用例，而且通过了、没有被跳过。
2. 在“没有这次改动的代码”上（测试用现在的，实现退回到进入 develop 时）：验证新行为的测试应当失败，
   保护已有行为的测试（登记为 baseline: pass）应当通过。改动前后结果一样的测试，没有验证到这次改动。

能查出的是测试不存在、没运行、与这次改动无关。断言写得对不对，这里判断不了。
"""
from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from . import permissions, proc
from .repo import Change, command_env, git

RANK = {"passed": 0, "skipped": 1, "failed": 2}


def case_pattern(test_id: str) -> re.Pattern:
    """用例的名字里怎样算带了这个测试 ID：TS-01 可以写成 test_ts01_…、TS-01、ts_1、TestTS01…。"""
    number = int(test_id.split("-")[1])
    return re.compile(rf"(?:(?<![A-Za-z])(?i:ts)|TS)[-_ ]?0*{number}(?!\d)")


def expectation(test: dict, trace: dict) -> str:
    """这个测试在改动之前的代码上应当是什么结果。没有登记时：只验证不变约束的测试应当通过，其余应当失败。"""
    if test.get("baseline"):
        return test["baseline"]
    invariant = {a["id"] for a in trace.get("acceptance_criteria") or [] if a.get("invariant")}
    return "pass" if set(test.get("verifies") or []) <= invariant else "fail"


def read_report(path: Path) -> dict[str, str] | None:
    """JUnit XML → {用例: passed | skipped | failed}。读不了返回 None。"""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    cases: dict[str, str] = {}
    for case in root.iter("testcase"):
        key = f"{case.get('classname') or ''}::{case.get('name') or ''}"
        tags = {child.tag for child in case}
        state = "failed" if tags & {"failure", "error"} else "skipped" if "skipped" in tags else "passed"
        if RANK[state] >= RANK.get(cases.get(key, "passed"), 0):
            cases[key] = state
    return cases


def run(change: Change, cwd: Path, paths: list[str]) -> tuple[dict[str, str] | None, str]:
    """在 cwd 里运行 commands.test_report，只跑 paths 这些测试文件。返回（逐用例的结果，出错时的说明）。

    cwd 是变更的工作区，或“没有这次改动的代码”的临时副本；两种情况下 AIPM_WORKSPACE 都指向变更的工作区。"""
    commands = change.project.config.get("commands") or {}
    timeout = commands.get("test_timeout_seconds", 1800)
    with tempfile.TemporaryDirectory(prefix="aipm-report-") as tmp:
        report = Path(tmp) / "report.xml"
        command = (commands["test_report"].replace("{report}", shlex.quote(str(report)))
                   .replace("{tests}", " ".join(shlex.quote(p) for p in paths)))
        try:
            r = proc.run(command, cwd=cwd, timeout=timeout, env=command_env(change.project, change, AIPM_TEST_REPORT=str(report)))
        except subprocess.TimeoutExpired:
            return None, f"超过 {timeout} 秒未结束：{command}"
        cases = read_report(report)
        if cases is None:
            tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-8:])
            return None, f"没有生成可读的 JUnit 结果文件（退出码 {r.returncode}）：{command}\n{tail}"
    return cases, ""


def _export(root: Path, rev: str, dest: Path) -> bool:
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(["git", "-C", str(root), "archive", "--format=tar", rev], stdout=subprocess.PIPE)
    untar = subprocess.run(["tar", "-x", "-C", str(dest)], stdin=archive.stdout, capture_output=True)
    archive.stdout.close()
    return archive.wait() == 0 and untar.returncode == 0


def without_the_change(change: Change, dest: Path) -> bool:
    """在 dest 里摆出“没有这次改动的代码”：变更工作区 HEAD 的全部内容，但实现代码（paths.src）退回到进入 develop 时的样子。"""
    root, base = change.workspace, change.status["baseline_commit"]
    src = permissions.named(change.project.config, "src")
    old = dest.parent / (dest.name + "-baseline")
    if not (_export(root, "HEAD", dest) and _export(root, base, old)):
        return False
    for rel in (git(root, "ls-tree", "-r", "--name-only", "HEAD") or "").splitlines():
        if permissions.matches(rel, src):
            (dest / rel).unlink(missing_ok=True)
    for rel in (git(root, "ls-tree", "-r", "--name-only", base) or "").splitlines():
        if permissions.matches(rel, src) and (old / rel).is_file():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(old / rel, dest / rel)
    return True


def times(change: Change) -> int:
    """“必须失败”的核对在同一份代码上运行几次：1 + flaky_tests.reruns。"""
    from . import flaky  # 避免循环导入
    return 1 + flaky.settings(change.project)["reruns"]


def repeat(change: Change, cwd: Path, paths: list[str], count: int) -> tuple[list[dict[str, str]] | None, str]:
    """在同一份代码上运行 count 次，不因为通过或失败提前停。返回（每次的逐用例结果，出错时的说明）。"""
    runs = []
    for _ in range(count):
        cases, error = run(change, cwd, paths)
        if cases is None:
            return None, error
        runs.append(cases)
    return runs, ""


def outcomes(runs: list[dict[str, str]], keys: list[str], failed_when) -> tuple[int, int]:
    """一个登记的测试（它的这些用例）在每次运行里的结果：（失败的次数，没失败的次数）。failed_when(这次的结果, 用例) 判定这次算不算失败。"""
    bad = sum(1 for cases in runs if failed_when(cases, keys))
    return bad, len(runs) - bad


def unstable_line(test_id: str, where: str, bad: int, good: int, extra: str = "") -> str:
    return (f"{test_id}：在{where}上时过时不过（同一份代码运行 {bad + good} 次，失败 {bad} 次、通过 {good} 次）。"
            "测试本身不稳定，不能当作证据：既不算失败，也不算通过。找出不稳定的原因（时间、顺序、随机数、共享状态、外部依赖），"
            "改到每次结果都一样" + extra)


def _rerun_now(change: Change, root: Path, paths: list[str], first: dict[str, str], suite_passed: bool | None,
               tests: list[dict], findings: list[dict] | None, gate: str, head: str | None) -> tuple[str, list[str]] | None:
    """当前代码上有用例没有通过。测试命令（V2）也没过时那是 V2 的事，这里不下结论（返回 skip）；
    V2 过了（包括以前的测试偶发、被放过），这次登记的测试却没过：重跑区分稳定失败和偶发，都不放过（审查报告 C6）。"""
    if suite_passed is not True:
        return "skip", ["有用例没有通过（见 V2）。通过之后再核对"]
    more, error = repeat(change, root, paths, times(change) - 1)
    runs = [first, *(more or [])]
    errors = []
    for t in tests:
        keys = sorted({k for cases in runs for k in cases if case_pattern(t["id"]).search(k)})
        if not keys:
            continue
        bad, good = outcomes(runs, keys, lambda cases, ks: any(cases.get(k) == "failed" for k in ks))
        if not bad:
            continue
        if good:
            errors.append(unstable_line(t["id"], "当前代码", bad, good, "。测试命令（V2）通过了，但这个登记的测试单独运行时时过时不过"))
            if findings is not None:
                findings.append({"gate": gate, "test": t["id"], "file": t["path"], "commit": head, "failed": bad, "passed": good,
                                 "own": True, "verdict": "sent_back", "where": "变更的工作区"})
        else:
            errors.append(f"{t['id']}：单独运行登记的测试文件时没有通过（{bad} 次都失败），测试命令（V2）却通过了。"
                          f"核对测试命令是否包含 {t['path']}，以及测试是否依赖运行顺序")
    if not errors:  # 失败的用例不属于任何登记的测试：同一批文件里的别的用例
        failing = "、".join(k.split("::", 1)[-1] for k, v in first.items() if v == "failed")
        return "fail", [f"登记的测试文件里有不属于任何登记测试的用例没有通过，测试命令（V2）却通过了：{failing[:300]}"
                        + (f"。重跑时出错：{error[:200]}" if error else "")]
    return "fail", errors


def check(change: Change, suite_passed: bool | None = None, findings: list[dict] | None = None) -> tuple[str, list[str]]:
    """返回（pass | fail | skip，说明）。每条针对某个测试的说明都以它的 ID 开头，调度器据此找到该退回给谁。

    suite_passed：同一次闸门运行里测试命令（V2）过没过；不知道时是 None。findings：观察到的偶发失败放进这里，由引擎记下。
    “改动之前”的那一边是“必须失败”（或“必须通过”）的核对，按“稳定才算数”的规则（02-engine.md 19.3）：
    在同一份代码上运行 1 + flaky_tests.reruns 次，每次都失败才算失败，每次都通过才算通过，有失败有通过算不稳定，都不能当作证据。"""
    config = change.project.config
    trace = change.trace or {}
    tests = trace.get("tests") or []
    if (config.get("test_evidence") or {}).get("skip"):
        return "skip", ["配置里放弃了逐个核对登记的测试（test_evidence.skip）"]
    if not tests:
        return "pass", ["追溯链里没有登记测试"]
    if not (config.get("commands") or {}).get("test_report"):
        return "fail", ["aipm.yaml 没有配置 commands.test_report，无法逐个核对登记的测试。配置它，或在 test_evidence.skip 里写明放弃"]
    root = change.workspace
    if not change.status.get("baseline_commit") or git(root, "rev-parse", "--git-dir") is None:
        return "fail", ["没有 baseline_commit 或不在 git 仓库里，无法摆出改动之前的代码"]

    paths = list(dict.fromkeys(t["path"] for t in tests))
    head = git(root, "rev-parse", "HEAD")
    now, error = run(change, root, paths)
    if now is None:
        return "fail", [error]
    if "failed" in now.values():
        return _rerun_now(change, root, paths, now, suite_passed, tests, findings, "V7", head)

    errors, mine = [], {}
    for t in tests:
        cases = sorted(k for k in now if case_pattern(t["id"]).search(k))
        skipped = [k.split("::", 1)[1] for k in cases if now[k] == "skipped"]
        if not cases:
            errors.append(f"{t['id']}：测试结果里没有名字带 {t['id']} 的用例（登记的文件是 {t['path']}）。"
                          f"用例的名字里要带测试 ID，例如 test_ts{int(t['id'].split('-')[1]):02d}_…")
        elif skipped:
            errors.append(f"{t['id']}：用例被跳过了，没有运行：{'、'.join(skipped[:5])}")
        else:
            mine[t["id"]] = cases
    if mine:
        with tempfile.TemporaryDirectory(prefix="aipm-baseline-") as tmp:
            tree = Path(tmp) / "tree"
            if not without_the_change(change, tree):
                return "fail", ["导出改动之前的代码失败（git archive）"]
            befores, error = repeat(change, tree, paths, times(change))
        if befores is None:
            return "fail", ["在改动之前的代码上运行测试：" + error]
        for t in tests:
            cases = mine.get(t["id"])
            if not cases:
                continue
            names = "、".join(k.split("::", 1)[1] for k in cases[:5])
            # 一次运行里“没有全部通过”就算这次失败了（和以前一样：导入失败、用例不见了也算）
            bad, good = outcomes(befores, cases, lambda before, ks: not all(before.get(k) == "passed" for k in ks))
            expected = expectation(t, trace)
            if bad and good:
                errors.append(unstable_line(t["id"], "没有这次改动的代码", bad, good,
                                            "。改动之前应当" + ("失败" if expected == "fail" else "通过") + "的核对因此不成立"))
                if findings is not None:
                    findings.append({"gate": "V7", "test": t["id"], "file": t["path"], "commit": head, "failed": bad, "passed": good,
                                     "own": True, "verdict": "sent_back", "where": "改动之前的代码"})
            elif expected == "fail" and not bad:
                errors.append(f"{t['id']}：在没有这次改动的代码上也全部通过（{names}"
                              + (f"，运行了 {good} 次" if good > 1 else "") + "），没有验证到这次要求的行为。"
                              "断言要能区分改动前后。只有当它本来就是为了保护已有行为时，才在 trace.yaml 里登记 baseline: pass")
            elif expected == "pass" and not good:
                errors.append(f"{t['id']}：登记为保护已有行为（baseline: pass），但在改动之前的代码上没有通过（{names}）")
    if errors:
        return "fail", errors
    return "pass", [f"{len(tests)} 个登记的测试都有通过的用例，并且验证到了这次改动"]


# ---------- 以前的变更交付的测试（闸门 V8） ----------

def delivered_tests(change: Change) -> list[dict]:
    """别的变更登记过、离开 develop 时逐个核对通过的测试：[{change, id, path}]。

    这些测试是已经交付的行为的保护。后来的变更声明取代了的（trace.yaml 里新测试的 replaces）不算。
    关闭了的变更的工作区可能已经清理掉了，它的追溯链从分支上读（Change.trace）。"""
    project = change.project
    replaced: set[str] = set()
    found = []
    for change_id in project.change_ids():
        other = change if change_id == change.id else project.change(change_id)
        tests = (other.trace or {}).get("tests") or []
        for t in tests:
            replaced.update(t.get("replaces") or [])
        if change_id == change.id or other.status["state"] == "cancelled":
            continue
        recorded = other.status.get("tests") or {}
        found += [{"change": change_id, "id": t["id"], "path": t["path"]} for t in tests
                  if (recorded.get(t["id"]) or {}).get("status") == "passing"]
    return [t for t in found if f"{t['change']}:{t['id']}" not in replaced]


def check_delivered(change: Change) -> tuple[str, list[str]]:
    """以前的变更交付的测试，这次变更之后还在不在。返回（pass | fail | skip，说明）。每条说明以测试文件的路径开头。

    V7 只核对这次变更自己登记的测试。一个变更的任务范围常常包含以前的测试文件（行为变了，旧断言要跟着改），
    它把旧文件掏空或删掉，测试命令照样通过，V7 也看不到。这里只看被这次变更动过的旧测试文件：
    没动过的丢不了测试，动过的每个文件单独跑一遍，旧测试的用例必须还在、通过、没有被跳过。
    只核对这次变更的起点里已经有的测试文件：和它同时进行、比它先发布的变更交付的测试，它的分支上还没有，
    要等它跟上主干之后由 R1 的完整回归覆盖。"""
    config = change.project.config
    if (config.get("test_evidence") or {}).get("skip"):
        return "skip", ["配置里放弃了逐个核对登记的测试（test_evidence.skip）"]
    earlier = delivered_tests(change)
    if not earlier:
        return "pass", ["以前的变更没有登记过测试"]
    root, base = change.workspace, change.status.get("baseline_commit")
    if not base or git(root, "rev-parse", "--git-dir") is None:
        return "fail", ["没有 baseline_commit 或不在 git 仓库里，无法判断这次变更动过哪些测试文件"]
    touched = set((git(root, "diff", "--name-only", base, "HEAD") or "").splitlines())
    at_start = set((git(root, "ls-tree", "-r", "--name-only", base) or "").splitlines())
    earlier = [t for t in earlier if t["path"] in at_start]
    how = ("旧测试不能丢：行为确实变了就改断言，用例留着；确实要由新测试取代，"
           "在 trace.yaml 里给新测试写 replaces（由 architect 通过变更请求登记）")
    errors, reports = [], {}
    for t in earlier:
        ref, path = f"{t['change']} 的 {t['id']}", t["path"]
        if not (root / path).is_file():
            errors.append(f"{path}：{ref} 登记在这个文件里，文件不存在了。{how}")
            continue
        if path not in touched:
            continue
        if path not in reports:
            if not (config.get("commands") or {}).get("test_report"):
                return "fail", ["aipm.yaml 没有配置 commands.test_report，无法核对以前的测试"]
            reports[path] = run(change, root, [path])
        cases, error = reports[path]
        if cases is None:
            errors.append(f"{path}：运行这个文件里的测试出错，无法核对 {ref}。{error}")
            continue
        mine = sorted(k for k in cases if case_pattern(t["id"]).search(k))
        bad = [k.split("::", 1)[1] for k in mine if cases[k] != "passed"]
        if not mine:
            errors.append(f"{path}：{ref} 的用例不见了（这个文件被这次变更改过，里面已经没有名字带 {t['id']} 的用例）。{how}")
        elif bad:
            errors.append(f"{path}：{ref} 的用例没有通过或被跳过了：{'、'.join(bad[:5])}")
    if errors:
        return "fail", errors
    checked = sum(1 for t in earlier if t["path"] in touched)
    if not earlier:
        return "pass", ["以前的变更登记的测试都不在这次变更的起点里"]
    return "pass", [f"以前的变更登记的 {len(earlier)} 个测试都还在（这次变更动过其中 {checked} 个所在的文件，已逐个核对）"]
