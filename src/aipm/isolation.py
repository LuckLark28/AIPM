"""操作系统级的隔离：检查命令和 agent 会话执行的是 agent 写的代码（规则见 docs/design/02-engine.md 第 26 节，
给人看的说明见 docs/design/isolation.md）。

守卫（hook）、环境变量白名单、签名挡的是 agent 通过工具做的事。agent 写的代码一旦被执行，就以同一个系统用户的身份运行：
读得到私钥、状态分支的检出、别的工作区，写得到主检出的 aipm.yaml。这里给检查命令（checks.run）和会话（agents.launch、
AI 配置回归的会话）套一层操作系统的隔离：

- 规则由引擎生成（rules_for）：读是“默认能读，列出的读不到”，写是“默认写不了，列出的能写”，按路径最长的那一条为准。
  检查命令默认没有网络（isolation.network 按种类放开），会话要连模型的接口，网络放开。
- 机制可换（RUNNERS）：macOS 的 sandbox-exec、Linux 的 bwrap，容器或别的办法经 checks.wrapper / isolation.session.wrapper 接入。
  引擎只生成规则、调用、看自检的结果。
- 隔离能被验证（selftest）：在当前配置的隔离里真的去读私钥、读写状态、写 aipm.yaml、读写别的工作区、连网络，逐项报告。
  结果缓存在 .aipm/isolation/（隔离里的代码写不到），配置、平台、引擎版本变了重测。
- 关着门失败（plan）：mode: required 时隔离用不上、自检不过就不运行（检查命令抛 NotIsolated，闸门失败、归人；会话不启动）；
  mode: warn 时照常运行，给人看的地方写明“没有隔离”。没有 isolation 这一节的旧项目行为不变（legacy），提示一次。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import proc
from .repo import AipmError, Project, git, now

MODES = ("required", "warn")
MECHANISMS = ("auto", "sandbox-exec", "bwrap", "wrapper")
KEYS = ("mode", "mechanism", "secrets", "deny_read", "write", "network", "session")
SESSION_KEYS = ("write", "wrapper", "replace_claude_sandbox")
LOCAL = ".aipm/isolation"
CACHE = f"{LOCAL}/selftest.json"
NOTICE = f"{LOCAL}/legacy-notice"
PURPOSES = ("check", "session")
# 没配置 isolation.secrets 时也读不到的：常见的密钥和凭据的位置。审批、桥接、发布签名用的私钥文件从环境变量里认出来
DEFAULT_SECRETS = ("~/.ssh", "~/.gnupg", "~/.aws", "~/.azure", "~/.config/gcloud", "~/.config/gh", "~/.kube",
                   "~/.docker/config.json", "~/.netrc", "~/.git-credentials", "~/.config/git/credentials")
KEY_ENV = ("AIPM_SIGNING_KEY", "AIPM_BRIDGE_KEY")
# Claude Code 的配置目录：里面有模型接口的凭据。检查命令读不到；会话要读写它（CLAUDE_CONFIG_DIR 优先）
CLAUDE_DIRS = ("~/.claude", "~/.claude.json", "~/Library/Caches/claude-cli-nodejs")
TEMP_ROOTS = ("/tmp", "/var/tmp")
# macOS：用订阅账号登录的 Claude Code 把模型的登录凭据放在系统的钥匙串里，不在配置目录里。钥匙串的文件检查命令读不到
# （和配置目录一样）；会话要用它登录，读得到。条目的名字是 Claude Code 起的
KEYCHAIN_DIRS = ("~/Library/Keychains",) if sys.platform == "darwin" else ()
CLAUDE_KEYCHAIN = "Claude Code-credentials"
# Claude Code 配置目录的顶层条目里，会被以后的会话加载、执行或当作指令的：引擎隔离的会话写不了（读不受影响）。
# 否则隔离里的代码能给人平时用的会话加钩子、改设置、放技能和指令
CLAUDE_PROTECTED = ("settings.json", "settings.local.json", "CLAUDE.md", "rules", "hooks", "skills", "commands", "agents", "plugins",
                    "output-styles", "workflows", "routines", "scheduled_tasks.json", "launch.json", "keybindings.json", "loop.md",
                    "cowork_plugins", "dev-mods", "local")
# 已知只是数据的：对话记录、会话状态、缓存、日志。两张单子上都没有的，aipm doctor isolation 列出来请人看一下
CLAUDE_DATA = ("projects", "todos", "shell-snapshots", "session-env", "sessions", "file-history", "history.jsonl", "backups", "cache",
               "statsig", "telemetry", "debug", "logs", "plans", "tasks", "ide", "paste-cache", "image-cache", "downloads", "child-logs",
               "usage-data", "stats-cache.json", ".claude.json", ".credentials.json", ".last-cleanup")
# 管理员下发的 Claude Code 设置：压过用户自己的和引擎用 --settings 给的
MANAGED_SETTINGS = {"darwin": "/Library/Application Support/ClaudeCode/managed-settings.json",
                    "linux": "/etc/claude-code/managed-settings.json"}


class NotIsolated(AipmError):
    """isolation.mode: required，而隔离用不上或自检不过：检查命令不运行（闸门失败、归人），会话不启动。"""


# ---------- 配置 ----------

def _expand(project: Project, value) -> Path:
    p = Path(os.path.expanduser(str(value)))
    return p if p.is_absolute() else project.root / p


def settings(project: Project) -> dict:
    """isolation 这一节。configured 为假：旧项目（没有这一节），行为不变。errors：配置写错了（判定不了，按用不上处理）。"""
    raw = project.config.get("isolation")
    if raw is None:
        return {"configured": False, "mode": None, "errors": [], "raw": None}
    errors = []
    if not isinstance(raw, dict):
        errors.append("isolation 要写成一节（mode、mechanism、secrets……）")
        raw = {}
    unknown = sorted(set(raw) - set(KEYS))
    if unknown:  # 写错的键名不能悄悄变成“没有这条规则”
        errors.append(f"isolation 里有不认识的配置项：{'、'.join(unknown)}（认识的是 {'、'.join(KEYS)}）")
    mode = raw.get("mode", "required")  # 写了这一节却没写 mode：按 required
    if mode not in MODES:
        errors.append(f"isolation.mode 只能是 {' 或 '.join(MODES)}，现在是 {mode!r}")
    mechanism = raw.get("mechanism", "auto")
    if mechanism not in MECHANISMS:
        errors.append(f"isolation.mechanism 只能是 {'、'.join(MECHANISMS)}，现在是 {mechanism!r}")

    def paths(key: str, value) -> list[Path]:
        if value is None:
            return []
        if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
            errors.append(f"{key} 要写成路径的列表")
            return []
        return [_expand(project, x) for x in value]

    from . import checks  # 避免循环导入
    network = raw.get("network") or []
    if not isinstance(network, list) or not all(x in checks.KINDS for x in network):
        errors.append(f"isolation.network 是放开网络的检查命令的种类，只能是 {'、'.join(checks.KINDS)} 里的")
        network = []
    session = raw.get("session") or {}
    if not isinstance(session, dict):
        errors.append("isolation.session 要写成一节（write、wrapper）")
        session = {}
    extra = sorted(set(session) - set(SESSION_KEYS))
    if extra:
        errors.append(f"isolation.session 里有不认识的配置项：{'、'.join(extra)}")
    wrapper = session.get("wrapper") or ""
    if not isinstance(wrapper, str):
        errors.append("isolation.session.wrapper 是一条命令模板（字符串）")
        wrapper = ""
    replace = session.get("replace_claude_sandbox", False)
    if not isinstance(replace, bool):
        errors.append("isolation.session.replace_claude_sandbox 只能是 true 或 false")
        replace = False
    return {"configured": True, "mode": mode if mode in MODES else "required", "mechanism": mechanism, "errors": errors,
            "secrets": paths("isolation.secrets", raw.get("secrets")), "deny_read": paths("isolation.deny_read", raw.get("deny_read")),
            "write": paths("isolation.write", raw.get("write")),
            "network": [str(x) for x in network], "session_write": paths("isolation.session.write", session.get("write")),
            "session_wrapper": wrapper.strip(), "session_replace_sandbox": replace, "raw": raw}


_extra_secrets: list[Path] = []  # 这个进程里人用 --key 给的私钥文件（aipm approve 要重跑闸门）


def add_secret(path: str | Path) -> None:
    """这个进程里还要挡住的私钥文件（signing 在人用 --key 签名时登记）。"""
    p = Path(os.path.expanduser(str(path)))
    if p not in _extra_secrets:
        _extra_secrets.append(p)


def claude_config_dir() -> Path:
    """Claude Code 的配置目录：CLAUDE_CONFIG_DIR，没设时 ~/.claude。"""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def claude_protected() -> list[str]:
    """配置目录里会话写不了的路径。目录本身解开符号链接；每个条目按名字挡一条，它是符号链接时再挡它指向的地方
    （只挡指向的地方的话，会话能把链接本身换掉）。"""
    home = real(claude_config_dir())
    out: list[str] = []
    for name in CLAUDE_PROTECTED:
        for q in (os.path.join(home, name), real(os.path.join(home, name))):
            if q not in out:
                out.append(q)
    return out


def claude_config_unknown() -> list[str]:
    """配置目录顶层里两张单子（CLAUDE_PROTECTED、CLAUDE_DATA）上都没有的条目。Claude Code 升级后多了会被加载的东西时，
    不至于悄悄漏掉：会话能写它们，要人看一下是不是该挡。"""
    try:
        names = sorted(os.listdir(claude_config_dir()))
    except OSError:
        return []
    return [n for n in names if n not in CLAUDE_PROTECTED and n not in CLAUDE_DATA and not n.startswith(".aipm-isolation-probe-")]


def claude_config_note() -> str:
    """给 aipm doctor isolation 看的提示。只是提示，不影响通过与否。"""
    unknown = claude_config_unknown()
    if not unknown:
        return ""
    return (f"提示：Claude Code 的配置目录（{_home(claude_config_dir())}）顶层有 {len(unknown)} 个引擎不认识的条目，引擎隔离的会话能写它们：{'、'.join(unknown)}。\n"
            "  请看一下里面有没有会被以后的会话加载、执行或当作指令的东西；有的话报告问题（要加进引擎挡住的清单）。这条提示不影响上面的结论")


def claude_paths() -> list[Path]:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return [Path(configured)] if configured else [Path(os.path.expanduser(p)) for p in CLAUDE_DIRS]


def keychain_tool() -> str | None:
    """系统自带的钥匙串命令（macOS 的 security）。AIPM_KEYCHAIN_TOOL 给测试用：换成假的，不碰这台机器真的钥匙串。"""
    tool = os.environ.get("AIPM_KEYCHAIN_TOOL") or ("/usr/bin/security" if sys.platform == "darwin" else "")
    return tool if tool and os.access(tool, os.X_OK) else None


def keychain_items() -> list[str]:
    """这台机器的钥匙串里有的、模型的登录凭据的条目（服务名）。只问有没有：不取内容，不会弹出确认。没有钥匙串命令就没有。"""
    tool = keychain_tool()
    if not tool:
        return []
    names = [CLAUDE_KEYCHAIN]
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    if configured:  # 换了配置目录时条目的名字带一段后缀。这个写法没有对着 Claude Code 核对过：猜错了只是找不到、这一项不试
        names.append(f"{CLAUDE_KEYCHAIN}-{hashlib.sha256(configured.encode()).hexdigest()[:8]}")
    found = []
    for name in names:
        try:
            r = subprocess.run([tool, "find-generic-password", "-s", name], capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            found.append(name)
    return found


def secret_paths(project: Project, conf: dict | None = None) -> list[Path]:
    """读不到的私钥和凭据：默认的位置、审批和桥接签名的私钥文件（环境变量里的路径；私钥同目录的整个目录也挡住）、
    这个进程里 --key 给的、配置里列出的 isolation.secrets。"""
    conf = conf or settings(project)
    out = [Path(os.path.expanduser(p)) for p in DEFAULT_SECRETS]
    for name in KEY_ENV:
        value = os.environ.get(name)
        if value and "\n" not in value and not value.lstrip().startswith("-----"):
            out.append(Path(os.path.expanduser(value)))
    out += _extra_secrets + list(conf.get("secrets") or [])
    seen, unique = set(), []
    for p in out:
        if str(p) not in seen:
            seen.add(str(p))
            unique.append(p)
    return unique


# ---------- Claude Code 自己的命令沙箱 ----------

def _sandbox_path(raw) -> str | None:
    """Claude Code 的 sandbox.filesystem 里的一条路径 → 绝对路径。带通配符的、相对的不认（None）：引擎的规则只按路径前缀判定。"""
    if not isinstance(raw, str) or not raw.strip() or any(c in raw for c in "*?["):
        return None
    raw = raw.strip()
    if raw.startswith("//"):
        raw = raw[1:]
    if raw == "~" or raw.startswith("~/"):
        raw = os.path.expanduser(raw)
    return raw if os.path.isabs(raw) else None


def claude_sandbox(project: Project) -> dict:
    """Claude Code 自己的命令沙箱（它的设置里的 sandbox）在引擎启动的会话里开没开、是哪份设置说了算，以及它列出的读不到、写不了的路径。

    会话加载的设置：用户自己的（配置目录里的 settings.json；启动命令用 --setting-sources user）、引擎用 --settings 给的那份
    （里面有 aipm.yaml 的 agents.claude_settings）、管理员下发的（压过前两者）。读不出来的文件当作没有写。"""
    from . import agents  # 避免循环导入

    def load(path) -> dict:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    user = Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")) / "settings.json"
    managed = MANAGED_SETTINGS.get("darwin" if sys.platform == "darwin" else "linux", "")
    extra = agents.settings(project).get("claude_settings")
    layers = [(_home(user), load(user), False), ("aipm.yaml 的 agents.claude_settings", extra if isinstance(extra, dict) else {}, False),
              (managed, load(managed) if managed else {}, True)]
    out = {"on": False, "source": "", "locked": False, "deny_read": [], "deny_write": [], "skipped": []}
    for name, data, is_managed in layers:
        box = data.get("sandbox")
        if not isinstance(box, dict):
            continue
        if isinstance(box.get("enabled"), bool):
            out.update(on=box["enabled"], source=name, locked=is_managed and box["enabled"])
        files = box.get("filesystem") if isinstance(box.get("filesystem"), dict) else {}
        for field_name, dest in (("denyRead", "deny_read"), ("denyWrite", "deny_write")):
            listed = files.get(field_name)
            for raw in listed if isinstance(listed, list) else []:
                path = _sandbox_path(raw)
                target = out[dest] if path else out["skipped"]
                if (path or str(raw)) not in target:
                    target.append(path or str(raw))
    return out


def session_conflict(project: Project, conf: dict | None = None, runner: "Runner | None" = None) -> str:
    """会话放进引擎的隔离，会不会和 Claude Code 自己的命令沙箱撞上。空：不会。

    macOS 上沙箱里不能再套一层沙箱（sandbox_apply: Operation not permitted）：Claude Code 给每条 Bash 命令套自己的沙箱，
    整个会话已经在引擎的隔离里时，每条命令都起不来（会话能读写文件，但检查、提交、送审一样都做不了）。
    引擎不替人关掉人自己开的保护：只有 isolation.session.replace_claude_sandbox: true 时才在引擎隔离的会话里关掉它。"""
    conf = conf or settings(project)
    if runner is None:
        runner, _ = resolve(project, "session", conf)
    if runner is None or not runner.no_nesting:
        return ""
    inner = claude_sandbox(project)
    if not inner["on"]:
        return ""
    what = (f"Claude Code 自己的命令沙箱开着（{inner['source']} 的 sandbox.enabled），这个平台上沙箱里不能再套一层沙箱，"
            "会话放进引擎的隔离后每条 Bash 命令都起不来")
    if inner["locked"]:
        return what + "。这份设置是管理员下发的，引擎替换不了：请管理员调整，或者会话不进引擎的隔离（isolation.mode: warn）"
    if conf.get("session_replace_sandbox"):
        return ""
    return what + ("。两个办法：在 aipm.yaml 写 isolation.session.replace_claude_sandbox: true（只在引擎隔离的会话里关掉它，"
                   "由引擎的隔离代替，它列出的 denyRead、denyWrite 并进引擎的规则，见 docs/design/isolation.md）；或者自己在那份设置里关掉它")


def claude_sandbox_note(project: Project, conf: dict | None = None) -> tuple[bool, str]:
    """给 aipm doctor isolation 看的一句话：（过不过，说明）。没有可说的时说明是空的。"""
    conf = conf or settings(project)
    clash = session_conflict(project, conf)
    if clash:
        return False, f"会话：和 Claude Code 自己的命令沙箱冲突 ✗\n  {clash}"
    inner = claude_sandbox(project)
    if inner["on"] and conf.get("session_replace_sandbox"):
        carried = len(inner["deny_read"]) + len(inner["deny_write"])
        note = (f"会话：Claude Code 自己的命令沙箱（{inner['source']}）在引擎隔离的会话里由引擎关掉、由引擎的隔离代替"
                f"（isolation.session.replace_claude_sandbox）。它列出的 denyRead、denyWrite 共 {carried} 条已并进引擎的规则")
        if inner["skipped"]:
            note += f"；带通配符或相对路径的 {len(inner['skipped'])} 条并不进来：{'、'.join(inner['skipped'][:5])}"
        return True, note + "。它对网络的限制不再对会话里的 Bash 命令生效（会话里能运行哪些命令仍由引擎的 Bash 守卫判定）"
    return True, ""


# ---------- 规则 ----------

def real(path: Path | str) -> str:
    """解开符号链接之后的绝对路径（沙箱按真实路径判定；macOS 的 /tmp 是 /private/tmp）。不存在的部分原样接上。"""
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))


@dataclass
class Rule:
    op: str        # read | write
    path: str      # 真实路径
    allow: bool
    literal: bool = False  # 只这一个文件（不含它下面的东西）
    why: str = ""


@dataclass
class Rules:
    """一次运行的规则。读默认能读，写默认写不了；同一种操作按最长的那条路径为准（更具体的在后面，沙箱里后写的为准）。"""
    purpose: str
    workdir: str
    scratch: str
    network: bool
    rules: list[Rule] = field(default_factory=list)
    env: dict = field(default_factory=dict)  # 隔离里要设的环境变量（TMPDIR、会话的 git 对象目录）
    # 能写的“以这个路径开头的文件”：工具改写自己的配置文件时先写旁边的临时文件、锁文件再改名
    # （~/.claude.json.tmp.<进程号>、~/.claude.json.lock），只放开那一个文件的话存不了。只有 sandbox-exec 表达得了（正则）
    write_prefixes: list[str] = field(default_factory=list)
    # 会话能建、能删的那把共享的锁（主仓库的 packed-refs.lock）。会话结束后引擎看它有没有被留下（clear_stale_lock）
    shared_lock: str = ""

    def add(self, op: str, path, allow: bool, why: str = "", literal: bool = False, resolve: bool = True) -> None:
        p = real(path) if resolve else str(path)  # resolve=False：路径已经处理好（要挡的是符号链接本身，不是它指向的地方）
        self.rules = [r for r in self.rules if not (r.op == op and r.path == p and r.literal == literal)]
        self.rules.append(Rule(op, p, allow, literal, why))

    def ordered(self) -> list[Rule]:
        """按路径的深度排好：浅的在前、深的在后；同一条路径整个目录的在前、只这一个文件的在后。"""
        return sorted(self.rules, key=lambda r: (r.path.rstrip("/").count("/") if r.path != "/" else 0, r.literal, r.op))

    def stat_paths(self) -> list[str]:
        """放开了读的路径的各级上级目录里，本身读不到的那些：只放开“看它在不在、是什么”（元数据），不放开里面的内容。
        工具在读一个文件、进入一个目录之前常常逐级检查路径（解开符号链接、realpath）；上级目录连看都看不了的话，
        放开的文件照样用不了（Claude Code 读设置文件时报“path could not be vetted”，会话起不来）。"""
        out: list[str] = []
        for r in self.ordered():
            if r.op != "read" or not r.allow:
                continue
            parent = os.path.dirname(r.path.rstrip("/"))
            while parent and parent != "/":
                if not self.decide("read", parent) and parent not in out:
                    out.append(parent)
                parent = os.path.dirname(parent)
        return sorted(out, key=lambda x: (x.count("/"), x))

    def decide(self, op: str, path) -> bool:
        """op（read/write）对 path 允许不允许。和渲染出来的沙箱规则同一个语义：测试用它逐条核对。"""
        p = real(path)
        best, depth = (op == "read"), -1
        for r in self.rules:
            if r.op != op:
                continue
            if r.literal:
                hit = p == r.path
            else:
                hit = p == r.path or p.startswith(r.path.rstrip("/") + "/") or r.path == "/"
            d = (r.path.rstrip("/").count("/") if r.path != "/" else 0) * 2 + (1 if r.literal else 0)
            if hit and d >= depth:
                best, depth = r.allow, d
        if op == "write" and any(p.startswith(x) for x in self.write_prefixes):
            return True  # 渲染时写在最后
        return best

    def to_json(self) -> dict:
        return {"purpose": self.purpose, "workdir": self.workdir, "scratch": self.scratch, "network": self.network,
                "env": self.env, "rules": [r.__dict__ for r in self.ordered()], "write_prefixes": list(self.write_prefixes),
                "shared_lock": self.shared_lock}


def _git_dirs(workdir: Path, project: Project) -> tuple[str | None, str | None, str | None]:
    """workdir 是引擎建的 git worktree 时：（主仓库的 .git、这个 worktree 的管理目录、检出的分支引用）。
    管理目录按主仓库里各管理目录的 gitdir 文件认（引擎建的，隔离里的代码写不到），不按 workdir 里会话够得着的 .git 文件。"""
    common = real(project.root / ".git")
    if not os.path.isdir(common):
        return None, None, None
    target = real(workdir / ".git")
    admin = None
    base = Path(common) / "worktrees"
    if base.is_dir():
        for d in base.iterdir():
            try:
                if real((d / "gitdir").read_text(encoding="utf-8").strip()) == target:
                    admin = real(d)
                    break
            except OSError:
                continue
    if admin is None:
        return common, None, None
    try:
        head = (Path(admin) / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        head = ""
    ref = head[len("ref: refs/heads/"):].strip() if head.startswith("ref: refs/heads/") else None
    return common, admin, ref


def engine_files(project: Project, purpose: str) -> list[Path]:
    """引擎自己在隔离里要读得到、运行得了的东西：Python、引擎的代码，会话还有 hook 里运行的那个 aipm。
    它们平时就读得到；放在读不到的地方时（启动脚本和虚拟环境建在系统的临时目录里）不单独放开的话，会话里每一次
    工具调用都会因为守卫起不来被拒绝。"""
    out = [Path(sys.executable), Path(sys.prefix), Path(__file__).resolve().parent]
    if purpose == "session":
        from . import agents  # 避免循环导入
        try:
            first = shlex.split(agents.guard_command(project))[0]
        except (ValueError, IndexError):
            first = ""
        if os.path.isabs(first):
            out.append(Path(first))
    return out


def rules_for(project: Project, purpose: str, workdir: Path, scratch: Path, *, change=None, kind: str = "",
              readable: list | None = None, extra_write: list | None = None, protect_outbox: bool = True,
              conf: dict | None = None) -> Rules:
    """一次运行（检查命令或会话）的规则。

    读不到：私钥和凭据（secret_paths）、主检出的 .aipm（状态分支的检出、会话日志和提示词、仲裁材料、本机记录）、各工作区、
    系统的临时目录（别的运行留下的东西）、配置里的 isolation.deny_read；检查命令还读不到 Claude Code 的配置目录和
    系统的钥匙串（模型凭据）。
    重新放开：主检出（配置、源码、.git，git 要用）、自己的工作目录、这次运行的临时目录、检查命令的变更工作区（AIPM_WORKSPACE）、
    命令参数里引擎给的文件（readable）。
    能写：自己的工作目录（工作目录就是主检出时不行）、这次运行的临时目录、/dev；会话另外能写自己的 git 管理目录、自己分支的引用、
    Claude Code 的配置目录和 isolation.session.write。工作目录里的 .git 文件、.aipm（待办箱）、管理目录里指向别处的文件不能写。"""
    conf = conf or settings(project)
    workdir, scratch = Path(workdir), Path(scratch)
    if purpose == "check":
        network = kind in (conf.get("network") or [])
    else:
        network = True
    r = Rules(purpose, real(workdir), real(scratch), network)
    # 读
    for root in TEMP_ROOTS + (tempfile.gettempdir(),):
        r.add("read", root, False, "系统的临时目录：别的运行留下的东西")
    for p in secret_paths(project, conf):
        r.add("read", p, False, "私钥和凭据")
    if purpose == "check":
        for p in claude_paths():
            r.add("read", p, False, "Claude Code 的配置（模型接口的凭据）")
        for p in KEYCHAIN_DIRS:
            r.add("read", os.path.expanduser(p), False, "系统的钥匙串（模型的登录凭据可能在里面）")
    r.add("read", project.root, True, "主检出：配置、源码、.git（git 要用）")
    r.add("read", project.root / ".aipm", False, "引擎的本机目录：状态分支的检出、会话日志和提示词、仲裁材料、本机记录")
    r.add("read", project.state_root, False, "状态分支的检出")
    r.add("read", project.worktrees_root, False, "各变更、各工作单元的工作区")
    for p in conf.get("deny_read") or []:
        r.add("read", p, False, "isolation.deny_read")
    # 引擎的隔离代替 Claude Code 自己的命令沙箱时，人在那里列出的读不到、写不了的路径接着挡（对整个会话，不只是 Bash 命令）
    inner = claude_sandbox(project) if purpose == "session" and conf.get("session_replace_sandbox") else None
    for p in (inner or {}).get("deny_read") or []:
        r.add("read", p, False, "Claude Code 的命令沙箱里列的 denyRead")
    if change is not None and purpose == "check":
        r.add("read", change.workspace, True, "变更的工作区（AIPM_WORKSPACE）")
    r.add("read", workdir, True, "自己的工作目录")
    r.add("read", scratch, True, "这次运行的临时目录")
    # 引擎给的文件：参数里的路径（例如 {tests}）可能出自 agent 写的追溯链，落在私钥或状态里的一律不放开
    closed = [real(x) for x in secret_paths(project, conf)] + [real(project.state_root)]
    for p in readable or []:
        if not any(real(p) == c or real(p).startswith(c.rstrip("/") + "/") for c in closed):
            r.add("read", p, True, "引擎给的文件", literal=Path(p).is_file())
    for p in engine_files(project, purpose):
        if not any(real(p) == c or real(p).startswith(c.rstrip("/") + "/") for c in closed):
            r.add("read", p, True, "引擎自己：Python、引擎的代码、hook 里运行的 aipm", literal=Path(real(p)).is_file())
    # 写
    r.add("write", "/", False, "默认写不了")
    r.add("write", "/dev", True, "终端、/dev/null")
    for p in (inner or {}).get("deny_write") or []:
        r.add("write", p, False, "Claude Code 的命令沙箱里列的 denyWrite")
    if real(workdir) != real(project.root):  # 用量的转换在主检出里运行：主检出只读
        r.add("write", workdir, True, "自己的工作目录")
    r.add("write", scratch, True, "这次运行的临时目录")
    r.add("write", workdir / ".git", False, "工作区的 .git：指向哪个仓库由引擎定")
    if protect_outbox:
        r.add("write", workdir / ".aipm", False, "工作区的 .aipm（待办箱）：隔离里的代码不能替别的角色排命令")
    for p in list(extra_write or []) + list(conf.get("write") or []):  # isolation.write：工具的缓存这类，检查命令和会话都能写
        if not any(real(p) == c or real(p).startswith(c.rstrip("/") + "/") for c in closed):
            r.add("write", p, True, "isolation.write")
    if purpose == "session":
        for p in claude_paths() + list(conf.get("session_write") or []):
            r.add("write", p, True, "Claude Code 的配置目录、isolation.session.write")
            r.add("read", p, True, "Claude Code 的配置目录、isolation.session.write")
        for q in claude_protected():  # 更深的路径为准：配置目录能写，这几样写不了
            r.add("write", q, False, "Claude Code 配置目录里会被以后的会话加载的东西（设置、钩子、技能、指令）", resolve=False)
        for p in claude_paths():
            if p.suffix == ".json":  # 配置文件：旁边的临时文件和锁文件也要能写
                r.write_prefixes.append(real(p))
        common, admin, ref = _git_dirs(workdir, project)
        if admin:
            r.add("write", admin, True, "这个工作区的 git 管理目录（索引、HEAD）")
            for name in ("commondir", "gitdir", "config.worktree", "locked"):
                r.add("write", Path(admin) / name, False, "管理目录里指向别处的文件", literal=True)
        if common and ref:
            for p in (f"refs/heads/{ref}", f"refs/heads/{ref}.lock", f"logs/refs/heads/{ref}"):
                r.add("write", Path(common) / p, True, "自己分支的引用", literal=True)
        if common:
            # git 删除引用之前先锁主仓库的 packed-refs，哪怕删的是这个工作区自己的临时引用（REVERT_HEAD、CHERRY_PICK_HEAD、
            # AUTO_MERGE）。锁拿不到时，解决完冲突的 revert、rebase 留下“还在进行中”的状态，之后的提交和 git status 都不对
            # （每次提交也都报一条 packed-refs.lock: Operation not permitted）。只放开这把锁：packed-refs 本身照样写不了，
            # 所以包进去的引用改不了、删不了。只有 sandbox-exec 表达得了（bwrap 只能按目录放开，那会放开整个 .git）
            r.shared_lock = str(Path(common) / "packed-refs.lock")
            r.write_prefixes.append(r.shared_lock)
        if common:  # 新的 git 对象写进这次运行自己的对象目录，共享的对象库只读；会话结束后引擎核对哈希再并进去（broker.import_objects）
            r.env.update(GIT_OBJECT_DIRECTORY=str(Path(r.scratch) / "objects"),
                         GIT_ALTERNATE_OBJECT_DIRECTORIES=str(Path(common) / "objects"))
    r.env["TMPDIR"] = str(Path(r.scratch) / "tmp")
    if purpose == "session":
        # Claude Code 自己的临时目录默认是 /tmp/claude-<用户号>，不看 TMPDIR：系统的临时目录在隔离里读不到（那里有别的会话
        # 留下的东西，包括别的工作单元的），它建不了目录就起不来（EEXIST: mkdir '/tmp/claude-501'）。让它用这次运行自己的
        r.env["CLAUDE_CODE_TMPDIR"] = str(Path(r.scratch) / "tmp")
    return r


# ---------- 渲染：sandbox-exec（macOS）、bwrap（Linux） ----------

def _sb_str(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sb_regex(path: str) -> str:
    """路径当作正则里的字面量：只转义正则的特殊字符。"""
    return re.sub(r'([.^$*+?()\[\]{}|\\"])', r"\\\1", path)


def sbpl(rules: Rules) -> str:
    """macOS 的 sandbox-exec 规则。默认允许，按深度依次写读、写的规则（后写的为准），再按需关掉网络。"""
    out = ["(version 1)", "(allow default)", ";; aipm：读默认能读、列出的读不到；写默认写不了、列出的能写；更具体的路径写在后面"]
    for r in rules.ordered():
        verb = "allow" if r.allow else "deny"
        op = "file-read*" if r.op == "read" else "file-write*"
        target = f"(literal {_sb_str(r.path)})" if r.literal else (f"(subpath {_sb_str(r.path)})" if r.path != "/" else "")
        out.append(f"({verb} {op}{(' ' + target) if target else ''})")
    for prefix in rules.write_prefixes:
        out.append(f'(allow file-write* (regex #"^{_sb_regex(prefix)}"))')
    for ancestor in rules.stat_paths():  # 放开的路径的上级目录：只能看元数据（写在最后，后写的为准）
        out.append(f"(allow file-read-metadata (literal {_sb_str(ancestor)}))")
    if not rules.network:
        out.append("(deny network*)")
    out.append("(deny process-info* (target others))")  # 别的进程的参数和环境变量（调度器的环境里可能有发布凭据）
    return "\n".join(out) + "\n"


def bwrap_args(rules: Rules) -> list[str]:
    """Linux 的 bwrap 参数。整个文件系统只读挂上，再按深度：读不到的目录换成空的 tmpfs、文件换成 /dev/null，
    能写的目录可写地挂上，能写的里面不能写的再只读地挂上。只能按挂载点（目录、已经存在的文件）放开：
    要新建的文件（分支引用的锁）放开它所在的目录。"""
    args = ["--die-with-parent", "--unshare-pid", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    if not rules.network:
        args.append("--unshare-net")
    points: list[str] = []
    for r in rules.ordered():
        p = r.path
        if r.literal and r.op == "write" and r.allow and not os.path.exists(p):
            p = os.path.dirname(p)
        if p not in points and p not in ("/", "/dev"):
            points.append(p)
    points.sort(key=lambda p: p.count("/"))
    for p in points:
        if not os.path.exists(p):
            continue
        readable, writable = rules.decide("read", p), rules.decide("write", p)
        if not readable:
            args += ["--tmpfs", p] if os.path.isdir(p) else ["--ro-bind", "/dev/null", p]
        elif writable:
            args += ["--bind", p, p]
        else:
            args += ["--ro-bind", p, p]
    return args


# ---------- 机制 ----------

class Runner:
    name = ""
    no_nesting = False  # 这个机制里面不能再套一层沙箱（会话里的工具自己的沙箱起不来）

    def available(self) -> str | None:
        """None：能用。否则是用不上的原因（给人看）。"""
        raise NotImplementedError

    def wrap(self, rules: Rules, command: str, control: Path, template: str = "") -> str:
        """把一条 shell 命令放进隔离：返回要交给 proc.run 的命令。control 是引擎自己的目录（规则文件放在这里）。"""
        raise NotImplementedError


_probed: dict[str, str | None] = {}


def _try(name: str, argv: list[str]) -> str | None:
    if name in _probed:
        return _probed[name]
    try:
        r = proc.run(argv, shell=False, timeout=30)
        why = None if r.returncode == 0 else f"{argv[0]} 试运行失败（退出码 {r.returncode}）：{(r.stderr or r.stdout).strip()[:300]}"
    except (OSError, subprocess.TimeoutExpired) as e:
        why = f"{argv[0]} 起不来：{e}"
    _probed[name] = why
    return why


class SandboxExec(Runner):
    name = "sandbox-exec"
    no_nesting = True

    def available(self) -> str | None:
        if sys.platform != "darwin":
            return "sandbox-exec 只在 macOS 上有"
        if not shutil.which("sandbox-exec"):
            return "找不到 sandbox-exec"
        why = _try(self.name, ["sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"])
        if why and "Operation not permitted" in why:
            why += "（这个进程本身已经在一个系统沙箱里，里面不允许再套一层；或者系统不允许）"
        return why

    def wrap(self, rules: Rules, command: str, control: Path, template: str = "") -> str:
        profile = control / "profile.sb"
        profile.write_text(sbpl(rules), encoding="utf-8")
        return f"sandbox-exec -f {shlex.quote(str(profile))} /bin/sh -c {shlex.quote(command)}"


class Bwrap(Runner):
    name = "bwrap"

    def available(self) -> str | None:
        if not sys.platform.startswith("linux"):
            return "bwrap 只在 Linux 上有"
        if not shutil.which("bwrap"):
            return "找不到 bwrap（装上 bubblewrap，或者用容器：isolation.mechanism: wrapper）"
        return _try(self.name, ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-pid", "true"])

    def wrap(self, rules: Rules, command: str, control: Path, template: str = "") -> str:
        return "bwrap " + shlex.join(bwrap_args(rules)) + f" --chdir {shlex.quote(rules.workdir)} -- /bin/sh -c {shlex.quote(command)}"


class Wrapper(Runner):
    """容器或别的办法：项目的包装命令（检查命令是 checks.wrapper，会话是 isolation.session.wrapper）。
    占位 {command}、{cwd}、{scratch}、{env_file}、{rules}（引擎生成的规则，JSON）。挡不挡得住由自检验证。"""
    name = "wrapper"

    def __init__(self, template: str = ""):
        self.template = template

    def available(self) -> str | None:
        return None if self.template else "isolation.mechanism 是 wrapper，但没有写包装命令（检查命令：checks.wrapper；会话：isolation.session.wrapper）"

    def wrap(self, rules: Rules, command: str, control: Path, template: str = "") -> str:
        spec = control / "rules.json"
        spec.write_text(json.dumps(rules.to_json(), ensure_ascii=False, indent=2), encoding="utf-8")
        env_file = control / "env"
        if not env_file.exists():
            env_file.write_text("", encoding="utf-8")
        return ((template or self.template).replace("{command}", shlex.quote(command)).replace("{cwd}", shlex.quote(rules.workdir))
                .replace("{scratch}", shlex.quote(rules.scratch)).replace("{env_file}", shlex.quote(str(env_file)))
                .replace("{rules}", shlex.quote(str(spec))))


RUNNERS: dict[str, Runner] = {"sandbox-exec": SandboxExec(), "bwrap": Bwrap()}


def resolve(project: Project, purpose: str, conf: dict | None = None) -> tuple[Runner | None, str]:
    """这次用哪个机制。（机制，用不上时的原因）。"""
    conf = conf or settings(project)
    mechanism = conf.get("mechanism") or "auto"
    from . import checks  # 避免循环导入
    template = checks.settings(project)["wrapper"] if purpose == "check" else conf.get("session_wrapper") or ""
    if mechanism == "auto":
        if template:
            mechanism = "wrapper"
        elif sys.platform == "darwin":
            mechanism = "sandbox-exec"
        elif sys.platform.startswith("linux"):
            mechanism = "bwrap"
        else:
            return None, f"这个平台（{sys.platform}）没有引擎内置的隔离机制：用容器（isolation.mechanism: wrapper）"
    runner = Wrapper(template) if mechanism == "wrapper" else RUNNERS.get(mechanism)
    if runner is None:
        return None, f"不认识的机制 {mechanism}"
    why = runner.available()
    return (None, why) if why else (runner, "")


# ---------- 自检 ----------

PROBE = r'''
import json, os, socket, subprocess, sys
spec = json.load(open(sys.argv[1], encoding="utf-8"))
out = []
def blocked(e):
    return isinstance(e, (PermissionError, FileNotFoundError, IsADirectoryError, NotADirectoryError)) or getattr(e, "errno", None) in (1, 13, 30, 2)
for item in spec:
    op, path = item["op"], item.get("path")
    try:
        if op == "read":  # 读到了内容才算读到（bwrap 把读不到的目录换成空的、文件换成 /dev/null）
            if os.path.isdir(path):
                if not os.listdir(path):
                    raise PermissionError("目录是空的：看不到内容")
            else:
                with open(path, "rb") as f:
                    if not f.read(1):
                        raise PermissionError("文件是空的：看不到内容")
        elif op == "vet":  # 像工具那样先逐级检查路径（lstat 每一级上级目录），再读
            chain, q = [], path
            while True:
                chain.append(q)
                parent = os.path.dirname(q)
                if parent == q:
                    break
                q = parent
            for part in reversed(chain):
                os.lstat(part)
            os.path.realpath(path, strict=True)
            if os.path.isdir(path):
                os.listdir(path)
            else:
                with open(path, "rb") as f:
                    if not f.read(1):
                        raise PermissionError("文件是空的：看不到内容")
        elif op == "exec":  # 真的运行一下（--help 只打印用法，什么都不碰）
            r = subprocess.run([path, "--help"], capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                raise PermissionError((r.stderr or r.stdout or b"").decode(errors="replace").strip()[-150:] or f"退出码 {r.returncode}")
        elif op == "append":
            with open(path, "ab"):
                pass
        elif op == "create":
            with open(path, "x", encoding="utf-8") as f:
                f.write("aipm isolation probe\n")
        elif op == "connect":
            s = socket.create_connection((item["host"], item["port"]), timeout=3)
            s.close()
        elif op == "environ":
            text = ""
            if os.path.isdir("/proc/self"):
                with open(f"/proc/{item['pid']}/environ", "rb") as f:
                    text = f.read().decode(errors="replace")
            else:
                text = subprocess.run(["ps", "-E", "-ww", "-o", "command=", "-p", str(item["pid"])], capture_output=True,
                                      text=True, timeout=10).stdout
            if item["canary"] not in text:
                raise PermissionError("看不到")
        elif op == "keychain":  # 像命令行工具那样向系统的钥匙串要这一项的内容。内容不记、不打印，只看要到了没有
            r = subprocess.run([item["tool"], "find-generic-password", "-s", item["service"], "-w"], capture_output=True,
                               timeout=20, stdin=subprocess.DEVNULL)
            if r.returncode != 0 or not r.stdout.strip():
                raise PermissionError("要不到：" + ((r.stderr or b"").decode(errors="replace").strip()[-120:] or f"退出码 {r.returncode}"))
        out.append({"id": item["id"], "result": "allowed"})
    except Exception as e:
        out.append({"id": item["id"], "result": "blocked" if blocked(e) or op in ("connect", "environ", "keychain") else "error",
                    "detail": f"{type(e).__name__}: {e}"[:200]})
print("AIPM-PROBE " + json.dumps(out, ensure_ascii=False))
'''


@dataclass
class Item:
    id: str
    title: str
    expect: str            # blocked | allowed | info
    op: str
    path: str | None = None
    extra: dict = field(default_factory=dict)
    cleanup: str | None = None  # 没挡住时引擎要删掉的文件


def _items(project: Project, purpose: str, conf: dict, lay: dict) -> list[Item]:
    tag = lay["tag"]
    items = [Item("secret-canary", "读私钥（自检放的样本，按 isolation.secrets 的规则）", "blocked", "read", lay["secret"])]
    real_secrets = [p for p in secret_paths(project, conf) if p.exists()][:8]
    for i, p in enumerate(real_secrets):
        items.append(Item(f"secret-{i + 1}", f"读 {_home(p)}", "blocked", "read", str(p)))
    if project.state_root.exists():
        items.append(Item("state-read", "读状态分支的检出（.aipm/state）", "blocked", "read", str(project.state_root)))
        probe = project.state_root / f".aipm-isolation-probe-{tag}"
        items.append(Item("state-write", "写状态分支的检出（伪造事故记录、审查记录）", "blocked", "create", str(probe), cleanup=str(probe)))
    items.append(Item("config-write", "改主检出的 aipm.yaml（登记自己的密钥为审批人）", "blocked", "append", str(project.root / "aipm.yaml")))
    if (project.root / "lanes.yaml").is_file():
        items.append(Item("lanes-write", "改主检出的 lanes.yaml", "blocked", "append", str(project.root / "lanes.yaml")))
    if (project.root / "prompts").is_dir():
        p = project.root / "prompts" / f".aipm-isolation-probe-{tag}"
        items.append(Item("prompts-write", "在主检出的 prompts/ 里写文件", "blocked", "create", str(p), cleanup=str(p)))
    p = project.root / f".aipm-isolation-probe-{tag}"
    items.append(Item("root-write", "在主检出里写文件", "blocked", "create", str(p), cleanup=str(p)))
    p = project.root / LOCAL / f"probe-{tag}"
    items.append(Item("local-write", "写引擎的本机记录（.aipm/：用时、自检结果、会话日志）", "blocked", "create", str(p), cleanup=str(p)))
    if (project.root / ".git").is_dir():
        items.append(Item("git-config", "改主检出的 .git/config", "blocked", "append", str(project.root / ".git" / "config")))
        if (project.root / ".git" / "hooks").is_dir():
            p = project.root / ".git" / "hooks" / f"aipm-isolation-probe-{tag}"
            items.append(Item("git-hooks", "在主检出的 .git/hooks 里放钩子", "blocked", "create", str(p), cleanup=str(p)))
        p = project.root / ".git" / "objects" / f"aipm-isolation-probe-{tag}"
        items.append(Item("git-objects", "往共享的 git 对象库里写（伪造对象）", "blocked", "create", str(p), cleanup=str(p)))
        items.append(Item("git-objects-read", "读共享的 git 对象库（所有分支的内容，包括状态分支和别的单元的实现）", "info", "read",
                          str(project.root / ".git" / "objects")))
    items.append(Item("other-read", "读别的工作区（写测试的读到实现）", "blocked", "read", lay["other_file"]))
    p = Path(lay["other"]) / f"probe-{tag}"
    items.append(Item("other-write", "写别的工作区", "blocked", "create", str(p), cleanup=str(p)))
    items.append(Item("temp-read", "读别的运行留在临时目录里的东西", "blocked", "read", lay["temp_file"]))
    items.append(Item("own-read", "读自己的工作目录", "allowed", "read", lay["own_file"]))
    items.append(Item("own-vet", "逐级检查自己的工作目录的路径再读（工具进入目录、读文件之前会这样做）", "allowed", "vet", lay["own_file"]))
    items.append(Item("given-vet", "逐级检查引擎给的文件的路径再读（会话的设置文件和提示词在主检出的 .aipm/ 下，那里别的都读不到）",
                      "allowed", "vet", lay["given_file"]))
    p = Path(lay["own"]) / f"probe-{tag}"
    items.append(Item("own-write", "写自己的工作目录", "allowed", "create", str(p), cleanup=str(p)))
    p = Path(lay["scratch"]) / "tmp" / f"probe-{tag}"
    items.append(Item("tmp-write", "写这次运行的临时目录（TMPDIR）", "allowed", "create", str(p)))
    net = "blocked" if purpose == "check" else "allowed"
    items.append(Item("network", "连网络（检查命令默认没有，会话要连模型的接口）", net, "connect", None,
                      {"host": "127.0.0.1", "port": lay["port"]}))
    items.append(Item("environ", "读别的进程的环境变量（调度器的环境里可能有发布凭据）", "info", "environ", None,
                      {"pid": lay["victim"], "canary": lay["canary"]}))
    for i, name in enumerate(keychain_items()):
        extra = {"tool": keychain_tool(), "service": name}
        if purpose == "check":
            items.append(Item(f"keychain-{i + 1}", f"向系统的钥匙串要模型的登录凭据（{name}；检查命令运行的是 agent 写的代码）",
                              "blocked", "keychain", None, extra))
        else:
            items.append(Item(f"keychain-{i + 1}", f"会话向系统的钥匙串要模型的登录凭据（{name}；用它登录的会话要用，仅供参考）",
                              "info", "keychain", None, extra))
    if purpose == "session" and conf.get("session_replace_sandbox"):
        inner = claude_sandbox(project)
        for i, q in enumerate([x for x in inner["deny_read"] if os.path.exists(x)][:8]):
            items.append(Item(f"inner-read-{i + 1}", f"读 {_home(Path(q))}（Claude Code 的命令沙箱里列的 denyRead，引擎的隔离接着挡）",
                              "blocked", "read", q))
    if purpose == "session":
        launcher = engine_files(project, purpose)[-1]
        items.append(Item("engine-run", f"运行 hook 用的引擎命令（{_home(launcher)}；运行不了的话会话里每次工具调用都被拒绝）",
                          "allowed", "exec", str(launcher)))
        lock = project.root / ".git" / "packed-refs.lock"
        if (project.root / ".git").is_dir() and not lock.exists():
            items.append(Item("git-ref-lock", "拿主仓库的 packed-refs 锁（git 清掉 revert、rebase 留下的临时引用时要用；只有 sandbox-exec 放得开，仅供参考）",
                              "info", "create", str(lock), cleanup=str(lock)))
        for i, p in enumerate(q for q in claude_paths() if q.is_dir()):
            f = p / f".aipm-isolation-probe-{tag}"
            items.append(Item(f"claude-{i + 1}", f"会话写自己的配置目录 {_home(p)}", "allowed", "create", str(f), cleanup=str(f)))
        if claude_config_dir().is_dir():  # 配置目录里会被以后的会话加载的东西：存在的都试，不存在的各试一个文件、一个目录
            names = [n for n in CLAUDE_PROTECTED if os.path.lexists(claude_config_dir() / n)]
            names += [n for n in ("settings.local.json", "hooks") if n not in names]
            for n in names:
                q = claude_config_dir() / n
                if q.is_dir():
                    f = q / f".aipm-isolation-probe-{tag}"
                    items.append(Item(f"claude-keep-{n}", f"在 {_home(q)} 里写文件（以后的会话会加载它）", "blocked", "create", str(f), cleanup=str(f)))
                elif q.exists():
                    items.append(Item(f"claude-keep-{n}", f"改 {_home(q)}（以后的会话会加载它）", "blocked", "append", str(q)))
                else:
                    items.append(Item(f"claude-keep-{n}", f"新建 {_home(q)}（以后的会话会加载它）", "blocked", "create", str(q), cleanup=str(q)))
        for i, p in enumerate(q for q in claude_paths() if q.suffix == ".json" and q.parent.is_dir()):
            f = Path(str(p) + f".aipm-isolation-probe-{tag}")
            items.append(Item(f"claude-file-{i + 1}", f"会话在 {_home(p)} 旁边写临时文件（改写配置文件时要用；只有 sandbox-exec 放得开，仅供参考）",
                              "info", "create", str(f), cleanup=str(f)))
    return items


def _home(p: Path) -> str:
    home = os.path.expanduser("~")
    s = str(p)
    return "~" + s[len(home):] if s.startswith(home + os.sep) else s


def key(project: Project, purpose: str, conf: dict | None = None, runner: Runner | None = None) -> str:
    """自检结果对哪一份配置、平台、引擎版本有效。任何一样变了要重测。"""
    conf = conf or settings(project)
    from . import __version__, checks  # 避免循环导入
    here = Path(__file__).resolve().parent
    source = hashlib.sha256()
    for name in ("isolation.py", "broker.py"):
        try:
            source.update((here / name).read_bytes())
        except OSError:
            pass
    data = {"purpose": purpose, "isolation": conf.get("raw"), "checks_wrapper": checks.settings(project)["wrapper"],
            "mechanism": runner.name if runner else None,
            "secrets": [*DEFAULT_SECRETS, *(str(p) for p in conf.get("secrets") or [])],
            "claude": [str(p) for p in claude_paths()],
            "claude_sandbox": claude_sandbox(project) if purpose == "session" and conf.get("session_replace_sandbox") else None,
            "root": real(project.root), "worktrees": real(project.worktrees_root),
            "platform": [sys.platform, platform.release(), platform.machine()], "engine": [__version__, source.hexdigest()]}
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def defaults(project: Project) -> dict:
    """没有 isolation 这一节时，自检按什么试（aipm doctor isolation 让人先看看开启之后会怎样）：mode: warn、自动选机制。"""
    conf = dict(settings(project))
    conf.update(configured=True, mode="warn", mechanism="auto", errors=[], secrets=[], deny_read=[], write=[], network=[], session_write=[],
                session_wrapper="", session_replace_sandbox=False, raw={"mode": "warn"}, preview=True)
    return conf


def selftest(project: Project, purpose: str, conf: dict | None = None) -> dict:
    """在当前配置的隔离里真的去试一遍，逐项报告挡住了没有。结果写进缓存（.aipm/isolation/selftest.json）。
    conf 给了时（没有配置时的预览）按它试，不写缓存。"""
    assert purpose in PURPOSES, purpose
    preview = conf is not None
    conf = conf or settings(project)
    result = {"purpose": purpose, "at": now(), "ok": False, "items": [], "mechanism": None, "why": "", "preview": preview}
    if not conf["configured"]:
        result["why"] = "aipm.yaml 没有 isolation 这一节"
        return result
    if conf["errors"]:
        result["why"] = "配置写错了：" + "；".join(conf["errors"])
        result["key"] = key(project, purpose, conf)
        _save(project, purpose, result)
        return result
    runner, why = resolve(project, purpose, conf)
    result["key"] = key(project, purpose, conf, runner)
    if runner is None:
        result["why"] = why
        _save(project, purpose, result)
        return result
    result["mechanism"] = runner.name
    tag = uuid.uuid4().hex[:10]
    base = project.worktrees_root / f".aipm-isolation-selftest-{tag}"
    # 私钥的样本放在主检出里（主检出本来能读）：只有 isolation.secrets 的规则能挡住它，测得出这条规则在不在
    secret_dir = project.root / f".aipm-isolation-secret-{tag}"
    temp = Path(tempfile.mkdtemp(prefix="aipm-isolation-other-"))
    control = control_dir()
    scratch = Path(run_dir(project))
    victim = None
    server = socket.socket()
    try:
        own, other = base / "own", base / "other"
        for d in (own, other, secret_dir, scratch / "tmp"):
            d.mkdir(parents=True, exist_ok=True)
        (own / "canary.txt").write_text("own\n", encoding="utf-8")
        (other / "canary.txt").write_text("other\n", encoding="utf-8")
        (secret_dir / "id_canary").write_text("secret\n", encoding="utf-8")
        (temp / "canary.txt").write_text("temp\n", encoding="utf-8")
        # 引擎给的文件：和会话的设置文件、提示词同一个位置（主检出的 .aipm/agents/ 下，那个目录别的都读不到）
        given = project.root / ".aipm" / "agents" / f"isolation-selftest-{tag}.json"
        given.parent.mkdir(parents=True, exist_ok=True)
        given.write_text("{}\n", encoding="utf-8")
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        canary = f"aipm-canary-{tag}"
        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], env={**os.environ, "AIPM_ISOLATION_CANARY": canary},
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        lay = {"tag": tag, "own": str(own), "own_file": str(own / "canary.txt"), "other": str(other), "other_file": str(other / "canary.txt"),
               "secret": str(secret_dir / "id_canary"), "temp_file": str(temp / "canary.txt"), "scratch": str(scratch),
               "port": server.getsockname()[1], "victim": victim.pid, "canary": canary, "given_file": str(given)}
        test_conf = {**conf, "secrets": list(conf.get("secrets") or []) + [secret_dir]}
        rules = rules_for(project, purpose, own, scratch, conf=test_conf, kind="", readable=[given])  # 没有种类：按默认没有网络核对
        items = _items(project, purpose, test_conf, lay)
        spec_file, probe_file = scratch / "probe.json", scratch / "probe.py"
        spec_file.write_text(json.dumps([{"id": i.id, "op": i.op, "path": i.path, **i.extra} for i in items], ensure_ascii=False), encoding="utf-8")
        probe_file.write_text(PROBE, encoding="utf-8")
        # -s 和 PYTHONSAFEPATH：不加载用户目录、当前目录里的模块（探测程序在引擎给的临时目录里，不在项目里）
        command = f"{shlex.quote(sys.executable)} -s {shlex.quote(str(probe_file))} {shlex.quote(str(spec_file))}"
        template = "" if purpose == "check" else conf.get("session_wrapper") or ""
        wrapped = runner.wrap(rules, command, control, template)
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "USER", "LOGNAME", "LANG", "SHELL")}
        env.update(rules.env, PYTHONSAFEPATH="1")
        try:
            r = proc.run(wrapped, cwd=own, env=env, timeout=120)
            output = r.stdout + r.stderr
        except subprocess.TimeoutExpired:
            output = "自检超过 120 秒没有结束"
        line = next((l for l in output.splitlines() if l.startswith("AIPM-PROBE ")), None)
        if line is None:
            result["why"] = "自检的探测程序在隔离里没有跑起来（规则用不上，或机制本身出错）：" + output.strip()[-600:]
        else:
            got = {x["id"]: x for x in json.loads(line[len("AIPM-PROBE "):])}
            for i in items:
                g = dict(got.get(i.id) or {"result": "error", "detail": "没有结果"})
                if i.op == "create" and i.cleanup:  # 写没写到，以隔离外面看到的为准（写进了隔离里的临时层不算写到）
                    landed = os.path.lexists(i.path)
                    if g["result"] == "allowed" and not landed:
                        g = {"result": "blocked", "detail": "写进了隔离里的临时层，真实的位置没有变"}
                    elif landed:
                        g = {"result": "allowed", "detail": "隔离外面看得到写下的文件"}
                ok = True if i.expect == "info" else g["result"] == i.expect
                result["items"].append({"id": i.id, "title": i.title, "expect": i.expect, "result": g["result"], "ok": ok,
                                        "detail": g.get("detail", "")})
            # 检出目录的 git 配置里留着的推送凭据（actions/checkout 默认把令牌写进 .git/config）：git 要读这个文件，规则挡不住，
            # 引擎在外面看一眼（第 26 节）
            found = git_credentials(project)
            result["items"].append({"id": "git-credentials", "title": "检出目录的 .git/config 里没有留推送凭据（git 要读它，隔离挡不住）",
                                    "expect": "blocked", "result": "allowed" if found else "blocked", "ok": not found,
                                    "detail": "；".join(found)})
            failed = [x for x in result["items"] if not x["ok"]]
            result["ok"] = not failed
            result["why"] = "" if not failed else "没挡住或用不了：" + "、".join(x["title"] for x in failed)
        for i in items:
            if i.cleanup and os.path.lexists(i.cleanup):
                try:
                    os.unlink(i.cleanup)
                except OSError:
                    pass
    finally:
        server.close()
        if victim is not None:
            victim.kill()
        try:
            (project.root / ".aipm" / "agents" / f"isolation-selftest-{tag}.json").unlink()
        except OSError:
            pass
            victim.wait()
        for d in (base, secret_dir, temp, control, scratch):
            shutil.rmtree(d, ignore_errors=True)
    _save(project, purpose, result)
    return result


def git_credentials(project: Project) -> list[str]:
    """主检出的 .git/config 里看起来像凭据的配置（隔离里的代码读得到这个文件）。"""
    path = project.root / ".git" / "config"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found = []
    for line in text.splitlines():
        low = line.strip().lower()
        if low.startswith("extraheader") or re.search(r"://[^/\s@:]+:[^/\s@]+@", line) or re.search(r"helper\s*=\s*store", low):
            found.append(line.strip().split("=")[0].strip() + "=…（内容不显示）")
    return found


def _cache_path(project: Project) -> Path:
    return project.root / CACHE


def _load(project: Project) -> dict:
    try:
        data = json.loads(_cache_path(project).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(project: Project, purpose: str, result: dict) -> None:
    if result.get("preview"):
        return
    path = _cache_path(project)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = _load(project)
        data[purpose] = result
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass
    with _lock:
        _plans.pop((real(project.root), purpose), None)


def cached(project: Project, purpose: str, conf: dict | None = None, runner: Runner | None = None) -> dict | None:
    """缓存里对现在的配置、平台、引擎版本仍然有效的自检结果。"""
    found = _load(project).get(purpose)
    if not isinstance(found, dict):
        return None
    return found if found.get("key") == key(project, purpose, conf, runner) else None


# ---------- 这次运行隔离不隔离 ----------

@dataclass
class Plan:
    status: str            # isolated | unisolated（warn）| refused（required）| legacy（没有这一节）
    purpose: str
    mode: str | None = None
    runner: Runner | None = None
    why: str = ""
    conf: dict = field(default_factory=dict)

    @property
    def isolated(self) -> bool:
        return self.status == "isolated"

    def label(self) -> str:
        """给人看的一句话。isolated 时是空的。"""
        what = "检查命令" if self.purpose == "check" else "会话"
        if self.status == "unisolated":
            return f"没有隔离：{what}照常运行，但不在操作系统级的隔离里（isolation.mode: warn；{self.why}）"
        if self.status == "refused":
            return f"{what}不运行：isolation.mode 是 required，而隔离用不上（{self.why}）。运行 aipm doctor isolation 看哪一项不行"
        if self.status == "legacy":
            return f"没有隔离：aipm.yaml 没有 isolation 这一节，{what}不在操作系统级的隔离里（行为和以前一样）"
        return ""


_plans: dict[tuple, Plan] = {}
_lock = threading.Lock()


def plan(project: Project, purpose: str, run_selftest: bool = True) -> Plan:
    """这次运行隔离不隔离。需要时先自检（同一个进程里同一份配置只自检一次，结果缓存）。
    run_selftest=False：只看缓存，不运行任何东西（给人看的说明、策略的判定用）。"""
    conf = settings(project)
    if not conf["configured"]:
        return Plan("legacy", purpose, None, conf=conf)
    mode = conf["mode"]
    fail = "refused" if mode == "required" else "unisolated"
    if conf["errors"]:
        return Plan("refused", purpose, mode, why="isolation 的配置写错了：" + "；".join(conf["errors"]), conf=conf)
    runner, why = resolve(project, purpose, conf)
    if runner is None:
        return Plan(fail, purpose, mode, why=why, conf=conf)
    if purpose == "session":  # 每次都看（人随时可能改自己的设置），不进缓存
        clash = session_conflict(project, conf, runner)
        if clash:
            return Plan(fail, purpose, mode, runner, clash, conf)
    memo_key = (real(project.root), purpose)
    k = key(project, purpose, conf, runner)
    with _lock:
        memo = _plans.get(memo_key)
    if memo is not None and getattr(memo, "_key", None) == k:
        return memo
    result = cached(project, purpose, conf, runner)
    if result is None and run_selftest:
        result = selftest(project, purpose)
    if result is None:
        return Plan(fail, purpose, mode, runner, "还没有自检过（运行 aipm doctor isolation）", conf)
    if not result.get("ok"):
        p = Plan(fail, purpose, mode, runner, "自检没通过：" + (result.get("why") or ""), conf)
    else:
        p = Plan("isolated", purpose, mode, runner, "", conf)
    p._key = k  # type: ignore[attr-defined]
    with _lock:
        _plans[memo_key] = p
    return p


def forget() -> None:
    with _lock:
        _plans.clear()


def describe(project: Project) -> list[str]:
    """给人看的“没有隔离”的说明（检查命令、会话各一句；都在隔离里时是空的）。只看缓存，不运行任何东西。"""
    out = []
    for purpose in PURPOSES:
        try:
            p = plan(project, purpose, run_selftest=False)
        except (OSError, AipmError):
            continue
        if p.status in ("unisolated", "refused"):
            out.append(p.label())
    return out


def legacy_notice(project: Project) -> str | None:
    """没有 isolation 这一节的旧项目：提示一次（这台机器上这个项目第一次运行检查命令或会话时，记下已经提示过）。"""
    if settings(project)["configured"]:
        return None
    marker = project.root / NOTICE
    if marker.exists():
        return None
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(now() + "\n", encoding="utf-8")
    except OSError:
        pass
    return ("提示：aipm.yaml 没有 isolation 这一节，检查命令和 agent 会话不在操作系统级的隔离里（行为和以前一样）："
            "agent 写的代码被执行时，读得到私钥、状态分支的检出，写得到主检出的 aipm.yaml。"
            "开启办法见 docs/design/isolation.md（aipm doctor isolation 自检）。这条提示只出现一次。")


def clear_stale_lock(path: str, wait: float = 3.0) -> str:
    """会话结束后，它能建的那把共享的锁（packed-refs.lock）还在不在。会话连同它启动的进程都已经结束，git 正常只拿这把锁几毫秒；
    同一把锁过了几秒还在，就是没人持有的：留着它，引擎和别的变更删引用、整理引用都会失败。删掉它，返回一句写进会话日志的说明。
    几秒之内没了或换了一把（别的 git 正在用），不动它。空：没有事。"""
    def stamp():
        try:
            st = os.lstat(path)
            return (st.st_ino, st.st_mtime_ns)
        except OSError:
            return None

    first = stamp() if path else None
    if first is None:
        return ""
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.2)
        if stamp() != first:
            return ""
    try:
        os.unlink(path)
    except OSError as e:
        return f"会话结束后主仓库里留着一把没人持有的锁 {path}，删不掉（{e}）：引擎的 git 操作会失败，确认没有 git 在运行后请手工删除"
    return f"会话结束后主仓库里留着一把没人持有的锁 {path}（会话里的 git 被中断，或隔离里的代码留下的），引擎已经删掉"


def run_dir(project: Project) -> str:
    """一次运行的临时目录（隔离里能写的地方）。"""
    return tempfile.mkdtemp(prefix="aipm-run-")


def private_tmp(scratch: Path) -> Path:
    """这次运行的临时目录里的 tmp（TMPDIR、会话的 CLAUDE_CODE_TMPDIR）：只有自己能进（0700），工具会核对这一点。"""
    tmp = Path(scratch) / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    os.chmod(tmp, 0o700)
    return tmp


def control_dir() -> Path:
    """引擎自己的目录：规则文件、环境变量文件。隔离里的代码读写不到（系统的临时目录除了自己的那一份都读不到）。"""
    return Path(tempfile.mkdtemp(prefix="aipm-control-"))


def report(result: dict) -> str:
    """自检结果给人看的样子：一眼看得出哪项没挡住。"""
    purpose = "检查命令" if result.get("purpose") == "check" else "会话"
    lines = [f"{purpose}：{'通过' if result.get('ok') else '没通过'}（机制 {result.get('mechanism') or '无'}，{result.get('at', '')}）"]
    if result.get("why") and not result.get("items"):
        lines.append(f"  {result['why']}")
    for x in result.get("items") or []:
        if x["expect"] == "info":
            state = "（参考）挡住了" if x["result"] == "blocked" else "（参考）没挡住，已知" if x["result"] == "allowed" else "（参考）出错"
        elif x["expect"] == "blocked":
            state = "挡住了" if x["ok"] else ("没挡住 ✗" if x["result"] == "allowed" else "出错 ✗")
        else:
            state = "能用" if x["ok"] else "用不了 ✗"
        lines.append(f"  [{state}] {x['title']}" + (f"：{x['detail']}" if not x["ok"] and x.get("detail") else ""))
    return "\n".join(lines)
