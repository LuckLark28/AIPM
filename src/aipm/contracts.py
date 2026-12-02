"""契约检查。

两件事：
1. 兼容性：契约的新版本相对旧版本，有没有不向后兼容的改动。用于变更请求落实、通道升级、条件审批。
2. 一致性：实现是否符合契约。用于 deploy 闸门 R2。

判定全部是确定性的。解析不了的情况按“不兼容”或“不一致”处理。
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

from . import permissions
from .repo import parse_yaml, Change, command_env

API, SCHEMA, UI = "contracts/api.openapi.yaml", "contracts/schema.sql", "contracts/ui-manifest.yaml"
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


# ---------- 对比两个版本 ----------

def _load_yaml_text(text: str | None) -> dict | None:
    if text is None:
        return None
    data = parse_yaml(text)
    return data if isinstance(data, dict) else {}


def _at(root: Path, rev: str, rel: str) -> str | None:
    r = subprocess.run(["git", "-C", str(root), "show", f"{rev}:{rel}"], capture_output=True)
    return r.stdout.decode("utf-8", errors="replace") if r.returncode == 0 else None


def _current(root: Path, rel: str) -> str | None:
    path = root / rel
    return path.read_text(encoding="utf-8") if path.is_file() else None


def breaking_since(change: Change, rev: str) -> dict[str, list[str]]:
    """变更的工作区里的契约相对 rev 的不兼容改动，按文件分组。旧版本不存在的文件不算。"""
    root = change.workspace
    out: dict[str, list[str]] = {}
    for rel, kind in ((API, "api"), (UI, "ui"), (SCHEMA, "schema")):
        old, new = _at(root, rev, rel), _current(root, rel)
        if old is None:
            continue
        if new is None:
            out[rel] = [f"{rel} 被删除"]
            continue
        try:
            if kind == "schema":
                found = sql_breaking(old, new)
            else:
                fn = openapi_breaking if kind == "api" else ui_breaking
                found = fn(_load_yaml_text(old), _load_yaml_text(new))
        except yaml.YAMLError:
            found = [f"{rel} 不是合法的 YAML"]
        if found:
            out[rel] = found
    return out


# ---------- 实现与契约的一致性 ----------

def _run(change: Change, command: str) -> subprocess.CompletedProcess:
    return subprocess.run(command, shell=True, cwd=change.workspace, env=command_env(change.project, change),
                          capture_output=True, text=True, errors="replace", timeout=600)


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
            r = _run(change, command)
            try:
                impl = parse_yaml(r.stdout) if r.returncode == 0 else None
            except yaml.YAMLError:
                impl = None
            if not isinstance(impl, dict):
                problems.append(f"导出实现的接口定义失败：{command}（退出码 {r.returncode}）")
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
            r = _run(change, command)
            if r.returncode != 0:
                tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-8:])
                problems.append(f"数据模型核对失败（退出码 {r.returncode}）：{command}\n{tail}")
            else:
                notes.append("数据模型：核对命令通过")
    notes += [f"已在配置中放弃核对：{s}" for s in sorted(skip)]
    return problems, notes
