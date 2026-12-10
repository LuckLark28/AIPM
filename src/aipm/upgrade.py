"""已经初始化的项目升级到新版本的引擎（第 25.8 节）。

aipm upgrade 只读、只说明，不改项目的任何文件：
- 配置：aipm.yaml、lanes.yaml 比新模板缺了哪些配置项（连同模板里写在它上面的说明和默认值）；模板里没有、项目里有的也列出来。
  缺的项引擎按代码里的默认值运行（新加的配置项默认都保持以前的行为），要不要写进配置由人决定。
- 模板：项目的 prompts/、aipm.yaml、lanes.yaml 和新模板不一样的，把新模板放到 .aipm/upgrade/ 下同样的路径（.aipm/ 被 git 忽略，
  不弄脏主检出），给出对比的命令，让人自己合并。不覆盖项目改过的文件，也不覆盖没改过的：主检出里的文件只由人改。
- 审批人名单和签名的设置（approvals）一个字都不碰，只在缺项里列出来。
- 进行中的变更：status.yaml、trace.yaml 对不对得上新版本的格式；加 --gates 时对每个进行中的变更运行它现在这个阶段的闸门
  （只看，不记录、不推进），没过的写明“要重做哪一步”。
"""
from __future__ import annotations

import filecmp
import json
import shutil
from pathlib import Path

import yaml

from . import __version__, permissions
from .repo import Project, load_yaml, resource_root, schema_errors

TEMPLATE_FILES = {"aipm.yaml": "templates/config/aipm.yaml", "lanes.yaml": "templates/config/lanes.yaml"}
OUT = ".aipm/upgrade"


def _comment_above(lines: list[str], key_path: list[str]) -> str:
    """模板里一个配置项上面连着的注释和它那一行（给人看它是干什么的、默认是什么）。"""
    depth, wanted = 0, list(key_path)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == depth * 2 and stripped.split(":", 1)[0] == wanted[depth]:
            if depth == len(wanted) - 1:
                j, notes = i - 1, []
                while j >= 0 and lines[j].strip().startswith("#"):
                    notes.insert(0, lines[j].strip().lstrip("#").strip())
                    j -= 1
                trailing = line.split("#", 1)[1].strip() if "#" in line else ""
                return "；".join([*notes, trailing][-3:]).strip("；")
            depth += 1
    return ""


def _walk(template, project, prefix: list[str], missing: list, extra: list) -> None:
    if not isinstance(template, dict):
        return
    current = project if isinstance(project, dict) else {}
    for key, value in template.items():
        if key not in current:
            missing.append((prefix + [str(key)], value))
        elif isinstance(value, dict):
            _walk(value, current[key], prefix + [str(key)], missing, extra)
    for key in current:
        if key not in template:
            extra.append(prefix + [str(key)])


def config_gaps(project: Project, name: str = "aipm.yaml") -> dict:
    tpl_path = resource_root() / TEMPLATE_FILES[name]
    template = yaml.safe_load(tpl_path.read_text(encoding="utf-8")) or {}
    mine_path = project.root / name
    mine = load_yaml(mine_path) if mine_path.is_file() else {}
    missing, extra = [], []
    if name == "lanes.yaml":  # 通道和规则是项目自己定的：只列出模板里有、项目里没有的通道
        have = (mine or {}).get("lanes") or {}
        missing = [(["lanes", k], v) for k, v in (template.get("lanes") or {}).items() if k not in have]
    else:
        _walk(template, mine or {}, [], missing, extra)
    lines = tpl_path.read_text(encoding="utf-8").splitlines()
    return {"file": name,
            "missing": [{"key": ".".join(p), "default": v, "note": _comment_above(lines, p),
                         "approvals": p[0] == "approvals"} for p, v in missing],
            "extra": [".".join(p) for p in extra]}


def stage_templates(project: Project) -> list[dict]:
    """和新模板不一样的项目文件：把新模板放到 .aipm/upgrade/ 下（只放新的，不碰项目的文件）。"""
    pairs = [(name, resource_root() / rel) for name, rel in TEMPLATE_FILES.items()]
    prompts = resource_root() / "templates" / "prompts"
    pairs += [(f"prompts/{p.name}", p) for p in sorted(prompts.glob("*.md")) if p.stem != permissions.SURVEYOR]  # 它只用引擎自带的
    out = []
    for rel, new in pairs:
        mine = project.root / rel
        if mine.is_file() and filecmp.cmp(mine, new, shallow=False):
            continue
        staged = project.root / OUT / rel
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(new, staged)
        out.append({"file": rel, "exists": mine.is_file(), "staged": str(staged.relative_to(project.root)),
                    "compare": f"diff -u {rel} {staged.relative_to(project.root)}" if mine.is_file() else ""})
    return out


def change_problems(project: Project, run_gates: bool = False) -> list[dict]:
    """进行中的变更：状态和追溯链对不对得上新版本的格式；run_gates 时运行它现在这个阶段的闸门（只看）。"""
    from . import gates  # 避免循环导入

    found = []
    for cid in project.change_ids():
        change = project.change(cid)
        try:
            status = change.status
        except Exception as e:  # 读不了的状态文件
            found.append({"change": cid, "redo": "状态文件读不了，要人修好", "problems": [str(e)]})
            continue
        if status["state"] in ("done", "cancelled"):
            continue
        problems = [f"status.yaml {e}" for e in schema_errors(status, "status")]
        trace = change.trace
        if trace is not None:
            problems += [f"trace.yaml {e}" for e in schema_errors(trace, "trace")]
        redo = None
        if problems:
            redo = "状态或追溯链的格式和新版本对不上（G0 会失败）：先按说明改好，再接着这个阶段"
        if run_gates and status["stage"] in ("plan", "design", "architect", "develop", "deploy"):
            failed = [r for r in gates.run(change, status["stage"]) if r.status == "fail"]
            if failed:
                problems += [f"{r.id}：{'；'.join(r.messages)[:300]}" for r in failed]
                redo = redo or (f"{status['stage']} 阶段的闸门现在不通过（{'、'.join(r.id for r in failed)}）："
                                f"这个阶段要按新版本的要求重做这几项，之后照常提交")
        found.append({"change": cid, "stage": status["stage"], "state": status["state"], "problems": problems,
                      "redo": redo or "可以接着做，不用重做"})
    return found


def report(project: Project, run_gates: bool = False) -> dict:
    return {"engine_version": __version__, "config": [config_gaps(project, n) for n in TEMPLATE_FILES],
            "templates": stage_templates(project), "changes": change_problems(project, run_gates)}


def text(r: dict) -> str:
    lines = [f"引擎版本 {r['engine_version']}。这条命令只说明，不改项目的任何文件；审批人名单和签名的设置（approvals）不碰"]
    for c in r["config"]:
        if c["missing"]:
            lines.append(f"{c['file']} 比新模板缺 {len(c['missing'])} 项（不写时引擎用代码里的默认值，新加的项默认保持以前的行为，"
                         f"docs/design/02-engine.md 25.8 列了例外；要用新模板里的值就写进 {c['file']}）：")
            for m in c["missing"]:
                default = json.dumps(m["default"], ensure_ascii=False)
                lines.append(f"  {m['key']}：新模板里是 {default[:120]}" + (f"。{m['note'][:200]}" if m["note"] else "")
                             + ("（审批的设置：只列出，由人决定）" if m["approvals"] else ""))
        if c["extra"]:
            lines.append(f"{c['file']} 里有、新模板里没有的（旧版本的配置项，或项目自己加的）：{'、'.join(c['extra'][:20])}")
    if r["templates"]:
        lines.append("和新模板不一样的文件（新模板已放到 .aipm/upgrade/ 下，自己对比后合并；项目的文件没有动）：")
        for t in r["templates"]:
            lines.append(f"  {t['file']}：{t['compare'] or '项目里没有这个文件（引擎用内置的模板）'}")
    else:
        lines.append("aipm.yaml、lanes.yaml、prompts/ 和新模板一样")
    if r["changes"]:
        lines.append("进行中的变更：")
        for c in r["changes"]:
            lines.append(f"  {c['change']}（{c.get('stage')} / {c.get('state')}）：{c['redo']}")
            lines += [f"    {p}" for p in c["problems"][:10]]
    else:
        lines.append("没有进行中的变更")
    return "\n".join(lines)
