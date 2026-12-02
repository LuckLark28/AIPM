"""冒充项目的变异检查（commands.mutation），供 test_mutation.py 使用。测试文件的写法同 fake_report.py。

用法：fake_mutation.py <结果文件> --sources <文件>... --tests <文件>... --lines <JSON 文件>

每个改动过的实现文件一个变异体：内容换成 "mutant"。每个变异体上按 fake_report.py 的规则重新判定用例，失败的用例“发现了”它。
环境变量 FAKE_MUTATION 控制出错的方式：sleep（一直不结束）、noreport（不写结果）、nomutants（一个变异体都没有）。
运行时把收到的参数和环境变量写进 $AIPM_PROJECT_ROOT/.aipm/mutation-call.json（核对范围、白名单环境变量）。
"""
import json
import os
import sys
import time
from pathlib import Path

report = sys.argv[1]
args, key = {"sources": [], "tests": [], "lines": []}, None
for a in sys.argv[2:]:
    if a.startswith("--"):
        key = a[2:]
    else:
        args[key].append(a)
mode = os.environ.get("FAKE_MUTATION", "")
root = Path(os.environ.get("AIPM_PROJECT_ROOT", "."))
(root / ".aipm").mkdir(exist_ok=True)
(root / ".aipm" / "mutation-call.json").write_text(json.dumps({
    "sources": args["sources"], "tests": args["tests"], "lines": json.loads(Path(args["lines"][0]).read_text(encoding="utf-8")),
    "cwd": os.getcwd(), "env": sorted(os.environ)}, ensure_ascii=False), encoding="utf-8")
if mode == "sleep":
    time.sleep(60)
if mode == "noreport":
    sys.exit(1)


def passes(needs: str) -> bool:  # 和 fake_report.py 的规则一样
    if needs == "-":
        return True
    if "=" in needs:
        path, _, text = needs.partition("=")
        return Path(path).is_file() and text in Path(path).read_text(encoding="utf-8")
    return Path(needs).exists()


def cases() -> dict[str, bool]:
    out = {}
    for test in args["tests"]:
        path = Path(test)
        for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else []:
            words = line.split()
            if not words or words[0] in ("import", "skip"):
                continue
            out[f"{path.stem}::{words[0]}"] = passes(words[1])
    return out


mutants = []
for n, src in enumerate([] if mode == "nomutants" else args["sources"], 1):
    original = Path(src).read_text(encoding="utf-8")
    Path(src).write_text("mutant\n", encoding="utf-8")
    try:
        killed = sorted(k for k, ok in cases().items() if not ok)
    finally:
        Path(src).write_text(original, encoding="utf-8")
    mutants.append({"id": f"m{n}", "file": src, "line": 1, "status": "killed" if killed else "survived", "killed_by": killed})
Path(report).write_text(json.dumps({"mutants": mutants}), encoding="utf-8")
