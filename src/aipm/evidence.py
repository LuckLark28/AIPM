"""测试证据：追溯链里登记的每个测试，是不是真的存在、通过了、并且验证到了这次改动（闸门 V7）。

测试命令的退出码为 0 只说明“跑到的用例没有失败”。测试文件被换成一个什么都不验证的占位用例，退出码照样是 0。
这里逐个核对登记的测试，依据是两份逐用例的结果（JUnit XML）：

1. 在当前代码上：每个登记的测试都要有名字里带它的 ID 的用例，而且通过了、没有被跳过。
2. 在“没有这次改动的代码”上（测试用现在的，实现退回到进入 develop 时）：验证新行为的测试应当失败，
   保护已有行为的测试（登记为 baseline: pass）应当通过。改动前后结果一样的测试，没有验证到这次改动。

能查出的是测试不存在、没运行、与这次改动无关。断言写得对不对，这里判断不了。
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from . import permissions
from .repo import Change, git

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
    """在 cwd 里运行 commands.test_report，只跑 paths 这些测试文件。返回（逐用例的结果，出错时的说明）。"""
    commands = change.project.config.get("commands") or {}
    timeout = commands.get("test_timeout_seconds", 1800)
    with tempfile.TemporaryDirectory(prefix="aipm-report-") as tmp:
        report = Path(tmp) / "report.xml"
        command = (commands["test_report"].replace("{report}", shlex.quote(str(report)))
                   .replace("{tests}", " ".join(shlex.quote(p) for p in paths)))
        try:
            r = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout,
                               env={**os.environ, "AIPM_TEST_REPORT": str(report)})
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
    """在 dest 里摆出“没有这次改动的代码”：HEAD 的全部内容，但实现代码（paths.src）退回到进入 develop 时的样子。"""
    root, base = change.project.root, change.status["baseline_commit"]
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


def check(change: Change) -> tuple[str, list[str]]:
    """返回（pass | fail | skip，说明）。每条针对某个测试的说明都以它的 ID 开头，调度器据此找到该退回给谁。"""
    config = change.project.config
    trace = change.trace or {}
    tests = trace.get("tests") or []
    if (config.get("test_evidence") or {}).get("skip"):
        return "skip", ["配置里放弃了逐个核对登记的测试（test_evidence.skip）"]
    if not tests:
        return "pass", ["追溯链里没有登记测试"]
    if not (config.get("commands") or {}).get("test_report"):
        return "fail", ["aipm.yaml 没有配置 commands.test_report，无法逐个核对登记的测试。配置它，或在 test_evidence.skip 里写明放弃"]
    root = change.project.root
    if not change.status.get("baseline_commit") or git(root, "rev-parse", "--git-dir") is None:
        return "fail", ["没有 baseline_commit 或不在 git 仓库里，无法摆出改动之前的代码"]

    paths = list(dict.fromkeys(t["path"] for t in tests))
    now, error = run(change, root, paths)
    if now is None:
        return "fail", [error]
    if "failed" in now.values():
        return "skip", ["有用例没有通过（见 V2）。通过之后再核对"]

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
            before, error = run(change, tree, paths)
        if before is None:
            return "fail", ["在改动之前的代码上运行测试：" + error]
        for t in tests:
            cases = mine.get(t["id"])
            if not cases:
                continue
            names = "、".join(k.split("::", 1)[1] for k in cases[:5])
            unchanged = all(before.get(k) == "passed" for k in cases)
            expected = expectation(t, trace)
            if expected == "fail" and unchanged:
                errors.append(f"{t['id']}：在没有这次改动的代码上也全部通过（{names}），没有验证到这次要求的行为。"
                              "断言要能区分改动前后。只有当它本来就是为了保护已有行为时，才在 trace.yaml 里登记 baseline: pass")
            elif expected == "pass" and not unchanged:
                errors.append(f"{t['id']}：登记为保护已有行为（baseline: pass），但在改动之前的代码上没有通过（{names}）")
    if errors:
        return "fail", errors
    return "pass", [f"{len(tests)} 个登记的测试都有通过的用例，并且验证到了这次改动"]
