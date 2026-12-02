"""契约检查。

两件事：
1. 兼容性：契约的新版本相对旧版本，有没有不向后兼容的改动。用于变更请求落实、通道升级、条件审批、闸门 A5。
2. 一致性：实现是否符合契约。用于 deploy 闸门 R2。

契约分种类（审查报告 G2，规则见 docs/design/02-engine.md 第 24 节）：内置的三种（api：OpenAPI，ui：页面清单，schema：SQL 结构）
有引擎自己的核对；别的种类（gRPC、消息、命令行、SDK、移动端……）写在 aipm.yaml 的 contracts.kinds 里，
兼容性和一致性由项目的命令判定，命令只经过 checks.run（检查命令的唯一入口，白名单环境变量）。

判定全部是确定性的。判定不了不等于兼容：
- 没有配置兼容性核对的种类、不属于任何种类的契约文件，任何改动都按不兼容处理（通道升级、要迁移和回滚方案）；
- 核对命令超时、出错、输出读不懂、种类的配置写错了，按不兼容处理，并且归人（Finding.undetermined）；
- 一致性核对不了又没有在 conformance.skip 里明确放弃的，算不一致。
"""
from __future__ import annotations

import json
import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import permissions
from .repo import BUILTIN_CONTRACT_FILES, AipmError, Change, Project, git, git_show, parse_yaml, schema_errors

API, UI, SCHEMA = BUILTIN_CONTRACT_FILES
METHODS = ("get", "put", "post", "delete", "patch", "head", "options")


# ---------- OpenAPI ----------

def _resolve(doc: dict, node, depth: int = 0):
    while isinstance(node, dict) and "$ref" in node and depth < 20:
        target = doc
        for part in node["$ref"].lstrip("#/").split("/"):
            target = (target or {}).get(part.replace("~1", "/").replace("~0", "~"))
        node, depth = target, depth + 1
    return node if isinstance(node, dict) else {}


def _schema_diff(old_doc, new_doc, old, new, where: str, direction: str, depth: int = 0) -> list[str]:
    """direction：request 表示客户端发给服务端的数据，response 表示服务端返回的数据。"""
    old, new = _resolve(old_doc, old), _resolve(new_doc, new)
    if depth > 12 or not old:
        return []
    out = []
    if old.get("type") != new.get("type"):
        return [f"{where} 的类型从 {old.get('type')} 变为 {new.get('type')}"]
    removed = [v for v in old.get("enum") or [] if v not in (new.get("enum") or old.get("enum") or [])]
    if removed:
        out.append(f"{where} 的枚举值被移除：{', '.join(map(str, removed))}")
    if direction == "request":
        added = [v for v in new.get("enum") or [] if old.get("enum") is None]
        if added:
            out.append(f"{where} 新增了取值限制")
    old_props, new_props = old.get("properties") or {}, new.get("properties") or {}
    old_req, new_req = set(old.get("required") or []), set(new.get("required") or [])
    for name, sub in old_props.items():
        if name not in new_props:
            out.append(f"{where}.{name} 被移除")
        else:
            out += _schema_diff(old_doc, new_doc, sub, new_props[name], f"{where}.{name}", direction, depth + 1)
    if direction == "request":
        for name in sorted(new_req - old_req):
            out.append(f"{where}.{name} 变成了必填")
    else:
        for name in sorted(old_req - new_req):
            if name in new_props:
                out.append(f"{where}.{name} 不再保证返回")
    if old.get("items") is not None:
        out += _schema_diff(old_doc, new_doc, old.get("items"), new.get("items") or {}, f"{where}[]", direction, depth + 1)
    return out


def _json_schema(doc: dict, holder: dict):
    content = (_resolve(doc, holder).get("content") or {})
    body = content.get("application/json") or next(iter(content.values()), {})
    return body.get("schema")


def openapi_breaking(old: dict, new: dict) -> list[str]:
    out = []
    new_paths = new.get("paths") or {}
    for path, old_item in (old.get("paths") or {}).items():
        if path not in new_paths:
            out.append(f"接口 {path} 被移除")
            continue
        for method in METHODS:
            if method not in (old_item or {}):
                continue
            where = f"{method.upper()} {path}"
            old_op, new_op = old_item[method] or {}, (new_paths[path] or {}).get(method)
            if new_op is None:
                out.append(f"{where} 被移除")
                continue
            old_params = {(p.get("in"), p.get("name")): p for p in map(lambda p: _resolve(old, p), old_op.get("parameters") or [])}
            new_params = {(p.get("in"), p.get("name")): p for p in map(lambda p: _resolve(new, p), new_op.get("parameters") or [])}
            for key, p in new_params.items():
                if p.get("required") and not (old_params.get(key) or {}).get("required"):
                    out.append(f"{where} 的参数 {key[1]} 变成了必填")
            for key, p in old_params.items():
                if key in new_params:
                    out += _schema_diff(old, new, p.get("schema"), new_params[key].get("schema") or {},
                                        f"{where} 的参数 {key[1]}", "request")
            if old_op.get("requestBody") is not None:
                if new_op.get("requestBody") is None:
                    out.append(f"{where} 不再接受请求体")
                else:
                    out += _schema_diff(old, new, _json_schema(old, old_op["requestBody"]), _json_schema(new, new_op["requestBody"]) or {},
                                        f"{where} 的请求体", "request")
            elif _resolve(new, new_op.get("requestBody") or {}).get("required"):
                out.append(f"{where} 新增了必填的请求体")
            for code, old_resp in (old_op.get("responses") or {}).items():
                new_resp = (new_op.get("responses") or {}).get(code)
                if new_resp is None:
                    out.append(f"{where} 不再返回 {code}")
                else:
                    out += _schema_diff(old, new, _json_schema(old, old_resp), _json_schema(new, new_resp) or {},
                                        f"{where} 的 {code} 响应", "response")
    return out


def openapi_extra(contract: dict, impl: dict) -> list[str]:
    """实现里有、契约里没有的接口。"""
    out = []
    for path, item in (impl.get("paths") or {}).items():
        for method in METHODS:
            if method in (item or {}) and method not in ((contract.get("paths") or {}).get(path) or {}):
                out.append(f"{method.upper()} {path}")
    return out


# ---------- 页面清单 ----------

def _testids(manifest: dict) -> dict[str, str]:
    out = {}
    for page in manifest.get("pages") or []:
        for item in (page.get("states") or []) + (page.get("elements") or []):
            if item.get("testid"):
                out[item["testid"]] = page.get("id")
    return out


def ui_breaking(old: dict, new: dict) -> list[str]:
    out = []
    new_pages = {p.get("id"): p for p in new.get("pages") or []}
    for page in old.get("pages") or []:
        if page.get("id") not in new_pages:
            out.append(f"页面 {page.get('id')} 被移除")
        elif page.get("route") != new_pages[page["id"]].get("route"):
            out.append(f"页面 {page['id']} 的路由从 {page.get('route')} 变为 {new_pages[page['id']].get('route')}")
    new_ids = _testids(new)
    out += [f"testid {t} 被移除或改名" for t in _testids(old) if t not in new_ids]
    return out


# ---------- 数据模型 ----------

_CREATE = re.compile(r"create\s+table\s+(?:if\s+not\s+exists\s+)?([\w.\"`]+)\s*\((.*)\)\s*$", re.I | re.S)
_TABLE_LEVEL = ("primary", "foreign", "unique", "check", "constraint", "exclude")


def _split_top_level(body: str) -> list[str]:
    parts, depth, cur = [], 0, []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [" ".join(p.split()) for p in parts if p.strip()]


def parse_sql(text: str) -> dict[str, dict] | None:
    """解析 CREATE TABLE。返回 {表: {"columns": {列: 定义}, "constraints": [..]}}；有解析不了的语句返回 None。"""
    text = re.sub(r"--[^\n]*", "", text)
    tables: dict[str, dict] = {}
    for stmt in (s.strip() for s in text.split(";")):
        if not stmt:
            continue
        head = stmt.lower()
        if not head.startswith("create table"):
            if head.startswith(("create index", "create unique index", "comment on", "create extension", "set ")):
                continue  # 不影响兼容性判定
            return None
        m = _CREATE.match(stmt)
        if not m:
            return None
        table = {"columns": {}, "constraints": []}
        for part in _split_top_level(m.group(2)):
            first = part.split()[0].lower().strip('"`')
            if first in _TABLE_LEVEL:
                table["constraints"].append(part.lower())
            else:
                table["columns"][first] = part.lower()
        tables[m.group(1).lower().strip('"`')] = table
    return tables


def sql_breaking(old_text: str, new_text: str) -> list[str]:
    old, new = parse_sql(old_text), parse_sql(new_text)
    if old is None or new is None:
        return ["schema.sql 里有引擎解析不了的语句，无法判断是否兼容，按不兼容处理"]
    out = []
    for name, table in old.items():
        if name not in new:
            out.append(f"表 {name} 被移除")
            continue
        for col, definition in table["columns"].items():
            if col not in new[name]["columns"]:
                out.append(f"{name}.{col} 被移除")
            elif definition != new[name]["columns"][col]:
                out.append(f"{name}.{col} 的定义被修改")
        for col, definition in new[name]["columns"].items():
            if col not in table["columns"] and "not null" in definition and "default" not in definition:
                out.append(f"{name}.{col} 是新增的非空列且没有默认值")
        for c in new[name]["constraints"]:
            if c not in table["constraints"]:
                out.append(f"表 {name} 新增了约束：{c}")
    return out


# ---------- 契约的种类 ----------

# 内置的三种：名字（conformance.skip 里用的也是它）、文件、引擎自己的核对
BUILTIN = {"api": API, "ui": UI, "schema": SCHEMA}
UNCLASSIFIED = "unclassified"   # 在 paths.contracts 里、但不属于任何种类的文件
RESERVED = {*BUILTIN, UNCLASSIFIED, "unchecked", "*", "config"}
_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,40}$")
KIND_KEYS = {"name", "files", "compat", "conform", "timeout_seconds", "description"}


@dataclass
class Kind:
    name: str
    files: list[str]
    builtin: bool = False
    compat: str = ""
    conform: str = ""
    timeout: float = 120.0

    @property
    def checked(self) -> bool:
        """改动兼不兼容引擎判定得了：内置的种类，或配置了 compat 命令的。"""
        return self.builtin or bool(self.compat)


def kinds(project: Project) -> tuple[list[Kind], list[str]]:
    """全部的契约种类：内置的三种，加上 aipm.yaml 的 contracts.kinds。返回（种类，配置的问题）。
    配置写错了的那一项不算进种类，问题由调用方按“判定不了”处理（不兼容、不一致、归人）。"""
    out = [Kind(name, [rel], builtin=True) for name, rel in BUILTIN.items()]
    raw = (project.config.get("contracts") or {})
    if not isinstance(raw, dict):
        return out, ["aipm.yaml 的 contracts 应当是一个映射（里面是 kinds 列表）"]
    listed = raw.get("kinds")
    if listed is None:
        return out, []
    if not isinstance(listed, list):
        return out, ["aipm.yaml 的 contracts.kinds 应当是一个列表"]
    problems, seen = [], set(BUILTIN)
    for i, item in enumerate(listed):
        where = f"contracts.kinds 第 {i + 1} 项"
        if not isinstance(item, dict):
            problems.append(f"{where} 不是映射")
            continue
        name = str(item.get("name") or "")
        where = f"contracts.kinds 的 {name or f'第 {i + 1} 项'}"
        bad = []
        if not _NAME.match(name):
            bad.append("name 只能是小写字母开头的字母、数字、- _")
        elif name in RESERVED or name in seen:
            bad.append(f"name {name} 和内置的种类、保留的名字（{'、'.join(sorted(RESERVED))}）或前面的种类重了")
        unknown = sorted(set(item) - KIND_KEYS)
        if unknown:
            bad.append(f"不认识的键 {'、'.join(unknown)}（可用的：{'、'.join(sorted(KIND_KEYS))}）")
        files = item.get("files")
        if not isinstance(files, list) or not files or not all(isinstance(f, str) and f.strip() for f in files):
            bad.append("files 要列出这种契约的文件（相对项目根目录，可以用通配符）")
        elif any(f.startswith("/") or ".." in Path(f).parts for f in files):
            bad.append("files 只能是项目里的相对路径")
        for key in ("compat", "conform"):
            if item.get(key) is not None and not isinstance(item.get(key), str):
                bad.append(f"{key} 应当是一条命令（字符串）")
        timeout = item.get("timeout_seconds", 120)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            bad.append("timeout_seconds 应当是正数")
        if bad:
            problems.append(f"{where}：{'；'.join(bad)}")
            continue
        seen.add(name)
        out.append(Kind(name, [str(f) for f in files], compat=str(item.get("compat") or "").strip(),
                        conform=str(item.get("conform") or "").strip(), timeout=float(timeout)))
    return out, problems


def kinds_of(project: Project, rel: str, known: list[Kind] | None = None) -> list[str]:
    """一个文件属于哪些种类。是契约文件（paths.contracts）却不属于任何种类的是 [unclassified]；不是契约文件是 []。"""
    known = known if known is not None else kinds(project)[0]
    rel = rel.strip().strip("`").strip()
    found = [k.name for k in known if (rel in k.files if k.builtin else permissions.matches(rel, k.files))]
    if found:
        return found
    return [UNCLASSIFIED] if permissions.matches(rel, permissions.named(project.config, "contracts")) else []


def kind_matches(project: Project, rel: str, wanted: list[str]) -> bool:
    """lanes.yaml 的 contract_breaking 条件：这个文件（或 Finding 的说明）属于列出的种类吗。
    写法：种类的名字；“*” 是任何契约；unchecked 是引擎判定不了的（没有配置 compat 的种类、不属于任何种类的文件）。"""
    if "*" in wanted:
        return True
    known = kinds(project)[0]
    by_name = {k.name: k for k in known}
    names = kinds_of(project, rel.split("：", 1)[0].split("（", 1)[0], known)
    if any(n in wanted for n in names):
        return True
    return "unchecked" in wanted and any(n == UNCLASSIFIED or not by_name[n].checked for n in names)


# ---------- 对比两个版本 ----------

@dataclass
class Finding:
    """一种契约（或不属于任何种类的文件）的不兼容改动。undetermined：核对本身失败了（超时、出错、输出读不懂、配置写错），
    按不兼容处理，并且要人看（通道校验 G2 失败、归人）。"""
    kind: str
    files: list[str]
    problems: list[str]
    undetermined: bool = False

    @property
    def label(self) -> str:
        if not self.files:
            return f"契约配置（{self.kind}）"
        shown = "、".join(self.files[:3]) + (f" 等 {len(self.files)} 个文件" if len(self.files) > 3 else "")
        return shown if self.kind in BUILTIN else f"{shown}（{self.kind}）"


def _load_yaml_text(text: str | None) -> dict | None:
    if text is None:
        return None
    data = parse_yaml(text)
    return data if isinstance(data, dict) else {}


def _at(root: Path, rev: str, rel: str) -> str | None:
    found = git_show(root, rev, rel)
    return found.decode("utf-8", errors="replace") if found is not None else None


def _current(root: Path, rel: str) -> str | None:
    path = root / rel
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _bytes_now(root: Path, rel: str) -> bytes | None:
    path = root / rel
    return path.read_bytes() if path.is_file() else None


def _prefixes(globs: list[str]) -> list[str]:
    """通配符之前的目录部分，用来缩小 git 列文件的范围。有一个没有固定目录的（例如 **/*.proto）就整个仓库都看。"""
    out = []
    for g in globs:
        cut = re.split(r"[*?\[]", g, 1)[0]
        base = cut if cut == g else cut.rsplit("/", 1)[0] if "/" in cut else ""
        if not base:
            return []
        out.append(base)
    return sorted(set(out))


def files_at(root: Path, rev: str, globs: list[str]) -> list[str]:
    """rev 里匹配这些通配符的文件。"""
    listed = git(root, "ls-tree", "-r", "-z", "--name-only", rev, "--", *_prefixes(globs))
    return sorted(f for f in (listed or "").split("\0") if f and permissions.matches(f, globs))


def files_now(change: Change, globs: list[str]) -> list[str]:
    """工作区里现在匹配这些通配符的文件（已跟踪的和没被忽略的新文件；不在 git 里时整个目录走一遍）。"""
    root = change.workspace
    if change.project.uses_git:
        listed = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *_prefixes(globs))
        names = [f for f in (listed or "").split("\0") if f]
    else:
        names = [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]
    return sorted({f for f in names if permissions.matches(f, globs) and (root / f).is_file()})


def _builtin_breaking(name: str, rel: str, old: str, new: str) -> list[str]:
    try:
        if name == "schema":
            return sql_breaking(old, new)
        fn = openapi_breaking if name == "api" else ui_breaking
        return fn(_load_yaml_text(old), _load_yaml_text(new))
    except yaml.YAMLError:
        return [f"{rel} 不是合法的 YAML"]


def compare(change: Change, rev: str) -> list[Finding]:
    """变更的工作区里的契约相对 rev 的不兼容改动，按种类分。git 判定不了时抛 GitFailure（闸门按失败处理）。"""
    project, root = change.project, change.workspace
    known, config_problems = kinds(project)
    out: list[Finding] = []
    if config_problems:
        out.append(Finding("config", [], [f"契约的配置写错了，判定不了契约的改动，按不兼容处理：{p}" for p in config_problems],
                           undetermined=True))
    for k in (k for k in known if k.builtin):
        rel = k.files[0]
        old, new = _at(root, rev, rel), _current(root, rel)
        if old is None:
            continue  # 旧版本里没有的内置契约：新增的接口、页面、表不影响已有的使用方
        found = [f"{rel} 被删除"] if new is None else _builtin_breaking(k.name, rel, old, new)
        if found:
            out.append(Finding(k.name, [rel], found))
    all_globs = permissions.named(project.config, "contracts")
    before, after = set(files_at(root, rev, all_globs)), set(files_now(change, all_globs))
    changed = sorted(f for f in before | after if f not in BUILTIN_CONTRACT_FILES
                     and (_at_bytes(root, rev, f) if f in before else None) != (_bytes_now(root, f) if f in after else None))
    claimed: set[str] = set()
    for k in (k for k in known if not k.builtin):
        mine = [f for f in changed if permissions.matches(f, k.files)]
        claimed.update(mine)
        if not mine:
            continue
        if not k.compat:
            out.append(Finding(k.name, mine, [f"契约种类 {k.name} 没有配置兼容性的核对方式（aipm.yaml 的 contracts.kinds 里的 compat），"
                                              "引擎判定不了这次改动兼不兼容，按不兼容处理"]))
            continue
        out.append(_run_compat(change, k, rev, sorted(f for f in before if permissions.matches(f, k.files)),
                               sorted(f for f in after if permissions.matches(f, k.files)), mine))
    loose = [f for f in changed if f not in claimed]
    if loose:
        out.append(Finding(UNCLASSIFIED, loose, ["这些契约文件不属于任何契约种类，引擎判定不了改动兼不兼容，按不兼容处理"
                                                 "（在 aipm.yaml 的 contracts.kinds 里给它们配一个种类和核对命令）"]))
    return [f for f in out if f.problems]


def _at_bytes(root: Path, rev: str, rel: str) -> bytes | None:
    return git_show(root, rev, rel)


def _run_compat(change: Change, k: Kind, rev: str, old_files: list[str], new_files: list[str], changed: list[str]) -> Finding:
    """运行一种契约的兼容性核对命令：{old}、{new} 是两个目录，里面按原来的相对路径放着这种契约在 rev 和现在的全部文件，
    {files} 是改动了的文件（已加引号）。标准输出是一个 JSON：{"compatible": true|false, "problems": ["..."]}，退出码 0。
    超时、退出码不是 0、输出不是这个格式、自相矛盾（兼容却列了问题），都按判定不了处理：不兼容，归人。"""
    from . import checks  # 避免循环导入

    root = change.workspace
    with tempfile.TemporaryDirectory(prefix="aipm-contract-") as tmp:
        old_dir, new_dir = Path(tmp) / "old", Path(tmp) / "new"
        old_dir.mkdir()
        new_dir.mkdir()
        for rel in old_files:
            data = _at_bytes(root, rev, rel)
            if data is not None:
                (old_dir / rel).parent.mkdir(parents=True, exist_ok=True)
                (old_dir / rel).write_bytes(data)
        for rel in new_files:
            (new_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / rel, new_dir / rel)
        subs = {"old": shlex.quote(str(old_dir)), "new": shlex.quote(str(new_dir)), "files": " ".join(shlex.quote(f) for f in changed)}
        r = checks.run(change.project, "contract_compat", k.compat, cwd=root, change=change, subs=subs, timeout=k.timeout,
                       reuse=False, where="变更的工作区")
    command = k.compat
    if r.timed_out:
        return Finding(k.name, changed, [f"兼容性核对超过 {k.timeout:g} 秒没有结束（{command}），判定不了，按不兼容处理"], undetermined=True)
    if r.returncode != 0:
        return Finding(k.name, changed, [f"兼容性核对出错（退出码 {r.returncode}：{command}），判定不了，按不兼容处理\n{r.tail(6)}"],
                       undetermined=True)
    try:
        data = json.loads(r.stdout.strip() or "null")
    except ValueError:
        data = None
    errors = schema_errors(data, "contract-compat") if isinstance(data, dict) else ["不是一个 JSON 对象"]
    if not errors and data["compatible"] and data.get("problems"):
        errors = ["说兼容，却列了不兼容的问题"]
    if errors:
        return Finding(k.name, changed, [f"兼容性核对的输出读不懂（{'；'.join(errors[:3])}：{command}），判定不了，按不兼容处理"],
                       undetermined=True)
    if data["compatible"]:
        return Finding(k.name, changed, [])
    return Finding(k.name, changed, [str(p) for p in data.get("problems") or []] or ["核对命令判定为不兼容（没有写原因）"])


def breaking_since(change: Change, rev: str) -> dict[str, list[str]]:
    """变更的工作区里的契约相对 rev 的不兼容改动（含判定不了的），按文件或种类分组。旧版本不存在的内置契约文件不算。"""
    return {f.label: f.problems for f in compare(change, rev)}


# ---------- 实现与契约的一致性 ----------

def _run(change: Change, command: str, kind: str, timeout: float = 600, subs: dict | None = None):
    """经过检查命令的唯一入口（checks.run）：在项目指定的环境里运行，环境变量是白名单。"""
    from . import checks  # 避免循环导入
    return checks.run(change.project, kind, command, cwd=change.workspace, change=change, timeout=timeout, subs=subs,
                      where="变更的工作区")


def conformance(change: Change) -> tuple[list[str], list[str]]:
    """变更的工作区里的实现和契约是否一致。返回 (不一致的问题, 说明)。检查不了又没有明确放弃的契约算问题。"""
    root = change.workspace
    config = change.project.config
    commands = config.get("commands") or {}
    skip = set((config.get("conformance") or {}).get("skip") or [])
    problems, notes = [], []

    ui_text = _current(root, UI)
    if ui_text and "ui" not in skip:
        ids = _testids(_load_yaml_text(ui_text) or {})
        src_globs = permissions.named(config, "src")
        haystack = []
        # 只进实现目录找，不遍历依赖和构建产物
        bases = {root / g.split("*", 1)[0].split("?", 1)[0].rstrip("/") for g in src_globs}
        for base in (b for b in bases if b.is_dir() and b != root):
            for path in base.rglob("*"):
                rel = path.relative_to(root).as_posix()
                if path.is_file() and permissions.matches(rel, src_globs) and path.stat().st_size < 2_000_000:
                    haystack.append(path.read_text(encoding="utf-8", errors="ignore"))
        blob = "\n".join(haystack)
        missing = [t for t in ids if t not in blob]
        if missing:
            problems.append(f"契约里的 testid 在实现代码中找不到：{', '.join(missing)}")
        else:
            notes.append(f"页面清单：{len(ids)} 个 testid 都能在实现中找到")

    api_text = _current(root, API)
    if api_text and (_load_yaml_text(api_text) or {}).get("paths") and "api" not in skip:
        command = commands.get("export_openapi")
        if not command:
            problems.append("契约里有接口定义，但没有配置 commands.export_openapi，无法核对实现。"
                            "配置它，或在 aipm.yaml 的 conformance.skip 里写明放弃 api 的核对")
        else:
            r = _run(change, command, "export_openapi")
            try:
                impl = parse_yaml(r.stdout) if r.returncode == 0 else None
            except yaml.YAMLError:
                impl = None
            if not isinstance(impl, dict):
                problems.append(f"导出实现的接口定义失败：{command}（" + ("超过 600 秒没有结束" if r.timed_out else f"退出码 {r.returncode}") + "）")
            else:
                contract = _load_yaml_text(api_text)
                problems += [f"实现不符合接口契约：{p}" for p in openapi_breaking(contract, impl)]
                problems += [f"实现了契约之外的接口：{p}" for p in openapi_extra(contract, impl)]
                if not problems:
                    notes.append("接口：实现与契约一致")

    if (_current(root, SCHEMA) or "").strip() and "schema" not in skip:
        command = commands.get("check_schema")
        if not command:
            problems.append("契约里有数据模型，但没有配置 commands.check_schema，无法核对实际的库结构。"
                            "配置它，或在 aipm.yaml 的 conformance.skip 里写明放弃 schema 的核对")
        else:
            r = _run(change, command, "check_schema")
            if r.returncode != 0:
                problems.append(f"数据模型核对失败（" + ("超过 600 秒没有结束" if r.timed_out else f"退出码 {r.returncode}") + f"）：{command}\n{r.tail(8)}")
            else:
                notes.append("数据模型：核对命令通过")
    p2, n2 = _kind_conformance(change, skip)
    problems += p2
    notes += n2
    notes += [f"已在配置中放弃核对：{s}" for s in sorted(skip)]
    return problems, notes


def _kind_conformance(change: Change, skip: set) -> tuple[list[str], list[str]]:
    """配置的契约种类：有文件就运行它的 conform 命令（{files} 是这种契约现在的文件），退出码 0 即一致。
    没有配置 conform、核对超时或失败、契约文件不属于任何种类、种类的配置写错了，都算不一致，除非在 conformance.skip 里放弃。"""
    project = change.project
    known, config_problems = kinds(project)
    problems = [f"契约的配置写错了，核对不了实现：{p}" for p in config_problems] if "config" not in skip else []
    notes: list[str] = []
    all_globs = permissions.named(project.config, "contracts")
    present = files_now(change, all_globs)
    claimed: set[str] = set(BUILTIN_CONTRACT_FILES)
    for k in (k for k in known if not k.builtin):
        mine = [f for f in present if permissions.matches(f, k.files)]
        claimed.update(mine)
        if not mine or k.name in skip:
            continue
        if not k.conform:
            problems.append(f"有 {k.name} 契约（{'、'.join(mine[:3])}），但没有配置它的一致性核对（contracts.kinds 里的 conform），无法核对实现。"
                            f"配置它，或在 aipm.yaml 的 conformance.skip 里写明放弃 {k.name} 的核对")
            continue
        r = _run(change, k.conform, "contract_conform", timeout=k.timeout, subs={"files": " ".join(shlex.quote(f) for f in mine)})
        if r.timed_out:
            problems.append(f"{k.name} 契约的一致性核对超过 {k.timeout:g} 秒没有结束：{k.conform}")
        elif r.returncode != 0:
            problems.append(f"{k.name} 契约的一致性核对失败（退出码 {r.returncode}）：{k.conform}\n{r.tail(8)}")
        else:
            notes.append(f"{k.name}：一致性核对通过")
    loose = [f for f in present if f not in claimed]
    if loose and UNCLASSIFIED not in skip:
        problems.append(f"这些契约文件不属于任何契约种类，无法核对实现：{'、'.join(loose[:5])}。在 aipm.yaml 的 contracts.kinds 里给它们配一个种类，"
                        f"或在 conformance.skip 里写明放弃（{UNCLASSIFIED}）")
    return problems, notes
