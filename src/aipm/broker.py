"""隔离里的会话怎么用引擎：代理（规则见 docs/design/02-engine.md 第 26 节）。

会话在操作系统级的隔离里读不到状态分支的检出、主检出的 .aipm，写不了它们。可会话里的 hook（aipm guard ...）和 agent 运行的
aipm 命令（status、check、submit、task done……）都要读写状态。做法：会话里的 aipm 不自己做，把命令交给隔离外面的代理，
由代理以这个会话的身份执行，把输出和退出码交回来。

- 身份由引擎定：代理启动时记下这个会话的角色、变更、工作单元、工作区，请求里写什么都不当真。
- 只代 agent 能运行的命令（guard.AGENT_AIPM）和三个 hook；人的命令、调度器、自检一律不代。
- 连接用本机的 TCP 端口，口令写在这次会话自己的临时目录里（别的会话、检查命令读不到）。没有口令、口令不对一律拒绝。
- 会话的 git 对象写进它自己的对象目录（共享的对象库只读，防伪造对象）；代理在执行每条命令之前、会话结束之后，
  核对每个对象的哈希再并进共享的对象库（import_objects），哈希对不上的不并、记下来。

没有开启隔离时这里什么都不用：会话里的 aipm 照旧直接运行（待办箱照旧兜底）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import zlib
from pathlib import Path

from . import proc
from .repo import Project, git_run

ENV = "AIPM_BROKER_FILE"  # 会话里的 aipm 看到它就把命令交给代理
MAX_REQUEST = 8 * 1024 * 1024
HOOKS = (("guard", "bash"), ("guard", "read"), ("guard", "write"))
TYPES = (b"blob", b"tree", b"commit", b"tag")


def refusal(argv) -> str | None:
    """代理能不能代这条命令。只代 agent 能运行的命令和 hook。"""
    from . import guard  # 避免循环导入

    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return "请求的格式不对"
    positional = [a for a in argv if not a.startswith("-")]
    if tuple(positional[:2]) in HOOKS:
        return None
    if any(tuple(positional[:len(k)]) == k for k in guard.AGENT_AIPM):
        return None
    return f"aipm {' '.join(positional[:2])} 不是 agent 能运行的命令，代理不代它执行"


class Broker:
    """一个会话的代理。start() 之后把 file 交给会话（环境变量 AIPM_BROKER_FILE），会话结束后 stop()。"""

    def __init__(self, project: Project, identity: dict, work_root: Path, scratch: Path, objects: Path | None = None):
        self.project, self.identity, self.work_root = project, dict(identity), Path(work_root).resolve()
        self.scratch, self.objects = Path(scratch), objects
        self.token = secrets.token_hex(32)
        self.file = self.scratch / "broker.json"
        self.calls: list[dict] = []
        self.rejected: list[str] = []  # 哈希对不上、没并进共享对象库的对象
        self._server = None
        self._thread = None
        self._import_lock = threading.Lock()
        self._imported: set[str] = set()

    def start(self) -> "Broker":
        broker = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    raw = self.rfile.readline(MAX_REQUEST)
                    req = json.loads(raw.decode("utf-8"))
                    reply = broker.serve(req)
                except Exception as e:  # 代理自己出错：拒绝（hook 的 2 就是拒绝）
                    reply = {"code": 2, "stdout": "", "stderr": f"代理出错：{type(e).__name__}：{e}\n"}
                self.wfile.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        host, port = self._server.server_address[:2]
        self.file.write_text(json.dumps({"host": host, "port": port, "token": self.token}), encoding="utf-8")
        os.chmod(self.file, 0o600)
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        self.import_objects()

    def env(self) -> dict:
        return {ENV: str(self.file)}

    def serve(self, req: dict) -> dict:
        if not isinstance(req, dict) or not hmac.compare_digest(str(req.get("token") or "").encode("utf-8"), self.token.encode("utf-8")):
            return {"code": 2, "stdout": "", "stderr": "代理拒绝：口令不对\n"}
        argv = req.get("argv")
        why = refusal(argv)
        if why:
            self.calls.append({"argv": argv, "refused": why})
            return {"code": 2, "stdout": "", "stderr": why + "\n"}
        cwd = Path(str(req.get("cwd") or self.work_root))
        try:
            inside = cwd.resolve().is_relative_to(self.work_root)
        except OSError:
            inside = False
        cwd = cwd.resolve() if inside and cwd.is_dir() else self.work_root
        stdin = req.get("stdin") if isinstance(req.get("stdin"), str) else None
        self.import_objects()  # 会话刚提交的对象先并进来，引擎的 git 才看得到
        from . import agents  # 避免循环导入
        env = agents.session_env(self.project)
        env.pop(ENV, None)
        env.update({k: v for k, v in self.identity.items() if v})
        package = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = package + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        try:
            r = proc.run([sys.executable, "-m", "aipm", *argv], shell=False, cwd=cwd, env=env, timeout=3600, input=stdin)
            reply = {"code": r.returncode, "stdout": r.stdout, "stderr": r.stderr}
        except subprocess.TimeoutExpired:
            reply = {"code": 2, "stdout": "", "stderr": "代理执行超过 3600 秒，已结束\n"}
        self.calls.append({"argv": argv, "code": reply["code"]})
        return reply

    def import_objects(self) -> list[str]:
        """把会话自己的对象目录里的对象核对哈希后并进共享的对象库。返回这次并进去的对象。"""
        if self.objects is None:
            return []
        with self._import_lock:
            done, bad = import_objects(self.project.root, self.objects, self._imported)
            self.rejected += bad
            return done


def import_objects(root: Path, private: Path, seen: set[str] | None = None) -> tuple[list[str], list[str]]:
    """private（会话的 GIT_OBJECT_DIRECTORY）里的对象 → root 的共享对象库。

    散的对象：解压、按 git 的格式重算哈希，和文件名对得上、类型认识才写进去（已经有的不动）。打包的：交给 git index-pack
    （它逐个核对哈希，缺了基础对象就失败）。符号链接、对不上的一律不并，返回（并进去的，没并的及原因）。"""
    seen = set() if seen is None else seen
    done, bad = [], []
    private = Path(private)
    if not private.is_dir():
        return done, bad
    common = root / ".git" / "objects"
    algo = _object_format(root)
    width = 40 if algo == "sha1" else 64
    for sub in sorted(private.iterdir()):
        if sub.is_symlink() or not sub.is_dir() or len(sub.name) != 2:
            continue
        for f in sorted(sub.iterdir()):
            name = sub.name + f.name
            if name in seen:
                continue
            seen.add(name)
            if f.is_symlink() or not f.is_file() or len(name) != width:
                bad.append(f"{name}：不是普通文件或名字不对")
                continue
            try:
                data = zlib.decompress(f.read_bytes())
                header, _, body = data.partition(b"\0")
                kind, _, size = header.partition(b" ")
                ok = kind in TYPES and size.isdigit() and int(size) == len(body) and hashlib.new(algo, data).hexdigest() == name
            except (OSError, zlib.error, ValueError):
                ok = False
            if not ok:
                bad.append(f"{name}：内容和名字（哈希）对不上，没有并进共享的对象库")
                continue
            target = common / sub.name / f.name
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{f.name}.{os.getpid()}.tmp")
            shutil.copyfile(f, tmp)
            os.chmod(tmp, 0o444)
            os.replace(tmp, target)
            done.append(name)
    pack_dir = private / "pack"
    if pack_dir.is_dir() and not pack_dir.is_symlink():
        for pack in sorted(pack_dir.glob("*.pack")):
            if pack.name in seen or pack.is_symlink():
                continue
            seen.add(pack.name)
            r = git_run(root, "index-pack", "--stdin", input=pack.read_bytes(), binary=True, timeout=600)
            if r.returncode != 0:
                bad.append(f"{pack.name}：git index-pack 核对不过：{r.stderr.decode(errors='replace')[:200]}")
            else:
                done.append(pack.name)
    return done, bad


def _object_format(root: Path) -> str:
    r = git_run(root, "rev-parse", "--show-object-format")
    fmt = (r.stdout or "").strip() if r.returncode == 0 else "sha1"
    return fmt if fmt in ("sha1", "sha256") else "sha1"


# ---------- 会话里的一端 ----------

def client(argv: list[str]) -> int:
    """会话里的 aipm：把命令交给代理，照原样打印输出，返回退出码。连不上、被拒绝都是 2（对 hook 就是拒绝）。"""
    path = os.environ.get(ENV, "")
    try:
        info = json.loads(Path(path).read_text(encoding="utf-8"))
        stdin = sys.stdin.read() if argv[:1] == ["guard"] else None
        req = {"token": info["token"], "argv": argv, "cwd": os.getcwd(), "stdin": stdin}
        with socket.create_connection((info["host"], int(info["port"])), timeout=30) as s:
            s.settimeout(None)
            s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(1 << 16)
                if not chunk:
                    break
                buf += chunk
        reply = json.loads(buf.decode("utf-8"))
    except (OSError, ValueError, KeyError) as e:
        print(f"错误：会话在隔离里，aipm 命令要经引擎的代理执行，现在连不上（{e}）。", file=sys.stderr)
        return 2
    sys.stdout.write(reply.get("stdout") or "")
    sys.stderr.write(reply.get("stderr") or "")
    code = reply.get("code")
    return code if isinstance(code, int) else 2

