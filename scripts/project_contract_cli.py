#!/usr/bin/env python3
"""项目级的命令行契约核对脚本（不属于引擎）：示例场景和测试用它演示一种引擎不认识的契约种类（审查报告 G2）。
建项目时写进项目里（agent 的写入范围不含它），在 aipm.yaml 的 contracts.kinds 里这样配：

    contracts:
      kinds:
        - name: cli
          files: ["contracts/cli.json"]
          compat: "python3 scripts/contract_cli.py compat {old} {new} {files}"
          conform: "python3 scripts/contract_cli.py conform --run 'python3 -m textkit' {files}"

契约文件（JSON）：{"commands": {"<子命令>": {"args": ["<位置参数>", ...], "options": ["--<选项>", ...]}}}

compat <旧目录> <新目录> [改动的文件...]：比较两个目录里同名的契约文件，在标准输出打印
  {"compatible": true|false, "problems": [...]}，退出码 0（引擎约定的格式，schemas/contract-compat.schema.json）。
  不兼容：子命令被移除、位置参数变了（个数、名字、顺序）、选项被移除。新增子命令、新增选项是兼容的。
  契约文件不是合法的 JSON 时退出码 2（引擎按“判定不了”处理）。
conform --run '<调用方式>' <契约文件...>：每个子命令用占位参数调用一次，退出码要是 0；不带子命令调用一次，退出码不能是 0。
只用标准库。
"""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path


def load(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("commands"), dict):
        raise ValueError(f"{path} 里没有 commands")
    return data["commands"]


def compat(old_dir: Path, new_dir: Path, files: list[str]) -> int:
    problems = []
    names = files or sorted(p.relative_to(old_dir).as_posix() for p in old_dir.rglob("*.json"))
    for rel in names:
        old_path, new_path = old_dir / rel, new_dir / rel
        if not old_path.is_file():
            continue  # 新增的契约文件：没有已有的使用方
        if not new_path.is_file():
            problems.append(f"{rel} 被删除")
            continue
        old, new = load(old_path), load(new_path)
        for name, spec in old.items():
            if name not in new:
                problems.append(f"子命令 {name} 被移除")
                continue
            if list(spec.get("args") or []) != list(new[name].get("args") or []):
                problems.append(f"子命令 {name} 的位置参数从 {spec.get('args') or []} 变为 {new[name].get('args') or []}")
            gone = sorted(set(spec.get("options") or []) - set(new[name].get("options") or []))
            if gone:
                problems.append(f"子命令 {name} 的选项被移除：{', '.join(gone)}")
    print(json.dumps({"compatible": not problems, "problems": problems}, ensure_ascii=False))
    return 0


def conform(run: str, files: list[str]) -> int:
    failed = []
    for rel in files:
        for name, spec in load(Path(rel)).items():
            argv = shlex.split(run) + [name] + ["x"] * len(spec.get("args") or [])
            r = subprocess.run(argv, capture_output=True, text=True)
            if r.returncode != 0:
                failed.append(f"子命令 {name}（{' '.join(argv)}）退出码 {r.returncode}：{(r.stdout + r.stderr).strip()[-200:]}")
    r = subprocess.run(shlex.split(run), capture_output=True, text=True)
    if r.returncode == 0:
        failed.append("不带子命令调用时退出码是 0，应当报用法错误")
    for line in failed:
        print(line, file=sys.stderr)
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["compat"] and len(argv) >= 3:
            return compat(Path(argv[1]), Path(argv[2]), argv[3:])
        if argv[:2] == ["conform", "--run"] and len(argv) >= 3:
            return conform(argv[2], argv[3:])
    except (ValueError, OSError) as e:
        print(f"契约读不了：{e}", file=sys.stderr)
        return 2
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
