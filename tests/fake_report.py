"""冒充一个能输出逐用例结果的测试命令，供 test_evidence.py 使用。

用法：fake_report.py <结果文件> <测试文件>...

测试文件的每一行是一个用例：`<用例名> <它依赖的文件>`。依赖的文件在当前目录里存在，用例就通过；
写 `-` 表示总是通过；行首加 `skip` 表示这个用例被跳过。测试文件不存在时没有任何用例。
写 `seq=PFF…` 表示时过时不过：这个用例第 n 次运行时取第 n 个字母（P 通过，F 失败，用完了重复最后一个），
次数记在 $AIPM_PROJECT_ROOT/.aipm/seq-<用例名>.count 里（test_flaky.py 用）。
写 `<文件>=<文字>` 表示依赖文件的内容：文件存在、而且内容里有这段文字才通过（检验了行为；只写文件名的只检验“存在”）。
一行 `import <文件>`：这个文件不存在时，整个测试文件一个用例都没有（像导入失败的测试文件，test_mutation.py 用）。
"""
import os
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr


def passes(needs: str) -> bool:
    if needs == "-":
        return True
    if "=" in needs:
        path, _, text = needs.partition("=")
        return Path(path).is_file() and text in Path(path).read_text(encoding="utf-8")
    return Path(needs).exists()


def sequence(name: str, letters: str) -> bool:
    counter = Path(os.environ.get("AIPM_PROJECT_ROOT", ".")) / ".aipm" / f"seq-{name}.count"
    n = int(counter.read_text()) if counter.is_file() else 0
    counter.write_text(str(n + 1))
    return letters[min(n, len(letters) - 1)] == "P"


report, *tests = sys.argv[1:]
cases = []
for test in tests:
    path = Path(test)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    if any(l.split()[:1] == ["import"] and not Path(l.split()[1]).exists() for l in lines if l.split()):
        continue  # 导入失败：一个用例都没有
    for line in lines:
        words = line.split()
        if not words or words[0] == "import":
            continue
        skipped = words[0] == "skip"
        name, needs = words[1:3] if skipped else words[:2]
        passed = sequence(name, needs[4:]) if needs.startswith("seq=") else passes(needs)
        inner = "<skipped/>" if skipped else "" if passed else "<failure/>"
        cases.append(f"<testcase classname={quoteattr(path.stem)} name={quoteattr(name)}>{inner}</testcase>")
Path(report).write_text("<testsuite>" + "".join(cases) + "</testsuite>", encoding="utf-8")
sys.exit(1 if any("<failure/>" in c for c in cases) else 0)
