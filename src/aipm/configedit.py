"""项目配置的读写（03-workbench.md 第 2 节、9.12；规则见 02-engine.md 27.4）：aipm.yaml 里的主干分支、审批人、
Agent 启动命令、项目的测试命令，和操作系统级隔离的两个开关（isolation.mode、isolation.session.replace_claude_sandbox）。

- 读（read）：主检出里这份文件的值（本机的引擎现在就按它运行），和主干上提交了的那一份（CI、发布作业、别的机器从主干的检出读），
  两边不一样的列出来：改动要提交到主干才在那些地方生效，审批人的改动照样走主干的评审（15.5）。
- 写只改主检出里的 aipm.yaml，不提交、不推送。文件里的注释是给人读的，不能整个重新导出 YAML：只替换目标那几行
  （审批人只动那一项的那几行），改完重新解析，核对“除了目标的键，解析出来的内容一字没变，目标的键正好是新值”，
  核对不过就不写、命令失败。文件的写法让引擎没法只改那一处时（值写成了多行、锚点、流式写法……），失败并告诉人手工改哪一行。
- 不签名：它不改引擎状态。改动要生效得经过主干的提交和评审，签名防不了也不需要防这件事；只能由人运行（命令和 Bash 守卫两处拒绝 agent）。
"""
from __future__ import annotations

import base64
import binascii
import copy
import json
import os
import re
import threading
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

import yaml

from . import signing
from .repo import STAGES, AipmError, Project, git, git_show, held_lock, parse_yaml, read_jsonl

KEYS = ("base_branch", "approvals.approvers", "agents.command", "commands.test", "commands.test_report", "commands.mutation",
        "test_evidence.mutation", "isolation.mode", "isolation.session.replace_claude_sandbox", "agents.env")
SCALARS = ("base_branch", "agents.command", "commands.test", "commands.test_report", "test_evidence.mutation", "isolation.mode",
           "isolation.session.replace_claude_sandbox")
WHAT = {"base_branch": "主干分支", "approvals.approvers": "审批人", "agents.command": "Agent 启动命令", "commands.test": "项目的测试命令",
        "commands.test_report": "只跑登记的测试、把逐个用例的结果写成 JUnit XML 的命令（{tests}、{report}；V7 用它，没有配置时 V7 不通过）",
        "commands.mutation": "项目的变异检查命令（这里只读）",
        "test_evidence.mutation": "没有配置变异检查时（required：新增的函数的测试不算证据，V7 不通过；off：明确放弃这一项核对）",
        "isolation.mode": "操作系统级的隔离用不上时（required：不运行；warn：照常运行，写明没有隔离）",
        "isolation.session.replace_claude_sandbox": "引擎隔离的会话里关掉 Claude Code 自己的命令沙箱，由引擎的隔离代替",
        "agents.env": "会话还能拿到的环境变量（名字，或以 * 结尾的前缀；只是名字，值在运行调度器的环境里）"}
# agents.env 里的一个名字（aipm config env add|remove）：环境变量的写法，大写字母、数字和下划线
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
# 只能取这几个值的项（isolation.py 的 MODES 和 replace_claude_sandbox 的 true/false）。true/false 写成 YAML 的布尔值
CHOICES = {"test_evidence.mutation": ("required", "off"), "isolation.mode": ("required", "warn"),
           "isolation.session.replace_claude_sandbox": ("true", "false")}
BOOLEANS = ("isolation.session.replace_claude_sandbox",)
KEY_TYPES = ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
             "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com")
FIELDS = ("name", "key", "can", "forge")
_PLAIN = re.compile(r"^[A-Za-z0-9_./@+-][A-Za-z0-9_./@+:-]*$")
_PLAIN_ITEM = re.compile(r"^[A-Za-z0-9_.@-]+$")
_KEY_LINE = re.compile(r"^( *)([A-Za-z0-9_.-]+):(?=\s|$)(.*?)(\r?\n)?$")
_UNSUPPORTED_START = ("|", ">", "&", "*", "!", "{", "%", "@", "`")


# ---------- 读 ----------

def _get(data, path: str):
    cur = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def file_path(project: Project) -> Path:
    return project.root / "aipm.yaml"


def read(project: Project) -> dict:
    """每一项：value（主检出里的文件，本机的引擎现在用的）、trunk（主干上提交了的）、same（两边一样）。
    trunk 读不到时为 null，原因在 trunk_problem。pending：两边不一样的项。"""
    path = file_path(project)
    if not path.is_file():
        raise AipmError("找不到 aipm.yaml。请先执行 aipm init。")
    data = parse_yaml(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise AipmError("aipm.yaml 的内容不是一个映射（键: 值），读不了。")
    base = str(data.get("base_branch") or "main")
    trunk, problem = None, None
    if not project.uses_git:
        problem = "不在 git 仓库里：没有主干，文件里的值就是全部"
    else:
        found = git_show(project.root, f"refs/heads/{base}", "aipm.yaml")
        if found is None:
            problem = f"主干 {base} 上没有提交过 aipm.yaml（或者没有分支 {base}）"
        else:
            try:
                trunk = parse_yaml(found) or {}
            except yaml.YAMLError as e:
                problem = f"主干 {base} 上的 aipm.yaml 解析不了：{e}"
            if trunk is not None and not isinstance(trunk, dict):
                trunk, problem = None, f"主干 {base} 上的 aipm.yaml 不是一个映射"
    items = {}
    for key in KEYS:
        value = _get(data, key)
        on_trunk = _get(trunk, key) if trunk is not None else None
        items[key] = {"what": WHAT[key], "value": value, "trunk": on_trunk if trunk is not None else None,
                      "same": (value == on_trunk) if trunk is not None else None}
    pending = [k for k in KEYS if items[k]["same"] is False]
    return {"file": str(path), "base_branch": base, "trunk_problem": problem, "items": items, "pending": pending,
            "approver_problems": approver_problems(_get(data, "approvals.approvers"))}


def approver_problems(approvers) -> list[str]:
    """文件里审批人名单的问题（只报告，get 不因为它失败）。"""
    if approvers is None:
        return []
    if not isinstance(approvers, list):
        return ["approvals.approvers 不是一个列表"]
    out = []
    names = []
    for i, a in enumerate(approvers, 1):
        if not isinstance(a, dict):
            out.append(f"第 {i} 项不是 name、key、can 的映射")
            continue
        try:
            validate_approver({**a, "can": a.get("can") or ["all"]})  # 没写 can 时引擎按 all
        except AipmError as e:
            out.append(f"第 {i} 项（{a.get('name')}）：{e}")
        names.append(a.get("name"))
    out += [f"名字 {n} 登记了不止一次" for n in sorted({n for n in names if n is not None and names.count(n) > 1}, key=str)]
    return out


# ---------- 校验 ----------

def check_name(name) -> str:
    value = str(name or "").strip()
    if not signing.NAME.match(value):
        raise AipmError(f"审批人的名字 {value or '（空）'} 不合规：只能用字母、数字和 . _ @ -，以字母或数字开头（要写进 ssh-keygen 的名单）。")
    return value


def check_key(key) -> str:
    """OpenSSH 的公钥一行：类型、base64 的内容、可选的注释。内容解开之后开头是同一个类型名（OpenSSH 公钥的格式）。"""
    value = " ".join(str(key or "").split())
    parts = value.split(" ", 2)
    if len(parts) < 2:
        raise AipmError("公钥要写成一行：类型、内容、可选的注释，例如 ssh-ed25519 AAAAC3Nza... alice@laptop（cat ~/.ssh/id_ed25519.pub）。")
    kind, body = parts[0], parts[1]
    if kind not in KEY_TYPES:
        raise AipmError(f"公钥的类型 {kind} 不认识：只认 {'、'.join(KEY_TYPES)}。给的是公钥（.pub）吗？私钥不要贴进来。")
    try:
        blob = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        raise AipmError("公钥的内容不是合法的 base64：复制的时候是不是断行了、少了字符？") from None
    n = int.from_bytes(blob[:4], "big") if len(blob) >= 4 else -1
    if n != len(kind) or blob[4:4 + n].decode("ascii", errors="replace") != kind:
        raise AipmError(f"公钥的内容和类型 {kind} 对不上：内容不完整，或者类型写错了。")
    return value


def check_can(can) -> list[str]:
    items = [c for raw in (can or []) for c in str(raw).replace("，", ",").split(",") if c.strip()]
    items = list(dict.fromkeys(c.strip() for c in items))
    if not items:
        raise AipmError("要写明能做的事（can）：all，或者 " + "、".join(signing.ACTIONS) + "；只允许批准某个阶段写 approve:<阶段>。")
    known = set(signing.ACTIONS) | {signing.BRIDGE}
    for c in items:
        action, _, stage = c.partition(":")
        if c == "all":
            continue
        if action not in known or (stage and stage not in STAGES) or (c.endswith(":")):
            raise AipmError(f"can 里的 {c} 不认识：能写 all、" + "、".join(signing.ACTIONS) + f"、{signing.BRIDGE}，"
                            f"或 <动作>:<阶段>（阶段是 {'、'.join(STAGES)}），例如 approve:deploy。")
    bridging = [c for c in items if c == signing.BRIDGE or c.startswith(signing.BRIDGE + ":")]
    if bridging and len(bridging) != len(items):
        raise AipmError("bridge（桥接密钥）要单独登记一项，不能和别的权限写在一起：它只用来记下代码托管平台上人的批准，不是审批人。")
    return items


def check_forge(forge) -> str | None:
    value = str(forge or "").strip()
    if not value:
        return None
    if any(ch.isspace() for ch in value):
        raise AipmError(f"平台账号 {value} 里有空白。")
    return value


def validate_approver(a: dict) -> dict:
    """一个审批人的各项都合规。返回整理过的 {name, key, can, forge?}。"""
    name, key, can = check_name(a.get("name")), check_key(a.get("key")), check_can(a.get("can"))
    forge = check_forge(a.get("forge"))
    if forge and signing.BRIDGE in [c.partition(":")[0] for c in can]:
        raise AipmError(f"{name} 是桥接密钥，不能对应平台账号（forge: {forge}）。")
    out = {"name": name, "key": key, "can": can}
    if forge:
        out["forge"] = forge
    return out


def can_approve(a: dict) -> bool:
    return any(c == "all" or c == "approve" or c.startswith("approve:") for c in [str(x) for x in (a.get("can") or ["all"])])


def check_base_branch(project: Project, name) -> str:
    from . import state  # 避免循环导入
    value = str(name or "").strip()
    if not value or any(ch.isspace() for ch in value):
        raise AipmError("主干分支的名字不能是空的，不能有空白。")
    if not project.uses_git:
        raise AipmError("不在 git 仓库里：没有分支，主干设了也用不上。")
    if value.startswith(("chg/", "wt/")) or value == state.settings(project)[0]:
        raise AipmError(f"{value} 是引擎自己用的分支（chg/、wt/ 开头的是变更和工作单元的分支，{state.settings(project)[0]} 是状态分支），不能当主干。")
    if git(project.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{value}^{{commit}}") is None:
        raise AipmError(f"本地没有分支 {value}。先建好（或从远端取回）这个分支，再把它设成主干。")
    return value


def check_command(key: str, value) -> str:
    text = str(value or "")
    if "\n" in text or "\r" in text:
        raise AipmError(f"{key} 写成一行（引擎按一行的 shell 命令运行它，aipm.yaml 里也只改得了一行）。")
    text = text.strip()
    if not text:
        raise AipmError(f"{key} 不能是空的。要清空它，直接改 aipm.yaml。")
    return text


# ---------- 只改目标那几行 ----------

class Unsupported(AipmError):
    """文件的写法让引擎没法只改那一处：说明改哪一行，由人手工改。"""


def _lines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def _eol(line: str) -> str:
    return line[len(line.rstrip("\r\n")):]


def _content(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _indent_of(line: str, n: int) -> int:
    body = line.rstrip("\r\n")
    if "\t" in body[:len(body) - len(body.lstrip(" \t"))]:
        raise Unsupported(f"aipm.yaml 第 {n + 1} 行用了制表符缩进，引擎没法只改那一处。请手工改。")
    return len(body) - len(body.lstrip(" "))


def _parse_key(line: str) -> tuple[int, str, str] | None:
    m = _KEY_LINE.match(line.rstrip("\r\n"))
    return (len(m.group(1)), m.group(2), m.group(3)) if m else None


def _scan_value(rest: str) -> tuple[int, int, str]:
    """冒号之后的部分：值从第几个字符开始、到第几个字符结束（不含），后面的注释（含 # 之前的空白）。"""
    i = len(rest) - len(rest.lstrip(" "))
    if i >= len(rest) or rest[i] == "#":
        return i, i, rest[i:]
    c = rest[i]
    if c == '"':
        j = i + 1
        while j < len(rest):
            if rest[j] == "\\":
                j += 2
                continue
            if rest[j] == '"':
                break
            j += 1
        end = j + 1
    elif c == "'":
        j = i + 1
        while j < len(rest):
            if rest[j] == "'" and j + 1 < len(rest) and rest[j + 1] == "'":
                j += 2
                continue
            if rest[j] == "'":
                break
            j += 1
        end = j + 1
    elif c == "[":
        depth, j = 0, i
        while j < len(rest):
            if rest[j] in "\"'":  # 引号里的方括号不算
                q, j = rest[j], j + 1
                while j < len(rest) and rest[j] != q:
                    j += 2 if rest[j] == "\\" and q == '"' else 1
            elif rest[j] == "[":
                depth += 1
            elif rest[j] == "]":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        end = j + 1
    else:
        m = re.search(r"\s#", rest[i:])
        end = i + (m.start() if m else len(rest[i:]))
        while end > i and rest[end - 1] == " ":
            end -= 1
    tail = rest[end:]
    if tail.strip() and not tail.strip().startswith("#"):
        raise ValueError(tail)
    return i, end, tail


def scalar_text(value: str | bool) -> str:
    """一行的 YAML 标量：解析回来就是原样的字符串、又只有安全的字符时不加引号，否则写成 JSON 的双引号字符串（YAML 认）。
    布尔值写成 true、false。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if _PLAIN.match(value):
        try:
            if yaml.safe_load(value) == value:
                return value
        except yaml.YAMLError:
            pass
    return json.dumps(value, ensure_ascii=False)


def list_text(items: list[str]) -> str:
    def plain(i: str) -> bool:
        try:
            return bool(_PLAIN_ITEM.match(i)) and yaml.safe_load(i) == i
        except yaml.YAMLError:  # 例如 @src：YAML 里 @ 不能开头，要加引号
            return False
    return "[" + ", ".join(i if plain(i) else json.dumps(i, ensure_ascii=False) for i in items) + "]"


def _block_end(lines: list[str], i: int, indent: int, dash_same: bool = False) -> int:
    """第 i 行（缩进 indent 的键或列表项）管到哪一行（不含）：之后缩进更深的行；dash_same 时同一缩进的列表项（- ）也算。
    末尾的空行和注释不算进来，它们留给后面的内容。"""
    last = i
    for j in range(i + 1, len(lines)):
        if not _content(lines[j]):
            continue
        ind = _indent_of(lines[j], j)
        stripped = lines[j].lstrip(" ")
        if ind > indent or (dash_same and ind == indent and (stripped.startswith("- ") or stripped.rstrip("\r\n") == "-")):
            last = j
            continue
        break
    return last + 1


def _find_key(lines: list[str], key: str, start: int, end: int, indent: int | None) -> int | None:
    """[start, end) 里缩进正好是 indent（None：第一个有内容的行的缩进）的 key: 行。"""
    want = indent
    for j in range(start, end):
        if not _content(lines[j]):
            continue
        ind = _indent_of(lines[j], j)
        if want is None:
            want = ind
        if ind != want:
            continue
        found = _parse_key(lines[j])
        if found and found[1] == key:
            return j
    return None


def _child_indent(lines: list[str], i: int, end: int, parent_indent: int) -> int:
    for j in range(i + 1, end):
        if _content(lines[j]):
            return _indent_of(lines[j], j)
    return parent_indent + 2


def _verify(old_text: str, new_text: str, expect: dict, line_no: int, what: str) -> None:
    """改完之后核对：重新解析出来的内容等于“原来的内容只改了目标的键”。核对不过就不写。"""
    try:
        got = parse_yaml(new_text)
    except yaml.YAMLError as e:
        raise Unsupported(f"改完之后 aipm.yaml 解析不了（{e}），没有写。请手工改第 {line_no} 行附近的 {what}。") from None
    if got != expect:
        raise Unsupported(f"改完之后核对不过：除了 {what}，别的内容也会跟着变，或者 {what} 没变成新值（文件在这里的写法引擎没法只改一处）。"
                          f"没有写。请手工改 aipm.yaml 第 {line_no} 行附近的 {what}。")


def _scalar_line(line: str, n: int, key: str, value_text: str, flow_list: bool = False) -> str:
    found = _parse_key(line)
    assert found is not None
    indent, _, rest = found
    try:
        start, end, tail = _scan_value(rest)
    except ValueError:
        raise Unsupported(f"aipm.yaml 第 {n + 1} 行的 {key} 写法引擎读不懂（值后面还有别的内容），没法只改这一处。请手工改。") from None
    current = rest[start:end]
    if current[:1] in _UNSUPPORTED_START or (current[:1] == "[" and not flow_list):
        raise Unsupported(f"aipm.yaml 第 {n + 1} 行的 {key} 写成了多行、锚点、引用或流式写法（{current[:20]}），引擎没法只改这一处。请手工改这一行。")
    prefix = " " * indent + key + ":"
    if start == end:  # 原来没有值（可能有注释）
        return f"{prefix} {value_text}" + (f"  {tail.strip()}" if tail.strip() else "") + _eol(line)
    return prefix + rest[:start] + value_text + tail + _eol(line)


def set_scalar(text: str, key: str, value: str | bool | list) -> str:
    """把 key（base_branch、agents.command、isolation.session.replace_claude_sandbox……，用点分开的几层）改成 value：
    只替换那一行；没有这个键时在它上一层的那一节末尾加上（上一层也没有时连同上一层一起加），核对后返回新文本。
    value 是列表时写成一行的流式列表（[A, B]），原来那一行也只能是流式列表或空的（agents.env 用）。"""
    old = parse_yaml(text) or {}
    if not isinstance(old, dict):
        raise Unsupported("aipm.yaml 的内容不是一个映射，没法改。")
    lines = _lines(text)
    parts = key.split(".")
    flow_list = isinstance(value, list)
    vt = list_text([str(x) for x in value]) if flow_list else scalar_text(value)
    start, end, indent = 0, len(lines), 0  # 在哪几行里找这一层的键，这一层的缩进
    for depth, part in enumerate(parts):
        i = _find_key(lines, part, start, end, indent)
        if i is None:  # 这一层没有：把剩下的几层一起加上
            rest = parts[depth:]
            block = [" " * (indent + 2 * k) + (f"{name}: {vt}\n" if k == len(rest) - 1 else f"{name}:\n") for k, name in enumerate(rest)]
            if depth == 0:
                new_lines = lines + ([] if not lines or lines[-1].endswith("\n") else ["\n"]) + block
                line_no = len(new_lines)
            else:
                new_lines = lines[:end] + block + lines[end:]
                line_no = end + len(block)
            break
        if depth == len(parts) - 1:
            _no_continuation(lines, i, indent, key)
            new_lines = lines[:i] + [_scalar_line(lines[i], i, part, vt, flow_list)] + lines[i + 1:]
            line_no = i + 1
            break
        _, _, prest = _parse_key(lines[i])
        if prest.strip() and not prest.strip().startswith("#"):
            raise Unsupported(f"aipm.yaml 第 {i + 1} 行的 {part} 写成了一行（{prest.strip()[:30]}），引擎没法只改其中的 "
                              f"{'.'.join(parts[depth + 1:])}。请手工改。")
        block_end = _block_end(lines, i, indent)
        start, end, indent = i + 1, block_end, _child_indent(lines, i, block_end, indent)
    new_text = "".join(new_lines)
    expect = copy.deepcopy(old)
    cur = expect
    for depth, part in enumerate(parts[:-1]):
        if not isinstance(cur.get(part), dict):
            if cur.get(part) is not None:
                raise Unsupported(f"aipm.yaml 里的 {'.'.join(parts[:depth + 1])} 不是一个映射，没法改其中的 {parts[-1]}。请手工改。")
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value
    _verify(text, new_text, expect, line_no, key)
    return new_text


def _no_continuation(lines: list[str], i: int, indent: int, key: str) -> None:
    """值写成了多行（下一行缩进更深）时引擎不改：只替换一行会留下后面那几行。"""
    if _block_end(lines, i, indent) > i + 1:
        raise Unsupported(f"aipm.yaml 第 {i + 1} 行的 {key} 写成了多行，引擎没法只改这一处。请手工改第 {i + 1} 行到第 {_block_end(lines, i, indent)} 行。")


# ---------- 审批人：只动那一项的那几行 ----------

@dataclass
class _List:
    approvals: int | None      # approvals: 那一行
    key: int | None            # approvers: 那一行
    key_indent: int
    end: int                   # 列表管到哪一行（不含）
    items: list[tuple[int, int]]  # 每一项的 [开始, 结束)
    dash_indent: int
    flow_empty: bool           # 写的是 approvers: []


def _locate(lines: list[str]) -> _List:
    a = _find_key(lines, "approvals", 0, len(lines), 0)
    if a is None:
        return _List(None, None, 2, len(lines), [], 4, False)
    _, _, arest = _parse_key(lines[a])
    if arest.strip() and not arest.strip().startswith("#"):
        raise Unsupported(f"aipm.yaml 第 {a + 1} 行的 approvals 写成了一行，引擎没法只改其中的审批人。请手工改。")
    aend = _block_end(lines, a, 0)
    indent = _child_indent(lines, a, aend, 0)
    k = _find_key(lines, "approvers", a + 1, aend, indent)
    if k is None:
        return _List(a, None, indent, aend, [], indent + 2, False)
    _, _, krest = _parse_key(lines[k])
    try:
        start, stop, _ = _scan_value(krest)
    except ValueError:
        raise Unsupported(f"aipm.yaml 第 {k + 1} 行的 approvers 写法引擎读不懂。请手工改。") from None
    value = krest[start:stop]
    if value == "[]":
        return _List(a, k, indent, k + 1, [], indent + 2, True)
    if value:
        raise Unsupported(f"aipm.yaml 第 {k + 1} 行的 approvers 写成了一行（{value[:30]}），引擎没法只改其中一项。请改成每人一项的写法，或手工改。")
    end = _block_end(lines, k, indent, dash_same=True)
    items, dash = [], None
    for j in range(k + 1, end):
        if not _content(lines[j]):
            continue
        ind = _indent_of(lines[j], j)
        stripped = lines[j].lstrip(" ").rstrip("\r\n")
        if dash is None:
            if not (stripped.startswith("- ") or stripped == "-"):
                raise Unsupported(f"aipm.yaml 第 {j + 1} 行：approvers 下面应当是每人一项的列表（- name: ...）。请手工改。")
            dash = ind
        if ind == dash and (stripped.startswith("- ") or stripped == "-"):
            if stripped[2:].lstrip().startswith(("{", "&", "*", "!")):
                raise Unsupported(f"aipm.yaml 第 {j + 1} 行的审批人写成了流式写法、锚点或引用，引擎没法只改其中一项。请手工改。")
            items.append([j, j + 1])
        elif ind <= dash:
            raise Unsupported(f"aipm.yaml 第 {j + 1} 行的缩进和审批人列表对不上。请手工改。")
        if items:
            items[-1][1] = j + 1
    return _List(a, k, indent, end, [tuple(x) for x in items], dash if dash is not None else indent + 2, False)


def _item_lines(a: dict, dash: int) -> list[str]:
    pad = " " * (dash + 2)
    out = [" " * dash + f"- name: {scalar_text(a['name'])}\n", f"{pad}key: {json.dumps(a['key'], ensure_ascii=False)}\n",
           f"{pad}can: {list_text(a['can'])}\n"]
    if a.get("forge"):
        out.append(f"{pad}forge: {scalar_text(a['forge'])}\n")
    return out


def _item_name(lines: list[str], start: int, end: int, dash: int) -> str | None:
    first = lines[start]
    body = first[:dash] + " " + first[dash + 1:]  # 把 “- ” 换成两个空格，就是一行普通的键
    found = _parse_key(body)
    candidates = [(start, body)] if found else []
    candidates += [(j, lines[j]) for j in range(start + 1, end)]
    for _, line in candidates:
        k = _parse_key(line)
        if k and k[1] == "name":
            try:
                s, e, _ = _scan_value(k[2])
            except ValueError:
                return None
            try:
                return str(yaml.safe_load(k[2][s:e]))
            except yaml.YAMLError:
                return None
    return None


def _field_indent(lines: list[str], start: int, end: int, dash: int) -> int:
    first = lines[start].rstrip("\r\n")
    rest = first[dash + 1:]
    if rest.strip():
        return dash + 1 + (len(rest) - len(rest.lstrip(" ")))
    for j in range(start + 1, end):
        if _content(lines[j]):
            return _indent_of(lines[j], j)
    return dash + 2


def _read_text(project: Project) -> str:
    path = file_path(project)
    if not path.is_file():
        raise AipmError("找不到 aipm.yaml。请先执行 aipm init。")
    return path.read_text(encoding="utf-8")


def _expected_approvers(old: dict) -> tuple[dict, list]:
    expect = copy.deepcopy(old)
    approvals = expect.get("approvals")
    if approvals is None:
        approvals = expect["approvals"] = {}
    if not isinstance(approvals, dict):
        raise Unsupported("aipm.yaml 里的 approvals 不是一个映射。请手工改。")
    current = approvals.get("approvers")
    if current is None:
        current = []
    if not isinstance(current, list):
        raise Unsupported("aipm.yaml 里的 approvals.approvers 不是一个列表。请手工改。")
    approvals["approvers"] = current
    return expect, current


def add_approver(text: str, a: dict) -> str:
    old = parse_yaml(text) or {}
    expect, current = _expected_approvers(old)
    current.append(dict(a))
    lines = _lines(text)
    loc = _locate(lines)
    if loc.approvals is None:
        tail = [] if not lines or lines[-1].endswith("\n") else ["\n"]
        new_lines = lines + tail + ["approvals:\n", "  approvers:\n"] + _item_lines(a, 4)
        line_no = len(lines) + 1
    elif loc.key is None:
        new_lines = lines[:loc.end] + [" " * loc.key_indent + "approvers:\n"] + _item_lines(a, loc.key_indent + 2) + lines[loc.end:]
        line_no = loc.end + 1
    elif loc.flow_empty:
        k = loc.key
        _, _, krest = _parse_key(lines[k])
        start, stop, tail = _scan_value(krest)
        head = " " * loc.key_indent + "approvers:" + (f"  {tail.strip()}" if tail.strip() else "") + _eol(lines[k])
        if not head.endswith("\n"):
            head += "\n"
        new_lines = lines[:k] + [head] + _item_lines(a, loc.key_indent + 2) + lines[k + 1:]
        line_no = k + 1
    else:
        at = loc.items[-1][1] if loc.items else loc.key + 1
        dash = loc.dash_indent
        new_lines = lines[:at] + _item_lines(a, dash) + lines[at:]
        line_no = at + 1
    new_text = "".join(new_lines)
    _verify(text, new_text, expect, line_no, f"审批人 {a['name']}")
    return new_text


def _find_item(lines: list[str], loc: _List, name: str) -> tuple[int, int]:
    for start, end in loc.items:
        if _item_name(lines, start, end, loc.dash_indent) == name:
            return start, end
    raise AipmError(f"审批人名单里没有 {name}。")


def remove_approver(text: str, name: str) -> str:
    old = parse_yaml(text) or {}
    expect, current = _expected_approvers(old)
    expect["approvals"]["approvers"] = [x for x in current if not (isinstance(x, dict) and x.get("name") == name)]
    lines = _lines(text)
    loc = _locate(lines)
    if loc.key is None or loc.flow_empty:
        raise AipmError(f"审批人名单里没有 {name}。")
    start, end = _find_item(lines, loc, name)
    if len(loc.items) == 1:  # 删掉最后一项：写成 approvers: []，不然解析出来是 null
        _, _, krest = _parse_key(lines[loc.key])
        _, _, tail = _scan_value(krest)
        head = " " * loc.key_indent + "approvers: []" + (f"  {tail.strip()}" if tail.strip() else "") + (_eol(lines[loc.key]) or "\n")
        new_lines = lines[:loc.key] + [head] + lines[loc.key + 1:start] + lines[end:]
    else:
        new_lines = lines[:start] + lines[end:]
    new_text = "".join(new_lines)
    _verify(text, new_text, expect, start + 1, f"审批人 {name}")
    return new_text


def update_approver(text: str, name: str, changes: dict) -> str:
    """changes：要改的字段（key、can、forge；forge 为 None 表示去掉）。只改这一项里这些字段的那几行。"""
    old = parse_yaml(text) or {}
    expect, current = _expected_approvers(old)
    target = next((x for x in current if isinstance(x, dict) and x.get("name") == name), None)
    if target is None:
        raise AipmError(f"审批人名单里没有 {name}。")
    for field, value in changes.items():
        if value is None:
            target.pop(field, None)
        else:
            target[field] = value
    lines = _lines(text)
    loc = _locate(lines)
    start, end = _find_item(lines, loc, name)
    item = lines[start:end]
    findent = _field_indent(lines, start, end, loc.dash_indent)
    first_body = lines[start][:loc.dash_indent] + " " + lines[start][loc.dash_indent + 1:]
    for field, value in changes.items():
        rows = [first_body] + item[1:]
        hit = None
        for idx, line in enumerate(rows):
            k = _parse_key(line)
            if k and k[0] == findent and k[1] == field and _content(line):
                hit = idx
                break
        if hit is not None:
            stop = _block_end(rows, hit, findent)  # 写成块状列表的 can 连同下面那几行一起换掉
            if value is None:
                replacement = []
            else:
                vt = list_text(value) if field == "can" else json.dumps(value, ensure_ascii=False) if field == "key" else scalar_text(value)
                if hit == 0:
                    raise Unsupported(f"aipm.yaml 第 {start + 1} 行：审批人这一项的第一行是 {field}，引擎没法只改它。请手工改。")
                replacement = [" " * findent + f"{field}: {vt}" + (_eol(rows[hit]) or "\n")]
                if stop == hit + 1:  # 同一行：保留后面的注释
                    k = _parse_key(rows[hit])
                    try:
                        s, e, tail = _scan_value(k[2])
                    except ValueError:
                        raise Unsupported(f"aipm.yaml 第 {start + hit + 1} 行的 {field} 写法引擎读不懂。请手工改。") from None
                    if k[2][s:e][:1] in _UNSUPPORTED_START:
                        raise Unsupported(f"aipm.yaml 第 {start + hit + 1} 行的 {field} 写成了多行、锚点或引用，引擎没法只改这一处。请手工改。")
                    replacement = [" " * findent + f"{field}:" + k[2][:s] + vt + tail + (_eol(rows[hit]) or "\n")]
            item = item[:hit] + replacement + item[stop:]
        elif value is not None:
            vt = list_text(value) if field == "can" else json.dumps(value, ensure_ascii=False) if field == "key" else scalar_text(value)
            last = max(i for i, line in enumerate(item) if _content(line)) + 1
            item = item[:last] + [" " * findent + f"{field}: {vt}\n"] + item[last:]
    new_text = "".join(lines[:start] + item + lines[end:])
    _verify(text, new_text, expect, start + 1, f"审批人 {name}")
    return new_text


# ---------- 命令用的入口：校验、改文件 ----------

def lock(project: Project):
    """读、改、写 aipm.yaml 期间拿着的锁（本机的，同一个线程里可以重入）：人在设置里改和调度器写测试指令同时发生时，两处都留下。"""
    return held_lock(project.root / ".aipm" / "locks" / "aipm.yaml.lock")


def _locked(change):
    @wraps(change)
    def run(project: Project, *args, **kwargs):
        with lock(project):
            return change(project, *args, **kwargs)
    return run


def write(project: Project, text: str) -> None:
    """写回主检出的 aipm.yaml：先写临时文件再改名。不提交、不推送。"""
    path = file_path(project)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def check_choice(key: str, value) -> str | bool:
    """只能取几个值的项（CHOICES）。true、false 的返回布尔值。"""
    text = str(value or "").strip()
    if text not in CHOICES[key]:
        raise AipmError(f"{key} 只能是 {' 或 '.join(CHOICES[key])}，不是 {text or '（空）'}。")
    return text == "true" if key in BOOLEANS else text


@_locked
def set_value(project: Project, key: str, value: str) -> tuple[object, str | bool]:
    """改一项（不是审批人）。返回（原来的值，新值）。"""
    if key not in SCALARS:
        if key == "approvals.approvers":
            raise AipmError("审批人用 aipm config approver add / update / remove 改。")
        raise AipmError(f"不认识的键 {key}。能改的是：{'、'.join(SCALARS)}；审批人用 aipm config approver。")
    if key == "base_branch":
        new = check_base_branch(project, value)
    elif key in CHOICES:
        new = check_choice(key, value)
    else:
        new = check_command(key, value)
    text = _read_text(project)
    old = _get(parse_yaml(text) or {}, key)
    if old == new:
        return old, new
    write(project, set_scalar(text, key, new))
    return old, new


@_locked
def set_paths(project: Project, name: str, globs: list[str]) -> None:
    """改 paths 里的一项（源码、测试目录）。只给项目初始化用：它决定角色能写哪里，值由 onboard 核对过。"""
    write(project, set_scalar(_read_text(project), f"paths.{name}", globs))


@_locked
def allow_write(project: Project, role: str, paths: list[str]) -> list[str]:
    """给开发角色的可写范围（roles.<角色>.write）加上几个文件。只给 aipm answer --allow-write 用：哪些能加由它核对过。返回新的范围。"""
    text = _read_text(project)
    now_ = _get(parse_yaml(text) or {}, f"roles.{role}.write") or []
    if not isinstance(now_, list):
        raise Unsupported(f"aipm.yaml 的 roles.{role}.write 不是列表，没法改。请手工改。")
    want = list(dict.fromkeys([*map(str, now_), *paths]))
    if want != now_:
        write(project, set_scalar(text, f"roles.{role}.write", want))
    return want


def _approvers(text: str) -> list:
    found = _get(parse_yaml(text) or {}, "approvals.approvers")
    return found if isinstance(found, list) else []


def _keep_someone_who_approves(before: list, after: list, name: str) -> None:
    """改动之后没有任何一个能批准的人（can 里有 all、approve 或 approve:<阶段>）、而改动之前有：拒绝。
    不然要人批准的阶段一个都批准不了，连把人加回来之外的事都做不了。"""
    able = lambda xs: [x for x in xs if isinstance(x, dict) and can_approve(x)]
    if able(before) and not able(after):
        raise AipmError(f"这样改之后名单里就没有能批准的人了（{name} 是最后一个 can 里有 all、approve 或 approve:<阶段> 的）。"
                        "先用 aipm config approver add 加上另一个能批准的人，再改或删它。")


@_locked
def add(project: Project, name: str, key: str, can: list[str], forge: str | None) -> dict:
    text = _read_text(project)
    current = _approvers(text)
    entry = validate_approver({"name": name, "key": key, "can": can, "forge": forge})
    if any(isinstance(x, dict) and x.get("name") == entry["name"] for x in current):
        raise AipmError(f"审批人 {entry['name']} 已经登记过了。要改他的公钥或权限用 aipm config approver update --name {entry['name']}。")
    write(project, add_approver(text, entry))
    return entry


@_locked
def update(project: Project, name: str, key: str | None, can: list[str] | None, forge: str | None, drop_forge: bool) -> dict:
    text = _read_text(project)
    current = _approvers(text)
    found = next((x for x in current if isinstance(x, dict) and x.get("name") == name), None)
    if found is None:
        raise AipmError(f"审批人名单里没有 {name}。要新增用 aipm config approver add。")
    changes: dict = {}
    if key is not None:
        changes["key"] = check_key(key)
    if can is not None:
        changes["can"] = check_can(can)
    if drop_forge:
        changes["forge"] = None
    elif forge is not None:
        changes["forge"] = check_forge(forge)
    if not changes:
        raise AipmError("没有要改的：给 --public-key、--can、--forge 或 --no-forge。")
    merged = {**found, **{k: v for k, v in changes.items() if v is not None}}
    if changes.get("forge", "") is None:
        merged.pop("forge", None)
    entry = validate_approver({**merged, "can": merged.get("can") or ["all"]})
    after = [merged if x is found else x for x in current]
    _keep_someone_who_approves(current, after, name)
    write(project, update_approver(text, name, changes))
    return entry


@_locked
def rename(project: Project, name: str, new: str) -> dict:
    """改审批人的名字。只在这个名字还没签过任何东西时可以：签名是按名字核对的，改了名，以前签的批准和记录就都核对不过。"""
    text = _read_text(project)
    current = _approvers(text)
    found = next((x for x in current if isinstance(x, dict) and x.get("name") == name), None)
    if found is None:
        raise AipmError(f"审批人名单里没有 {name}。")
    entry = validate_approver({**found, "name": new, "can": found.get("can") or ["all"]})
    if any(isinstance(x, dict) and x.get("name") == entry["name"] for x in current):
        raise AipmError(f"审批人 {entry['name']} 已经登记过了，换一个名字。")
    signed = sum(1 for e in read_jsonl(project.state_root / "audit" / "human.jsonl") if e.get("by") == name)
    if signed:
        raise AipmError(f"{name} 已经签过 {signed} 次，不能改名：签名按名字核对，改了名以前的批准就都核对不过。"
                        "要用别的名字，另外登记一个审批人，原来的留着。")
    write(project, remove_approver(add_approver(text, entry), name))
    return entry


@_locked
def remove(project: Project, name: str) -> dict:
    text = _read_text(project)
    current = _approvers(text)
    found = next((x for x in current if isinstance(x, dict) and x.get("name") == name), None)
    if found is None:
        raise AipmError(f"审批人名单里没有 {name}。")
    _keep_someone_who_approves(current, [x for x in current if x is not found], name)
    write(project, remove_approver(text, name))
    return found


def public_key_arg(value: str) -> str:
    """--public-key 可以直接给公钥那一行，也可以给 .pub 文件的路径。"""
    path = Path(os.path.expanduser(value))
    if not value.strip().startswith(KEY_TYPES) and path.is_file():
        text = path.read_text(encoding="utf-8").strip()
        if "PRIVATE KEY" in text:
            raise AipmError(f"{value} 是私钥。给公钥（.pub）文件，私钥不要交给任何命令登记。")
        return text
    return value


# ---------- agents.env：会话还能拿到的环境变量的名字（aipm config env add|remove） ----------
# 只列名字，值在运行调度器的环境里（例如 claude setup-token 的令牌 CLAUDE_CODE_OAUTH_TOKEN：令牌本身不能写进 aipm.yaml，它会提交进仓库）。
# 一行的流式列表（模板里是 env: []）整行换掉；每项一行的块状列表只加、删那一行。

def check_env_name(name) -> str:
    value = str(name or "").strip()
    if not ENV_NAME.match(value):
        raise AipmError(f"环境变量的名字 {value or '（空）'} 不合规：只能用大写字母、数字和下划线，不以数字开头（例如 CLAUDE_CODE_OAUTH_TOKEN）。"
                        "以 * 结尾的前缀请手工写进 aipm.yaml 的 agents.env。")
    return value


def env_refusal(project: Project, name: str) -> str | None:
    """引擎不会因为 agents.env 列了它就交给会话的名字：说明原因（agents.session_env 的规则）。"""
    from . import agents, forge  # 避免循环导入
    if name in agents.NOT_FOR_SESSIONS:
        return (f"{name} 是引擎自己的变量（审批和桥接的密钥、这次会话的任务、工作区、设置文件……），引擎从不把它交给会话，"
                "列进 agents.env 也不会给。")
    if name in forge.secret_env(project):
        return f"{name} 是代码托管平台的令牌（forge.secret_env 里列的），会话和检查命令一律拿不到，列进 agents.env 也不会给（第 21 节）。"
    if name in agents.SESSION_ENV or name.startswith(("LC_", "AIPM_")):
        return f"{name} 引擎本来就交给会话（运行所必需的几个、LC_*、引擎自己的 AIPM_*），不用列进 agents.env。"
    return None


def _env_list(text: str) -> list:
    found = _get(parse_yaml(text) or {}, "agents.env")
    if found is None:
        return []
    if not isinstance(found, list):
        raise Unsupported("aipm.yaml 里的 agents.env 不是一个列表。请手工改成 env: [名字, ...]。")
    return found


def _find_path(lines: list[str], parts: list[str]) -> tuple[int | None, int]:
    """几层的键（agents.env）在哪一行、它的缩进。没有时 (None, _)。和 set_scalar 一样一层一层地找。"""
    start, end, indent = 0, len(lines), 0
    for depth, part in enumerate(parts):
        i = _find_key(lines, part, start, end, indent)
        if i is None:
            return None, indent
        if depth == len(parts) - 1:
            return i, indent
        _, _, prest = _parse_key(lines[i])
        if prest.strip() and not prest.strip().startswith("#"):
            return None, indent  # 上一层写成了一行：交给 set_scalar 报告
        block_end = _block_end(lines, i, indent)
        start, end, indent = i + 1, block_end, _child_indent(lines, i, block_end, indent)
    return None, indent


def _block_items(lines: list[str], i: int, indent: int, key: str) -> tuple[int, list[tuple[int, object]]]:
    """块状列表（key: 下面每项一行 - X）：每一项所在的行和它的值。一项写成多行、流式、锚点时不改。"""
    end = _block_end(lines, i, indent, dash_same=True)
    dash, items = None, []
    for j in range(i + 1, end):
        if not _content(lines[j]):
            continue
        ind = _indent_of(lines[j], j)
        stripped = lines[j].lstrip(" ").rstrip("\r\n")
        if dash is None:
            dash = ind
        if ind != dash or not stripped.startswith("- "):
            raise Unsupported(f"aipm.yaml 第 {j + 1} 行：{key} 下面应当是每项一行的列表（- 名字）。请手工改。")
        body = stripped[2:]
        if body.lstrip()[:1] in _UNSUPPORTED_START or body.lstrip()[:1] in ("[", "-"):
            raise Unsupported(f"aipm.yaml 第 {j + 1} 行的 {key} 这一项写成了流式、锚点或引用，引擎没法只改这一处。请手工改。")
        try:
            items.append((j, yaml.safe_load(body)))
        except yaml.YAMLError:
            raise Unsupported(f"aipm.yaml 第 {j + 1} 行的 {key} 这一项写法引擎读不懂。请手工改。") from None
    return (dash if dash is not None else indent + 2), items


def set_env_list(text: str, add: str | None = None, remove: str | None = None) -> str:
    """agents.env 加一个名字或删一个名字，核对后返回新文本。"""
    key = "agents.env"
    old = parse_yaml(text) or {}
    current = _env_list(text)
    want = [x for x in current if x != remove] + ([add] if add is not None else [])
    lines = _lines(text)
    i, indent = _find_path(lines, key.split("."))
    if i is not None:
        _, _, rest = _parse_key(lines[i])
        try:
            start, end, tail = _scan_value(rest)
        except ValueError:
            raise Unsupported(f"aipm.yaml 第 {i + 1} 行的 {key} 写法引擎读不懂。请手工改。") from None
        if not rest[start:end] and _block_end(lines, i, indent) > i + 1:  # 每项一行的块状列表
            dash, items = _block_items(lines, i, indent, key)
            if add is not None:
                at = items[-1][0] + 1 if items else i + 1
                new_lines = lines[:at] + [" " * dash + f"- {list_text([add])[1:-1]}\n"] + lines[at:]
                line_no = at + 1
            else:
                drop = {j for j, v in items if v == remove}
                if len(drop) == len(items):  # 删光了：写成 env: []，不然解析出来是 null
                    head = " " * indent + "env: []" + (f"  {tail.strip()}" if tail.strip() else "") + (_eol(lines[i]) or "\n")
                    new_lines = lines[:i] + [head] + [ln for j, ln in enumerate(lines[i + 1:], i + 1) if j not in drop]
                else:
                    new_lines = [ln for j, ln in enumerate(lines) if j not in drop]
                line_no = i + 1
            new_text = "".join(new_lines)
            expect = copy.deepcopy(old)
            expect.setdefault("agents", {})["env"] = want
            _verify(text, new_text, expect, line_no, key)
            return new_text
    return set_scalar(text, key, want)


@_locked
def env_add(project: Project, name: str) -> tuple[list, list, str | None]:
    """把名字加进 agents.env。返回（原来的，现在的，已经由哪个前缀覆盖）；已经列了或被前缀覆盖时不改文件。"""
    name = check_env_name(name)
    why = env_refusal(project, name)
    if why:
        raise AipmError(why)
    text = _read_text(project)
    current = _env_list(text)
    if name in current:
        return current, current, None
    cover = next((str(x) for x in current if str(x).endswith("*") and name.startswith(str(x)[:-1])), None)
    if cover:
        return current, current, cover
    new_text = set_env_list(text, add=name)
    write(project, new_text)
    return current, _env_list(new_text), None


@_locked
def env_remove(project: Project, name: str) -> tuple[list, list]:
    """从 agents.env 删掉这个名字（只删正好是它的那一项，前缀不动）。没有列时不改文件。"""
    name = check_env_name(name)
    text = _read_text(project)
    current = _env_list(text)
    if name not in current:
        return current, current
    new_text = set_env_list(text, remove=name)
    write(project, new_text)
    return current, _env_list(new_text)
