"""项目级的变异检查（示例库 textkit 和 waitress 演练共用的一份，演练建项目时写进项目里；不属于引擎）。

用法（aipm.yaml 的 commands.mutation）：
    python scripts/mutate.py --sources {sources} --tests {tests} --lines {lines} --report {report} [--pytest-args "..."]

在当前目录（引擎导出的当前提交的干净副本，可以随便改）里，对 --sources 里每个文件在 --lines 指定的行上（列表为空：整个文件）
做变异：比较、布尔、算术运算换一个，条件取反，常量换一个，返回值换成 None。每个变异体写回文件，运行 --tests 里的测试，
记下哪些用例“发现了”它：断言失败（assert、unittest 的 assertXxx、pytest.raises 没有抛出）才算发现；
变异体让被测的代码抛出别的异常时不算（和自己比较的恒真断言会因为两边都抛异常而失败，那不是检验了行为）。
结果按引擎的约定写成 JSON：{"mutants": [{"id", "file", "line", "op", "status", "killed_by": [...]}]}。只用标准库和 pytest。
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

SWAP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
        ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.Add: ast.Sub, ast.Sub: ast.Add,
        ast.And: ast.Or, ast.Or: ast.And}


def docstrings(tree: ast.AST) -> set[int]:
    out = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            out.add(id(body[0].value))
    return out


def sites(tree: ast.AST, lines: set[int] | None) -> list[tuple[int, str, int]]:
    """可以变异的地方：（第几个节点，做法，行号）。按在源码里出现的顺序。"""
    skip, out = docstrings(tree), []
    for n, node in enumerate(ast.walk(tree)):
        line = getattr(node, "lineno", None)
        if line is None or (lines is not None and line not in lines):
            continue
        if isinstance(node, ast.Compare) and type(node.ops[0]) in SWAP:
            out.append((n, "compare", line))
        elif isinstance(node, ast.BoolOp) and type(node.op) in SWAP:
            out.append((n, "boolop", line))
        elif isinstance(node, ast.BinOp) and type(node.op) in SWAP:
            out.append((n, "binop", line))
        elif isinstance(node, (ast.If, ast.While, ast.IfExp)):
            out.append((n, "negate", line))
        elif isinstance(node, ast.Constant) and id(node) not in skip and not isinstance(node.value, bytes):
            out.append((n, "constant", line))
        elif isinstance(node, ast.Return) and node.value is not None and not (isinstance(node.value, ast.Constant) and node.value.value is None):
            out.append((n, "return", line))
    return out


def mutate(source: str, index: int, op: str) -> str | None:
    tree = ast.parse(source)
    node = next(x for n, x in enumerate(ast.walk(tree)) if n == index)
    if op == "compare":
        node.ops[0] = SWAP[type(node.ops[0])]()
    elif op in ("boolop", "binop"):
        node.op = SWAP[type(node.op)]()
    elif op == "negate":
        node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
    elif op == "constant":
        v = node.value
        node.value = (not v if isinstance(v, bool) else v + 1 if isinstance(v, (int, float)) else
                      ("" if v else "aipm-mutant") if isinstance(v, str) else "aipm-mutant" if v is None else v)
        if node.value == v and type(node.value) is type(v):
            return None
    elif op == "return":
        node.value = ast.Constant(value=None)
    text = ast.unparse(ast.fix_missing_locations(tree))
    try:
        compile(text, "<mutant>", "exec")
    except SyntaxError:
        return None
    return text


def detected(message: str | None) -> bool:
    m = (message or "").lstrip()
    return m.startswith(("assert ", "assert\n", "AssertionError", "Failed:")) or m == "assert"


def run_tests(tests: list[str], extra: list[str], timeout: float) -> tuple[dict[str, bool], bool]:
    """运行一次测试：（{用例: 是否发现了问题}，是否超时）。"""
    with tempfile.TemporaryDirectory(prefix="mutate-") as tmp:
        report = Path(tmp) / "r.xml"
        try:
            subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *extra,
                            f"--junitxml={report}", *tests], capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {}, True
        if not report.is_file():
            return {}, False
        cases = {}
        for case in ET.parse(report).getroot().iter("testcase"):
            key = f"{case.get('classname') or ''}::{case.get('name') or ''}"
            bad = [c for c in case if c.tag in ("failure", "error")]
            cases[key] = any(c.tag == "failure" and detected(c.get("message")) for c in bad)
        return cases, False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", nargs="+", required=True)
    ap.add_argument("--tests", nargs="+", required=True)
    ap.add_argument("--lines", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--pytest-args", default="")
    ap.add_argument("--max-mutants", type=int, default=int(os.environ.get("MUTATE_MAX", "40")))
    ap.add_argument("--max-seconds", type=float, default=float(os.environ.get("MUTATE_SECONDS", "300")))
    args = ap.parse_args()
    extra = shlex.split(args.pytest_args)
    changed = json.loads(Path(args.lines).read_text(encoding="utf-8"))
    deadline = time.monotonic() + args.max_seconds
    base, timed_out = run_tests(args.tests, extra, 120)
    if timed_out or any(base.values()):
        Path(args.report).write_text(json.dumps({"mutants": [], "error": "没有变异时测试就没有全部通过（或超时），变异的结果没有意义"},
                                                ensure_ascii=False), encoding="utf-8")
        return 1
    plan = []
    for rel in args.sources:
        text = Path(rel).read_text(encoding="utf-8")
        wanted = changed.get(rel)
        lines = set(wanted) if wanted else None  # 空列表：这个文件只删了内容，整个文件都可以变异
        plan += [(rel, text, *s) for s in sites(ast.parse(text), lines)]
    if len(plan) > args.max_mutants:  # 均匀地取，不只取文件开头
        step = len(plan) / args.max_mutants
        plan = [plan[int(i * step)] for i in range(args.max_mutants)]
    mutants = []
    for n, (rel, text, index, op, line) in enumerate(plan, 1):
        if time.monotonic() > deadline:
            break
        mutated = mutate(text, index, op)
        if mutated is None:
            continue
        Path(rel).write_text(mutated, encoding="utf-8")
        try:
            cases, slow = run_tests(args.tests, extra, 60)
        finally:
            Path(rel).write_text(text, encoding="utf-8")
        killed_by = sorted(k for k, hit in cases.items() if hit)
        status = "timeout" if slow else "killed" if killed_by else "survived"
        mutants.append({"id": f"m{n}", "file": rel, "line": line, "op": op, "status": status, "killed_by": killed_by})
    Path(args.report).write_text(json.dumps({"mutants": mutants}, ensure_ascii=False, indent=1), encoding="utf-8")
    killed = sum(1 for m in mutants if m["status"] == "killed")
    print(f"变异体 {len(mutants)} 个，被发现的 {killed} 个")
    return 0


if __name__ == "__main__":
    sys.exit(main())
