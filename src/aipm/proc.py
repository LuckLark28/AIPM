"""引擎启动外部命令的唯一入口：agent 会话、测试、发布、回滚、探测、取数、钩子命令。

每个命令放进自己的进程组（新会话）。超时时结束整个进程组和它派生出来的进程：先 SIGTERM，等一会儿再 SIGKILL，
并确认没有留下进程。只结束外层的 shell 不够：真正干活的 agent 或测试进程会接着改工作区，而引擎已经往下走了。

输出写进临时文件而不是管道：命令留在后台的子进程如果还拿着管道，读管道的一方要等到它退出才返回。
规则见 docs/design/02-engine.md 第 14 节。
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

GRACE_SECONDS = 5  # SIGTERM 之后等这么久，还在的进程 SIGKILL


def run(command: str | list[str], *, cwd=None, env=None, timeout: float | None = None, shell: bool = True,
        reap: bool = True, input: str | None = None) -> subprocess.CompletedProcess:
    """运行一个命令，返回 CompletedProcess（文本输出）。超时时结束整个进程组后抛 TimeoutExpired（带已有的输出）。
    标准输入是空的：引擎启动的命令不该读到调度器所在终端的输入。input 给了时标准输入是这段内容（代理转交 hook 的输入）。

    reap：命令正常结束后，把它留在进程组里的后台进程也结束掉。发布和告警这类命令可能有意启动长期运行的服务，传 False。"""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as given:
        if input is not None:
            given.write(input.encode("utf-8"))
            given.seek(0)
        p = subprocess.Popen(command, shell=shell, cwd=cwd, env=env, stdin=given if input is not None else subprocess.DEVNULL,
                             stdout=out, stderr=err, start_new_session=True)
        try:
            code = p.wait(timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            stop(p)
            code, timed_out = None, True
        if reap and not timed_out:
            stop(p)
        stdout, stderr = _read(out), _read(err)
    if timed_out:
        raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(command, code, stdout, stderr)


def _read(f) -> str:
    f.seek(0)
    return f.read().decode("utf-8", errors="replace")


def stream(command: str, *, cwd=None, env=None, timeout: float | None = None, on_line=None, should_stop=None,
           poll: float = 0.05) -> dict:
    """运行一个命令，边运行边把标准输出的每一行交给 on_line(行)（讨论会话：输出一段到一段，02-engine.md 第 30 节）。
    和 run 一样：命令在自己的进程组里，标准输入是空的，输出写进临时文件（后台子进程拿着管道时读的一方不会被卡住），
    超时或 should_stop() 为真时结束整个进程组，正常结束后也收拾掉留下的后台进程。

    返回 {"exit": 退出码（超时或被叫停时 None）, "timed_out", "stopped", "stdout", "stderr"}。"""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        p = subprocess.Popen(command, shell=True, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                             start_new_session=True)
        offset, pending, chunks = 0, b"", []
        deadline = time.time() + timeout if timeout else None
        timed_out = stopped = False

        def drain(final: bool) -> None:
            nonlocal offset, pending
            while True:
                data = os.pread(out.fileno(), 65536, offset)
                if not data:
                    break
                offset += len(data)
                chunks.append(data)
                pending += data
            *lines, pending = pending.split(b"\n")
            if final and pending:
                lines.append(pending)
                pending = b""
            for raw in lines:
                if on_line is not None:
                    on_line(raw.decode("utf-8", errors="replace"))

        while True:
            code = p.poll()
            drain(False)
            if code is not None:
                break
            if deadline is not None and time.time() > deadline:
                timed_out = True
                break
            if should_stop is not None and should_stop():
                stopped = True
                break
            time.sleep(poll)
        stop(p)  # 超时、被叫停：结束整个进程组；正常结束：收拾留下的后台进程
        drain(True)
        stdout = b"".join(chunks).decode("utf-8", errors="replace")
        stderr = _read(err)
    return {"exit": None if (timed_out or stopped) else p.returncode, "timed_out": timed_out, "stopped": stopped,
            "stdout": stdout, "stderr": stderr}


def _children(pid: int) -> list[int]:
    """pid 的直接子进程。不用 ps：沙箱里常常不让运行它。macOS 用 libproc，Linux 读 /proc，都不行时才用 ps。"""
    if sys.platform == "darwin":
        try:
            lib = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
            buf = (ctypes.c_int * 4096)()
            n = lib.proc_listchildpids(pid, buf, ctypes.sizeof(buf))
            return [x for x in buf[:max(n, 0)] if x > 0]
        except (OSError, AttributeError):
            pass
    if os.path.isdir("/proc/self"):
        out = []
        for entry in os.listdir("/proc"):
            try:
                stat = Path(f"/proc/{entry}/stat").read_text() if entry.isdigit() else ""
            except OSError:
                continue
            if stat and int(stat.rsplit(")", 1)[1].split()[1]) == pid:
                out.append(int(entry))
        return out
    try:
        listed = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [int(a) for a, b in (line.split() for line in listed.splitlines() if len(line.split()) == 2) if b == str(pid)]


def _tree(root: int) -> set[int]:
    """root 的全部后代（包括已经换到别的进程组里的）。要在结束之前取：父进程一死，孤儿就认不出是谁的了。"""
    found, todo = set(), [root]
    while todo:
        for child in _children(todo.pop()):
            if child not in found:
                found.add(child)
                todo.append(child)
    return found


def _signal(pgid: int, pids: set[int], sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    for pid in pids:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


def _alive(pgid: int, pids: set[int]) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        pass
    for pid in pids:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            continue
        if not _zombie(pid):
            return True
    return False


def _zombie(pid: int) -> bool:
    """已经结束、只等父进程收尸的进程不算还活着。拿不准时按活着算。"""
    try:
        if os.path.isdir("/proc/self"):
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10).stdout.strip()
        return not state or state.startswith("Z")
    except (OSError, subprocess.TimeoutExpired, IndexError):
        return False


def stop(p: subprocess.Popen) -> bool:
    """结束 p 所在的进程组和 p 的全部后代。先礼后兵。返回是否确认已全部结束。"""
    pgid = p.pid  # start_new_session：进程组号就是它自己的进程号
    pids = _tree(p.pid) if p.poll() is None else set()
    if not _alive(pgid, pids) and p.poll() is not None:
        return True
    _signal(pgid, pids, signal.SIGTERM)
    deadline = time.time() + GRACE_SECONDS
    while time.time() < deadline:
        if p.poll() is not None and not _alive(pgid, pids):
            return True
        time.sleep(0.05)
    pids |= _tree(p.pid) if p.poll() is None else set()
    _signal(pgid, pids, signal.SIGKILL)
    try:
        p.wait(timeout=GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    deadline = time.time() + GRACE_SECONDS
    while time.time() < deadline:
        if not _alive(pgid, pids):
            return True
        time.sleep(0.05)
    return False
