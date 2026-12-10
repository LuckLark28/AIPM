"""项目定位、配置加载、status.yaml 读写，以及状态文件的原子写入。"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from datetime import date, datetime, timezone
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

STAGES = ["plan", "design", "architect", "develop", "deploy", "maintain"]
CHANGE_ID = re.compile(r"^CHG-(\d{4,})$")
STATE_DIR = ".aipm/state"  # 状态分支的工作区，相对主检出
WORKTREES_DIR = ".aipm/worktrees"  # 各变更的工作区，相对主检出；aipm.yaml 的 worktrees_dir 可以改


class AipmError(Exception):
    """面向用户的错误：打印信息并以退出码 2 结束。"""


def resource_root() -> Path:
    """模板和 schema 所在目录（下面有 templates/、schemas/）。AIPM_HOME 优先；装好的包里是 aipm/_data/（包数据，
    审查报告 A8）；从源码目录运行（含 pip install -e）时是源码仓库的根目录。"""
    env = os.environ.get("AIPM_HOME")
    if env:
        return Path(env)
    packaged = Path(__file__).resolve().parent / "_data"
    return packaged if (packaged / "schemas").is_dir() else Path(__file__).resolve().parents[2]


def find_work_root(start: Path | None = None) -> Path:
    """当前工作区的根目录：从当前目录向上找 aipm.yaml。在 worktree 里就是 worktree 的根。"""
    cur = (start or Path.cwd()).resolve()
    for p in [cur, *cur.parents]:
        if (p / "aipm.yaml").is_file():
            return p
    raise AipmError("找不到 aipm.yaml。请在项目目录内运行，或先执行 aipm init。")


def find_project_root(start: Path | None = None) -> Path:
    """状态和配置所在的根目录（主检出）。

    角色都在引擎建的工作区里工作，那里没有引擎状态，配置也可能被它自己改过，
    所以引擎启动 agent 时用 AIPM_STATE_ROOT 指向主检出，状态（主检出的 .aipm/state/）和配置都从那里读。
    人在这些工作区里运行命令时，按 git 找回主检出。
    """
    env = os.environ.get("AIPM_STATE_ROOT")
    if env:
        root = Path(env).resolve()
        if not (root / "aipm.yaml").is_file():
            raise AipmError(f"AIPM_STATE_ROOT 指向的目录里没有 aipm.yaml：{root}")
        return root
    work = find_work_root(start)
    return _owning_checkout(work) or work


def _owning_checkout(work: Path) -> Path | None:
    """work 是引擎在 worktrees_dir 下建的工作区时，返回它所属的主检出。

    只认 worktrees_dir 下的：AI 配置回归的临时工作区也是 git worktree，它要用自己那份复制的状态。"""
    if not (work / ".git").is_file():
        return None
    common = git(work, "rev-parse", "--path-format=absolute", "--git-common-dir")
    main = Path(common).parent.resolve() if common else None
    if main is None or main == work or not (main / "aipm.yaml").is_file():
        return None
    base = main / ((load_yaml(main / "aipm.yaml") or {}).get("worktrees_dir") or WORKTREES_DIR)
    try:
        work.relative_to(base.resolve())
    except ValueError:
        return None
    return main


CLAUDE_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"


def command_env(project: "Project", change: "Change | None" = None, **extra: str) -> dict:
    """运行发布类命令（发布、发布后检查、回滚、健康探测、取数、on_incident、on_urgent）时的环境变量：完整的环境
    （发布凭据就在这里），加上找到主检出和变更工作区的几个。检查命令（测试、演练……）不用它，用 checks.env（白名单）。
    Claude 的登录令牌去掉：它是给 AI 会话的（agents.env），工作台的启动脚本会放进调度器的环境，项目的脚本用不着。"""
    env = {**{k: v for k, v in os.environ.items() if k != CLAUDE_TOKEN_ENV}, "AIPM_PROJECT_ROOT": str(project.root), "AIPM_BASE_BRANCH": project.base}
    if change is not None:
        env.update(AIPM_CHANGE=change.id, AIPM_WORKSPACE=str(change.workspace))
    env.update(extra)
    return env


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


def _load_yaml_shared(path: Path):
    """解析结果本身，和别的调用方共用：只能读，不能改。"""
    raw = path.read_bytes()
    hit = _parsed.get(str(path))
    if hit is None or hit[0] != raw:
        hit = (raw, parse_yaml(raw))
        _parsed[str(path)] = hit
    return hit[1]


def load_yaml(path: Path):
    return _copy(_load_yaml_shared(path))  # 调用方会修改返回值，不能共用同一个对象


_IMMUTABLE = (str, int, float, bool, type(None), bytes, date)  # datetime 是 date 的子类


def _copy(value):
    """解析结果的深拷贝。YAML 里出来的几乎只有字典、列表和不可变的值，逐层复制比 copy.deepcopy 快几倍；别的类型交给它。"""
    if isinstance(value, dict):
        return {k: _copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copy(v) for v in value]
    if isinstance(value, _IMMUTABLE):
        return value
    return copy.deepcopy(value)


_writes = 0  # 这个进程写过几次文件。没写过的命令不用去提交，也就不用调用 git


def writes() -> int:
    return _writes


def count_write() -> None:
    global _writes
    _writes += 1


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


def yaml_text(data) -> str:
    return yaml.dump(data, Dumper=_Dumper, allow_unicode=True, sort_keys=False, default_flow_style=False)


def dump_yaml(data, path: Path) -> None:
    write_text(path, yaml_text(data))


_held = threading.local()  # 这个线程持有的变更锁：同一个线程里嵌套的读-改-写不会自己等自己


@contextmanager
def held_lock(path: Path):
    """排他的文件锁，同一个线程里可以重入。"""
    held = _held.__dict__.setdefault("paths", {})
    key = str(path)
    if held.get(key):
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        held[key] = 1
        try:
            yield
        finally:
            held.pop(key, None)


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


# ---------- git（审查报告 G6、H3） ----------
# 引擎自己运行的 git 都经过 _spawn_git。三种结果分开：
#   有答案：成功；或否定的回答（退出码 1：不是祖先、--verify --quiet 找不到、没有共同祖先），或“不存在”（不在仓库里、
#           没有这个引用、提交、路径）。git() 对后两种返回 None，调用方照旧按“没有”处理。
#   判定不了：超时、git 起不来、被信号结束、其余的致命错误（对象库坏了、锁、权限……）。抛 GitFailure，
#           不能被当成“没有”，更不能当成通过或跳过（闸门把它记为失败，见 gates.run）。

GIT_TIMEOUT = 60.0  # 秒。aipm.yaml 的 git.timeout_seconds；Project 建立时按它设置
GIT_RETRIES = 1     # 超时之后再试几次（git.timeout_retries）。只对超时：出错不重试（第 25.7 节）
# 致命错误里表示“不存在”的说法（git 的信息用 LC_ALL=C 取英文的）。不在这里的致命错误一律算判定不了
_ABSENT = re.compile(r"not a git repository|unknown revision|bad revision|not a valid object name|invalid object name|"
                     r"needed a single revision|does not exist in|exists on disk, but not in|no such path|bad object|"
                     r"not a valid commit name|ambiguous argument|cannot change to|no such ref|not a commit|"
                     r"path '.*' does not exist|did not match any file|bad default revision|no merge base", re.I)


# 引擎自己做的提交（合并、同步、状态分支）：引擎的身份，不签名。项目的提交钩子不跑（各处加 --no-verify）
ENGINE_COMMIT = ("-c", "user.name=aipm", "-c", "user.email=aipm@localhost", "-c", "commit.gpgsign=false")


class GitFailure(AipmError):
    """git 查询超时或出错：判定不了。和“不在仓库里”“没有这个引用”不是一回事，不能按“没有”处理。"""

    def __init__(self, args: tuple, kind: str, detail: str = "", timeout: float | None = None):
        self.query, self.kind, self.detail = "git " + " ".join(str(a) for a in args), kind, detail.strip()
        what = f"超过 {timeout:g} 秒没有结束（超时，aipm.yaml 的 git.timeout_seconds）" if kind == "timeout" else f"出错：{self.detail[:300]}"
        super().__init__(f"git 查询判定不了：{self.query[:200]} {what}")


def set_git_timeout(seconds, retries=None) -> None:
    global GIT_TIMEOUT, GIT_RETRIES
    try:
        GIT_TIMEOUT = max(1.0, float(seconds))
    except (TypeError, ValueError):
        pass
    try:
        GIT_RETRIES = max(0, int(1 if retries is None else retries))
    except (TypeError, ValueError):
        pass


@lru_cache(maxsize=8)
def _which(program: str, path: str | None) -> str:
    return shutil.which(program, path=path) or program


def spawn_fast(argv: list[str]) -> tuple[list[str], dict]:
    """引擎频繁运行的短命令（git、ssh-keygen）：程序名换成完整路径，不逐个关闭文件描述符。两样都满足时 macOS 上用 posix_spawn
    启动，不用 fork：fork 要复制整个进程的内存映射，进程越大越慢（调度器、测试进程里一次 git 从十几毫秒变成几十毫秒）。
    不关闭文件描述符不会泄漏：Python 打开的文件描述符默认不可继承（PEP 446），子进程拿不到。按调用时的 PATH 找程序。"""
    return [_which(argv[0], os.environ.get("PATH")), *argv[1:]], {"close_fds": False}


def _spawn_git(argv: list[str], *, input=None, binary: bool = False, timeout: float, env: dict | None = None):
    """引擎运行 git 的唯一一处（测试把它换成超时、出错）。信息取英文，好认出“不存在”；不读标准输入，要凭据时直接失败。"""
    full = {**(env or os.environ), "LC_ALL": "C", "LANGUAGE": "C", "GIT_TERMINAL_PROMPT": "0"}
    kwargs = {} if binary else {"text": True, "errors": "replace"}
    argv, fast = spawn_fast(argv)
    return subprocess.run(argv, input=input, capture_output=True, timeout=timeout, env=full,
                          stdin=None if input is not None else subprocess.DEVNULL, **kwargs, **fast)


def git_run(root: Path, *args: str, input=None, binary: bool = False, timeout: float | None = None,
            env: dict | None = None, retries: int | None = None) -> subprocess.CompletedProcess:
    """运行一条 git 命令，返回 CompletedProcess，退出码由调用方看（合并冲突、撤销不存在的合并这类是正常的结果）。
    超时、git 起不来、被信号结束时抛 GitFailure：那不是任何一种回答。

    超时先重试（git.timeout_retries，默认 1 次）：一次偶然的超时（机器忙、文件系统卡了一下）不该让闸门失败、把变更交给人。
    重试仍超时才按判定不了处理。出错（不是超时）不重试：同一个错误再来一次还是错。远端操作传 retries=0（连不上时不多等一倍）。"""
    argv = ["git", "-C", str(root), *args]
    limit = timeout or GIT_TIMEOUT
    left = GIT_RETRIES if retries is None else max(0, retries)
    while True:
        try:
            r = _spawn_git(argv, input=input, binary=binary, timeout=limit, env=env)
            break
        except subprocess.TimeoutExpired:
            if left <= 0:
                raise GitFailure(args, "timeout", timeout=limit) from None
            left -= 1
        except OSError as e:
            raise GitFailure(args, "error", f"git 起不来：{e}") from None
    if r.returncode < 0:
        raise GitFailure(args, "error", f"被信号 {-r.returncode} 结束")
    return r


def git(root: Path, *args: str, timeout: float | None = None) -> str | None:
    """git 查询。成功返回输出；否定的回答和“不存在”（不在仓库里、没有这个引用或路径）返回 None；
    超时和其余的错误抛 GitFailure（判定不了，调用方不能把它当成“没有”）。"""
    r = git_run(root, *args, timeout=timeout)
    if r.returncode == 0:
        return r.stdout.strip()
    err = (r.stderr or "").strip()
    if r.returncode == 1 and not err.startswith(("fatal:", "error:")):
        return None
    if _ABSENT.search(err) or (r.returncode == 1 and not err):
        return None
    raise GitFailure(args, "error", f"退出码 {r.returncode}：{err or r.stdout.strip()}")


def git_show(root: Path, rev: str, rel: str) -> bytes | None:
    """一个提交里某个文件的内容。没有这个提交或文件返回 None；超时、出错抛 GitFailure。"""
    r = git_run(root, "show", f"{rev}:{rel}", binary=True)
    if r.returncode == 0:
        return r.stdout
    err = r.stderr.decode("utf-8", errors="replace")
    if _ABSENT.search(err):
        return None
    raise GitFailure(("show", f"{rev}:{rel}"), "error", f"退出码 {r.returncode}：{err}")


# 内置的三种契约的文件（contracts.py）。它们和 aipm.yaml 的 contracts.kinds 里每种契约的文件，都算进 paths.contracts
BUILTIN_CONTRACT_FILES = ("contracts/api.openapi.yaml", "contracts/ui-manifest.yaml", "contracts/schema.sql")


def with_contract_files(config: dict) -> dict:
    """契约的三件事都跟着种类走（审查报告 G2）：谁能改契约文件（角色的可写范围、develop 期间不能改、变更请求的级别）、
    通道规则里的 @contracts、审查的指纹，都按 paths.contracts 认。每种契约的文件都并进 paths.contracts，
    一种新契约写在 contracts.kinds 里就自动受这些规则管，不会因为没写进 paths.contracts 而谁都能改、改了也不算契约改动。"""
    if not isinstance(config, dict):
        return config
    kinds = (config.get("contracts") or {}).get("kinds") if isinstance(config.get("contracts"), dict) else None
    extra = [f for k in kinds or [] if isinstance(k, dict) for f in (k.get("files") or []) if isinstance(f, str) and f.strip()] \
        if isinstance(kinds, list) else []
    paths = config.get("paths") if isinstance(config.get("paths"), dict) else {}
    from .permissions import matches  # 避免循环导入

    current = [str(x) for x in (paths.get("contracts") or [])] if isinstance(paths.get("contracts"), list) else []
    merged = list(dict.fromkeys(current + [f for f in [*BUILTIN_CONTRACT_FILES, *extra] if not matches(f, current)]))
    if merged == current:
        return config
    out = dict(config)
    out["paths"] = {**paths, "contracts": merged}
    return out


@dataclass
class Project:
    root: Path

    def __post_init__(self) -> None:
        # git 查询的超时（aipm.yaml 的 git.timeout_seconds）。每条命令开始时建一次 Project，按主检出的配置设置
        try:
            conf = self.setting("git") or {}
            set_git_timeout(conf.get("timeout_seconds") or 60, conf.get("timeout_retries"))
        except (OSError, yaml.YAMLError, AttributeError):
            pass

    @property
    def config(self) -> dict:
        return with_contract_files(load_yaml(self.root / "aipm.yaml") or {})

    def setting(self, key: str, default=None):
        """aipm.yaml 顶层的一项，复制一份返回。只读一项时用它，不用复制整份配置（配置有几十 KB，一条命令要读上千次）。"""
        raw = _load_yaml_shared(self.root / "aipm.yaml") or {}
        if key == "paths":
            raw = with_contract_files(raw)
        return _copy(raw.get(key, default))

    @property
    def lanes(self) -> dict:
        path = self.root / "lanes.yaml"
        if not path.is_file():
            raise AipmError("找不到 lanes.yaml。请先执行 aipm init。")
        return (load_yaml(path) or {}).get("lanes", {})

    @property
    def uses_git(self) -> bool:
        """项目在 git 仓库里（项目根就是仓库根）。不在时没有分支，也就没有各变更单独的工作区。"""
        return (self.root / ".git").exists()

    @property
    def base(self) -> str:
        return self.setting("base_branch", "main")

    @property
    def worktrees_root(self) -> Path:
        return self.root / (self.setting("worktrees_dir") or WORKTREES_DIR)

    @property
    def state_root(self) -> Path:
        """引擎状态：状态分支的工作区。和主检出当前在哪个分支无关。"""
        return self.root / STATE_DIR

    def change_ids(self) -> list[str]:
        """有状态的变更。以状态分支为准。"""
        d = self.state_root / "changes"
        if not d.is_dir():
            return []
        return sorted(p.name for p in d.iterdir() if (p / "status.yaml").is_file() and CHANGE_ID.match(p.name))

    def next_change_id(self) -> str:
        # 已有的变更分支也算上（取消后保留的、别处建了还没同步状态的、远端的），新变更不会和它们撞号。
        # 配置了远端时编号在远端占住之后才用（ids.py，审查报告 A6）
        from . import ids  # 避免循环导入
        return ids.allocate(self, "CHG", self.used_change_ids())

    def used_change_ids(self) -> list[str]:
        listed = git(self.root, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/heads/chg/") if self.uses_git else None
        remote = git(self.root, "for-each-ref", "--format=%(refname:lstrip=4)", "refs/remotes/*/chg/*") if self.uses_git else None
        return [*self.change_ids(), *(listed or "").split(), *(remote or "").split()]

    def change(self, change_id: str) -> "Change":
        if not (self.state_root / "changes" / change_id / "status.yaml").is_file():
            raise AipmError(f"变更 {change_id} 不存在。")
        return Change(self, change_id)

    def resolve_change(self, explicit: str | None) -> "Change":
        """确定当前操作的变更：参数 > 环境变量 > 所在的工作区 > 唯一进行中的变更。主检出在哪个分支不算。"""
        change = self._resolve(explicit)
        if change.live:
            from . import workspace  # 避免循环导入
            workspace.ensure(change)
        return change

    def _resolve(self, explicit: str | None) -> "Change":
        if explicit:
            return self.change(explicit)
        env = os.environ.get("AIPM_CHANGE")
        if env:
            return self.change(env)
        try:
            here = find_work_root()
        except AipmError:
            here = None
        branch = (git(here, "rev-parse", "--abbrev-ref", "HEAD") or "") if here and here != self.root else ""
        m = re.match(r"^(?:chg|wt)/(CHG-\d{4,})(?:/|$)", branch)  # 变更的工作区，或它某个角色的工作区
        if m:
            return self.change(m.group(1))
        active = [c for c in self.change_ids() if self.change(c).live]
        if len(active) == 1:
            return self.change(active[0])
        if not active:
            raise AipmError("没有进行中的变更。用 aipm new 创建一个。")
        raise AipmError(f"有多个进行中的变更（{', '.join(active)}），请用 --change 指定，或在那个变更的工作区里运行。")


def origin_commit(status: dict) -> str | None:
    """“没有这次变更的代码”从哪个提交算（起点，02-engine.md 第 6 节“起点和基准”）：所有“对照改动之前”的判断都用它
    （V7 摆出改动之前的代码、变异检查看这次改过的行、V8、V6、偶发失败分这次改过的文件、代码审查的改动范围）。

    第一次进入 develop 时记下，退回上游、再进入 develop 都不变，只随合进变更分支的主干移动（workspace.follow_trunk）。
    baseline_commit 是这一轮开发的基准（每次进入 develop 重设），给工作区从哪里切出、V4、V5 用。
    没有这个字段的旧状态文件用 baseline_commit，和以前一样。"""
    return status.get("origin_commit") or status.get("baseline_commit")


@dataclass
class Change:
    project: Project
    id: str

    @property
    def workspace(self) -> Path:
        """这个变更的工作区：变更分支的 git worktree。文档、代码、合并、测试都在这里。

        不在 git 仓库里时没有分支，工作区就是项目目录（只用于试用和起草文档，依赖 git 的检查都判定不了）。"""
        if not self.project.uses_git:
            return self.project.root
        return self.project.worktrees_root / self.id / "change"

    @property
    def dir(self) -> Path:
        """文档目录（intent.md、spec.md 等），在变更的工作区里。"""
        return self.workspace / "changes" / self.id

    @property
    def state_dir(self) -> Path:
        """状态目录（status.yaml、change-requests/），在状态分支上。"""
        return self.project.state_root / "changes" / self.id

    @property
    def live(self) -> bool:
        return self.status["state"] not in ("done", "cancelled")

    def path(self, name: str) -> Path:
        return self.dir / name

    def read(self, name: str) -> str | None:
        """读一份文档。进行中的变更读它的工作区；关闭了的读分支上提交过的版本：工作区可能已经清理掉了。"""
        if self.project.uses_git and not self.live:
            return self._committed(name)
        p = self.path(name)
        return p.read_text(encoding="utf-8") if p.is_file() else None

    def _committed(self, name: str) -> str | None:
        """先看变更分支（取消后保留的、完成了还没进主干的），分支删了就看主干：完成的变更随发布进了主干。"""
        rel = f"changes/{self.id}/{name}"
        for ref in (f"refs/heads/{self.status['branch']}", f"refs/heads/{self.project.base}"):
            found = git_show(self.project.root, ref, rel)
            if found is not None:
                return found.decode("utf-8", errors="replace")
        return None

    @property
    def status(self) -> dict:
        return load_yaml(self.state_dir / "status.yaml")

    def save_status(self, status: dict) -> None:
        """保存 status.yaml，这是它唯一的写入途径。流转记录在这里产生（history.status_events）：
        和保存前的内容比较，阶段或状态变了记一条流转，新的审批、其余字段的变化各记一条，和状态在同一把锁里、同一次写入里。"""
        from . import history, rereview  # 避免循环导入

        status["updated_at"] = now()
        if status.get("state") != "blocked":
            status.pop("paused", None)  # 暂停记录只在暂停时有意义（handoff.pause 写下它），解除暂停的各条路径不用各自去掉
        path = self.state_dir / "status.yaml"
        with self._lock():
            before = load_yaml(path) if path.is_file() else None
            # 已签名、等重新审查的批准（03-workbench.md 9.4）：变更离开等审批、离开这个阶段、换了通道，等着的签名就作废。
            # 和 paused 一样在唯一的写入途径里做，暂缓、暂停、退回、取消、改通道的各条路径不用各自记得
            rereview.normalize(before if isinstance(before, dict) else None, status)
            errs = schema_errors(status, "status")
            if errs:
                raise AipmError("引擎内部错误：将要写入的 status.yaml 不合法：\n  " + "\n  ".join(errs))
            history.save(self.project, path, yaml_text(status), history.status_events(self.id, before, status))
        if isinstance(before, dict) and before.get("state") == "blocked" and status.get("state") != "blocked":
            from . import handoff  # 避免循环导入
            handoff.close_reminders(self.project, self.id, status["state"])

    def _lock(self):
        return held_lock(self.project.root / ".aipm" / "locks" / f"{self.id}.lock")

    @contextmanager
    def locked_status(self):
        """读-改-写 status.yaml 的互斥区。多个 agent 会并发更新任务状态。"""
        with self._lock():
            status = self.status
            yield status
            self.save_status(status)

    @property
    def trace(self) -> dict | None:
        if self.project.uses_git and not self.live:
            text = self._committed("trace.yaml")
            data = parse_yaml(text) if text is not None else None
        else:
            p = self.path("trace.yaml")
            data = load_yaml(p) if p.is_file() else None
        return data if isinstance(data, dict) else None

    @property
    def lane(self) -> dict:
        name = self.status["lane"]
        lanes = self.project.lanes
        if name not in lanes:
            raise AipmError(f"lanes.yaml 里没有通道 {name}。")
        return lanes[name]
