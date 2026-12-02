"""项目级的依赖检查（示例库 textkit 和 waitress 演练共用的一份，演练建项目时写进项目里；不属于引擎）：
实现代码只能导入标准库和项目自己的包。新增了第三方依赖时失败，说明是哪个文件的哪一行。只用标准库。

用法（aipm.yaml 的 quality_gates）：python scripts/check_deps.py src
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "src")
    own = {p.name for p in root.iterdir() if p.is_dir() or p.suffix == ".py"} | {p.stem for p in root.glob("*.py")}
    allowed = set(sys.stdlib_module_names) | own | {"__future__"}
    bad = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module] if isinstance(node, ast.ImportFrom) and node.module and not node.level else []
            bad += [f"{path}:{node.lineno} 导入了 {n}" for n in names if n.split(".")[0] not in allowed]
    for line in bad:
        print(line)
    print("依赖检查：" + ("没有标准库和项目自己的包以外的依赖" if not bad else f"{len(bad)} 处导入了第三方包（新增依赖要先写进方案）"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
