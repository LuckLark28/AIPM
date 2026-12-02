"""只追加的记录的归档（第 25.5 节）。

流转记录（状态分支的 agents/events.jsonl）、健康探测和事故的记录（health/probes.jsonl、health/incidents.jsonl）
一直增长；本机的用时记录（.aipm/timings.jsonl）也是。aipm archive 把某个时间之前的那一段（文件开头连续的若干行）
原样搬进一个只增不改的分段文件，再从原文件里去掉：

  状态分支的 archive/<名字>/<序号>.jsonl（序号从 000001 起）；用时记录在本机的 .aipm/archive/timings/。

- 不丢东西：分段的内容就是去掉的那几行的原字节。读的一方（aipm history、health report、stats……）按序号读完各分段再读原文件，
  看到的和归档之前一样。中断在“分段写好了、原文件还没去掉”之间时，原文件仍以最后一个分段的内容开头，读的时候跳过这一段，不会读到两遍。
- 不破坏核对：aipm verify 的只追加核对把“从开头去掉若干行，而且去掉的正是按顺序下一个分段的内容”认作归档；
  分段文件只能新增、不能改或删（对照状态分支的 git 历史）。跨过归档的边界改了、删了、截断了的，照样核对得出来（history.py）。
- 归档是引擎的命令：角色会话不能运行（cli 拒绝；Bash 守卫的 agent 命令清单里没有它），会话写不了状态目录。
"""
from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path

from .repo import Project, count_write

# 名字 → 相对状态目录的路径（timings 相对主检出，不在状态分支上）
STATE_FILES = {"events": "agents/events.jsonl", "probes": "health/probes.jsonl", "incidents": "health/incidents.jsonl"}
LOCAL_FILES = {"timings": ".aipm/timings.jsonl"}
DIR = "archive"
TIME_KEY = {"events": "at", "probes": "at", "incidents": "detected_at", "timings": "at"}  # 按哪个时间决定归不归档


def _seg_dir(project: Project, name: str) -> Path:
    if name in LOCAL_FILES:
        return project.root / ".aipm" / DIR / name
    return project.state_root / DIR / name


def _live(project: Project, name: str) -> Path:
    return project.root / LOCAL_FILES[name] if name in LOCAL_FILES else project.state_root / STATE_FILES[name]


def name_of(rel: str) -> str | None:
    return next((n for n, r in STATE_FILES.items() if r == rel), None)


def segments(project: Project, name: str) -> list[Path]:
    d = _seg_dir(project, name)
    return sorted(p for p in d.glob("*.jsonl") if p.stem.isdigit()) if d.is_dir() else []


def _rows(data: bytes) -> list[dict]:
    rows = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue  # 另一个进程正在追加的那一行
    return rows


def live_bytes(project: Project, name: str) -> bytes:
    """原文件里还没归档的部分。归档中断在“分段写好了、原文件还没去掉”时，原文件仍以最后一个分段开头：跳过它。"""
    path = _live(project, name)
    data = path.read_bytes() if path.is_file() else b""
    segs = segments(project, name)
    if segs:
        last = segs[-1].read_bytes()
        if last and data.startswith(last):
            data = data[len(last):]
    return data


def read(project: Project, name: str) -> list[dict]:
    """全部记录：各分段按序号，加上原文件。"""
    rows = []
    for seg in segments(project, name):
        rows += _rows(seg.read_bytes())
    return rows + _rows(live_bytes(project, name))


@contextmanager
def _file_lock(path: Path):
    """和追加的一方用同一把锁：history.append 对原文件加排他锁（并在拿到锁之后核对还是同一个文件）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _cut(data: bytes, before: str, key: str = "at") -> int:
    """开头连续的、时间早于 before 的完整行一共多少字节。遇到不早于 before 的、读不懂的、没写完的行就停（只搬开头的一段，顺序不变）。"""
    pos = 0
    while True:
        end = data.find(b"\n", pos)
        if end < 0:
            return pos
        try:
            at = json.loads(data[pos:end]).get(key)
        except (ValueError, AttributeError):
            return pos
        if not isinstance(at, str) or at >= before:
            return pos
        pos = end + 1


def archive_file(project: Project, name: str, before: str) -> dict | None:
    """把一个文件开头早于 before 的部分搬进下一个分段。返回 {name, segment, lines, first_at, last_at}，没有可搬的返回 None。
    调用方拿着状态分支的提交锁（state._locked），这里再拿和追加的一方同一把文件锁：搬的时候没有人在追加，搬完和提交之间也不会有人提交。"""
    from . import maintain  # 避免循环导入

    live = _live(project, name)
    if not live.is_file():
        return None
    guard = maintain.project_lock(project) if name in ("probes", "incidents") else _nothing()  # 探测和事故记录在 project_lock 里追加
    with guard, _file_lock(live):
        data = live_bytes(project, name)
        size = _cut(data, before, TIME_KEY[name])
        if size == 0:
            return None
        head, rest = data[:size], data[size:]
        segs = segments(project, name)
        number = int(segs[-1].stem) + 1 if segs else 1
        seg = _seg_dir(project, name) / f"{number:06d}.jsonl"
        seg.parent.mkdir(parents=True, exist_ok=True)
        tmp = seg.with_name(f".{seg.name}.{os.getpid()}.tmp")
        tmp.write_bytes(head)
        os.replace(tmp, seg)  # 先有分段（原文件这时仍以它开头，读的时候跳过）……
        new = live.with_name(f".{live.name}.{os.getpid()}.tmp")
        new.write_bytes(rest)
        os.replace(new, live)  # ……再换掉原文件。追加的一方拿到锁之后会核对还是不是同一个文件
        count_write()
    rows = _rows(head)
    return {"name": name, "segment": str(seg.relative_to(project.root)), "lines": len(rows),
            "first_at": rows[0].get("at") if rows else None, "last_at": rows[-1].get("at") if rows else None}


@contextmanager
def _nothing():
    yield


def run(project: Project, before: str) -> list[dict]:
    """归档全部只追加的记录里早于 before 的部分。在状态分支的提交锁里做完并提交一次：
    “加了分段、去掉了开头”在同一个提交里，aipm verify 据此认出这是归档。"""
    from . import history, state  # 避免循环导入

    done = []
    with state.locked(project):
        for name in STATE_FILES:
            found = archive_file(project, name, before)
            if found:
                done.append(found)
        if done:
            history.record(project, "archived", why=f"归档 {before} 之前的记录", before=before,
                           files=[{k: v for k, v in d.items()} for d in done])
            state.commit_now(project, "aipm archive：" + "，".join(f"{d['name']} {d['lines']} 行 → {d['segment']}" for d in done))
    for name in LOCAL_FILES:
        found = archive_file(project, name, before)
        if found:
            done.append(found)
    return done
