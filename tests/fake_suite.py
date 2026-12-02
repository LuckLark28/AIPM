"""冒充项目的测试命令（commands.test），供 test_flaky.py 使用：按预先写好的剧本，第 n 次运行给出第 n 个结果。

用法：fake_suite.py <剧本.json>

剧本是一个列表，每一项是一次运行：{"cases": {"<文件>::<用例>": "passed" | "failed"}, "report": true}。
运行的次数记在剧本旁边的 <剧本>.count 里，用完了重复最后一项。report 为 false 时不写逐用例的结果（只有退出码）。
结果写到环境变量 AIPM_TEST_REPORT 指的文件（JUnit XML，testcase 带 file 属性）；有失败的用例时退出码 1。
"""
import json
import os
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

plan_path = Path(sys.argv[1])
runs = json.loads(plan_path.read_text(encoding="utf-8"))
counter = plan_path.with_suffix(".count")
n = int(counter.read_text()) if counter.is_file() else 0
counter.write_text(str(n + 1))
run = runs[min(n, len(runs) - 1)]
cases = []
for key, state in run["cases"].items():
    path, name = key.split("::", 1)
    classname = path.rsplit(".", 1)[0].replace("/", ".")
    inner = "<failure/>" if state == "failed" else ""
    cases.append(f"<testcase classname={quoteattr(classname)} name={quoteattr(name)} file={quoteattr(path)}>{inner}</testcase>")
report = os.environ.get("AIPM_TEST_REPORT")
if report and run.get("report", True):
    Path(report).write_text("<testsuite>" + "".join(cases) + "</testsuite>", encoding="utf-8")
sys.exit(1 if any(state == "failed" for state in run["cases"].values()) else 0)
