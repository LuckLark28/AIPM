"""项目定位、配置加载、status.yaml 读写，以及状态文件的原子写入。"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

STAGES = ["plan", "design", "architect", "develop", "deploy", "maintain"]
CHANGE_ID = re.compile(r"^CHG-(\d{4,})$")
STATE_DIR = ".aipm/state"  # 状态分支的工作区，相对主检出


class AipmError(Exception):
    """面向用户的错误：打印信息并以退出码 2 结束。"""


def resource_root() -> Path:
    """模板和 schema 所在目录。M1 从引擎源码仓库读取，可用 AIPM_HOME 覆盖。"""
    env = os.environ.get("AIPM_HOME")
    return Path(env) if env else Path(__file__).resolve().parents[2]


def find_work_root(start: Path | None = None) -> Path:
    """当前工作区的根目录：从当前目录向上找 aipm.yaml。在 worktree 里就是 worktree 的根。"""
    cur = (start or Path.cwd()).resolve()
    for p in [cur, *cur.parents]:
        if (p / "aipm.yaml").is_file():
            return p
    raise AipmError("找不到 aipm.yaml。请在项目目录内运行，或先执行 aipm init。")


def find_project_root(start: Path | None = None) -> Path:
    """状态和配置所在的根目录（主检出）。

    develop 阶段的 agent 在 worktree 里工作，那里没有引擎状态，权限配置也可能被它自己改过，
    所以引擎启动 agent 时用 AIPM_STATE_ROOT 指向主检出，状态（主检出的 .aipm/state/）和权限配置都从那里读。
    """
    env = os.environ.get("AIPM_STATE_ROOT")
    if env:
        root = Path(env).resolve()
        if not (root / "aipm.yaml").is_file():
            raise AipmError(f"AIPM_STATE_ROOT 指向的目录里没有 aipm.yaml：{root}")
        return root
    return find_work_root(start)


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# 有 libyaml 时用 C 实现的解析器，比纯 Python 的快一个数量级
_Loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_Dumper = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
# 一条命令里同一个文件会被读很多次（配置、状态、追溯链）。按文件内容缓存解析结果：
# 内容没变就不重新解析，内容变了一定重新解析，不依赖修改时间。
_parsed: dict[str, tuple[bytes, object]] = {}


def parse_yaml(text: str | bytes):
    return yaml.load(text, Loader=_Loader)


def load_yaml(path: Path):
    raw = path.read_bytes()
    hit = _parsed.get(str(path))
    if hit is None or hit[0] != raw:
        hit = (raw, parse_yaml(raw))
        _parsed[str(path)] = hit
    return copy.deepcopy(hit[1])  # 调用方会修改返回值，不能共用同一个对象


_writes = 0  # 这个进程写过几次文件。没写过的命令不用去提交，也就不用调用 git


def writes() -> int:
    return _writes


def write_text(path: Path, text: str) -> None:
    """先写临时文件再改名：并发读取的一方只会看到完整的旧版本或新版本，不会读到写了一半的文件。"""
    global _writes
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    _writes += 1


def remove(path: Path) -> None:
    global _writes
    path.unlink(missing_ok=True)
    _writes += 1


def append_line(path: Path, line: str) -> None:
    """只追加的记录（埋点、探测）：一行一次写入。读的一方跳过末尾没写完的那一行。"""
    global _writes
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")
    _writes += 1


def read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue  # 另一个进程正在追加的那一行
    return rows


def dump_yaml(data, path: Path) -> None:
    write_text(path, yaml.dump(data, Dumper=_Dumper, allow_unicode=True, sort_keys=False, default_flow_style=False))


@lru_cache(maxsize=None)
def _validator(schema_path: str) -> Draft202012Validator:
    return Draft202012Validator(json.loads(Path(schema_path).read_text(encoding="utf-8")))


def schema_errors(data, name: str) -> list[str]:
    validator = _validator(str(resource_root() / "schemas" / f"{name}.schema.json"))
    out = []
    for e in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        where = "/".join(str(p) for p in e.absolute_path) or "(根)"
        out.append(f"{where}: {e.message}")
    return out


def git(root: Path, *args: str) -> str | None:
    """运行 git 命令；不在 git 仓库里或命令失败时返回 None。"""
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


@dataclass
class Project:
    root: Path

    @property
    def config(self) -> dict:
        return load_yaml(self.root / "aipm.yaml") or {}

    @property
    def lanes(self) -> dict:
        path = self.root / "lanes.yaml"
        if not path.is_file():
            raise AipmError("找不到 lanes.yaml。请先执行 aipm init。")
        return (load_yaml(path) or {}).get("lanes", {})

    @property
    def changes_dir(self) -> Path:
        """需求和方案文档，在变更分支上。"""
        return self.root / "changes"

    @property
    def state_root(self) -> Path:
        """引擎状态：状态分支的工作区。和主检出当前在哪个分支无关。"""
        return self.root / STATE_DIR

    def change_ids(self) -> list[str]:
        """有状态的变更。以状态分支为准，不看当前分支上有哪些文档目录。"""
        d = self.state_root / "changes"
        if not d.is_dir():
            return []
        return sorted(p.name for p in d.iterdir() if (p / "status.yaml").is_file() and CHANGE_ID.match(p.name))

    def next_change_id(self) -> str:
        # 当前分支上已有的文档目录也算上，新变更不会和它们撞号
        docs = [p.name for p in self.changes_dir.iterdir()] if self.changes_dir.is_dir() else []
        nums = [int(m.group(1)) for c in [*self.change_ids(), *docs] if (m := CHANGE_ID.match(c))]
        return f"CHG-{(max(nums) + 1 if nums else 1):04d}"

    def change(self, change_id: str) -> "Change":
        if not (self.state_root / "changes" / change_id / "status.yaml").is_file():
            raise AipmError(f"变更 {change_id} 不存在。")
        return Change(self, change_id)

    def resolve_change(self, explicit: str | None) -> "Change":
        """确定当前操作的变更：参数 > 环境变量 > git 分支 > 唯一进行中的变更。"""
        if explicit:
            return self.change(explicit)
        env = os.environ.get("AIPM_CHANGE")
        if env:
            return self.change(env)
        branch = git(self.root, "rev-parse", "--abbrev-ref", "HEAD") or ""
        if branch.startswith("chg/") and CHANGE_ID.match(branch[4:]):
            return self.change(branch[4:])
        active = [c for c in self.change_ids() if self.change(c).status["state"] not in ("done", "cancelled")]
        if len(active) == 1:
            return self.change(active[0])
        if not active:
            raise AipmError("没有进行中的变更。用 aipm new 创建一个。")
        raise AipmError(f"有多个进行中的变更（{', '.join(active)}），请用 --change 指定。")


@dataclass
class Change:
    project: Project
    id: str

    @property
    def dir(self) -> Path:
        """文档目录（intent.md、spec.md 等），在变更分支上。"""
        return self.project.changes_dir / self.id

    @property
    def state_dir(self) -> Path:
        """状态目录（status.yaml、change-requests/），在状态分支上。"""
        return self.project.state_root / "changes" / self.id

    def path(self, name: str) -> Path:
        return self.dir / name

    def read(self, name: str) -> str | None:
        p = self.path(name)
        return p.read_text(encoding="utf-8") if p.is_file() else None

    @property
    def status(self) -> dict:
        return load_yaml(self.state_dir / "status.yaml")

    def save_status(self, status: dict) -> None:
        status["updated_at"] = now()
        errs = schema_errors(status, "status")
        if errs:
            raise AipmError("引擎内部错误：将要写入的 status.yaml 不合法：\n  " + "\n  ".join(errs))
        dump_yaml(status, self.state_dir / "status.yaml")

    @contextmanager
    def locked_status(self):
        """读-改-写 status.yaml 的互斥区。多个 agent 会并发更新任务状态。"""
        lock_dir = self.project.root / ".aipm" / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        with (lock_dir / f"{self.id}.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            status = self.status
            yield status
            self.save_status(status)

    @property
    def trace(self) -> dict | None:
        p = self.path("trace.yaml")
        if not p.is_file():
            return None
        data = load_yaml(p)
        return data if isinstance(data, dict) else None

    @property
    def lane(self) -> dict:
        name = self.status["lane"]
        lanes = self.project.lanes
        if name not in lanes:
            raise AipmError(f"lanes.yaml 里没有通道 {name}。")
        return lanes[name]
