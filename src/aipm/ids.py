"""变更、信号、候选的编号不撞（审查报告 A6）。规则见 docs/design/02-engine.md 25.4。

没有配置远端（state.remote、remote.name 都空）：本地最大值加一，和以前完全一样。

配置了远端：编号在远端“占住”之后才用。占用是往远端推一个引用 refs/aipm/ids/<编号>（指向一个只属于这一次占用的提交），
不强推：远端已经有这个引用（别处先占了）时推送被拒绝，就取回别处占过的、换下一个号再占。推送是原子的（git push --atomic），
两台机器同时要同一个号，只有一台推得上去。所以：
- 人、CI、定时任务的命令（能连远端）：分配时就不会相同。已有的编号（占用之前就有的）照样有效，新号从本地和远端已用过的最大值往后排。
- 连不上远端的时候（网络断了、agent 会话不碰网络）：先用本机预先占好的号（.aipm/ids/reserve.json；健康探测、调度器在能连远端时
  补到 ids.reserve 个）；没有了就用“本机的号段”里的号：9 + 六位本机代号 + 四位序号（例如 SIG-91234560001），
  本机代号从主机名、网卡地址和项目路径算出来，不同机器、同一台机器上的不同克隆各不相同，所以不用连远端也不会和别处相同。
  这些号在推送任何东西之前（命令结束时、调度器每一轮推送之前）补占一次；万一补占时发现别处已经占了同一个号
  （本机代号撞了，概率约百万分之一），不推送，交给人（NotPushed，说明是哪个号）。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import socket
import uuid
from contextlib import contextmanager
from pathlib import Path

from .repo import AipmError, Project, git_run, now

PREFIXES = ("CHG", "SIG", "CAND")
_NUM = re.compile(r"^(?:CHG|SIG|CAND)-(\d+)$")
LOCAL_BASE = 9 * 10 ** 10   # 本机号段的起点：9 后面跟六位本机代号、四位序号
CLAIM_ATTEMPTS = 5
REF = "refs/aipm/ids"


def number(item: str) -> int | None:
    m = _NUM.match(item)
    return int(m.group(1)) if m else None


def fmt(prefix: str, n: int) -> str:
    return f"{prefix}-{n:04d}"


def remote_name(project: Project) -> str:
    """占用编号用哪个远端：状态分支的远端（编号是状态的一部分），没有时用代码的远端。都没有：不占用。"""
    if not project.uses_git:
        return ""
    from . import remote, state  # 避免循环导入
    try:
        return state.settings(project)[1] or remote.settings(project)["name"]
    except AipmError:
        return ""


def _sequential(nums: list[int]) -> int:
    """顺序号段里下一个号（本机号段里的号不参与）。"""
    seq = [n for n in nums if n < LOCAL_BASE]
    return max(seq) + 1 if seq else 1


def allocate(project: Project, prefix: str, used: list[str]) -> str:
    """下一个编号。used：本地已经用掉的（状态里有的、分支上有的、预先占住还没写的）。"""
    nums = [n for n in (number(u) for u in used) if n is not None]
    name = remote_name(project)
    if not name:
        return fmt(prefix, _sequential(nums))  # 没有远端：和以前一样
    if _networked(name):
        got = claim(project, prefix, name, nums, 1)
        if got:
            return fmt(prefix, got[0])
    taken = _take_reserved(project, prefix, set(nums))
    if taken is not None:
        return fmt(prefix, taken)
    n = _local_number(project, prefix, nums)
    _remember_unclaimed(project, fmt(prefix, n))
    return fmt(prefix, n)


def _networked(name: str) -> bool:
    from . import remote  # 避免循环导入
    return not os.environ.get("AIPM_ROLE") and not remote.is_down(name)


# ---------- 在远端占住 ----------

def _claimed(project: Project, prefix: str, name: str) -> list[int] | None:
    """远端已经占过的号。连不上返回 None。"""
    from . import remote  # 避免循环导入
    r = remote._net(project, "ls-remote", name, f"{REF}/{prefix}-*", name=name)
    if isinstance(r, str) or r.returncode != 0:
        remote.mark_down(name)
        return None
    found = []
    for line in r.stdout.splitlines():
        ref = line.split("\t", 1)[-1].strip()
        n = number(ref.rsplit("/", 1)[-1])
        if n is not None:
            found.append(n)
    return found


def _token(project: Project, label: str) -> str:
    """一个只属于这一次占用的提交（空的树，说明里写着谁、什么时候、一个随机数）。"""
    tree = git_run(project.root, "mktree", input="").stdout.strip()
    message = f"aipm 占用编号 {label}\n\n{socket.gethostname()[:60]} pid {os.getpid()} {now()} {uuid.uuid4().hex}"
    r = git_run(project.root, "-c", "user.name=aipm", "-c", "user.email=aipm@localhost", "-c", "commit.gpgsign=false",
                "commit-tree", tree, "-m", message)
    if r.returncode != 0:
        raise AipmError(f"占用编号时建不了提交：{r.stderr.strip()}")
    return r.stdout.strip()


def claim(project: Project, prefix: str, name: str, nums: list[int], count: int,
          exact: list[int] | None = None) -> list[int] | None:
    """在远端占住 count 个号（从本地和远端用过的最大值往后），或者占住 exact 里这几个号。返回占到的号；连不上返回 None。
    exact 被别处占了时抛 AipmError（本机号段撞了，见 settle）。"""
    from . import remote  # 避免循环导入
    for _ in range(CLAIM_ATTEMPTS):
        claimed = _claimed(project, prefix, name)
        if claimed is None:
            return None
        if exact is not None:
            clash = sorted(set(exact) & set(claimed))
            if clash:
                raise AipmError(f"编号 {'、'.join(fmt(prefix, n) for n in clash)} 已经被别处占用")
            wanted = list(exact)
        else:
            start = _sequential(nums + claimed + _reserved_numbers(project, prefix))
            wanted = list(range(start, start + count))
        specs = [(_token(project, fmt(prefix, n)), f"{REF}/{fmt(prefix, n)}") for n in wanted]
        r = remote._push(project, specs[0][0], specs[0][1], *specs[1:], name=name, atomic=True)
        if isinstance(r, str):
            return None
        if r.returncode == 0:
            return wanted
        # 被拒绝：别处刚占了其中的号。取回别处占过的，换号再来（exact 的下一圈会报撞了）
    return None


# ---------- 本机预先占好的号 ----------

def _reserve_path(project: Project) -> Path:
    return project.root / ".aipm" / "ids" / "reserve.json"


@contextmanager
def _reserve(project: Project):
    path = _reserve_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / "reserve.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        yield data
        tmp = path.with_name(f".reserve.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)


def _reserved_numbers(project: Project, prefix: str) -> list[int]:
    path = _reserve_path(project)
    if not path.is_file():
        return []
    try:
        return list(json.loads(path.read_text(encoding="utf-8")).get(prefix) or [])
    except ValueError:
        return []


def _take_reserved(project: Project, prefix: str, used: set[int]) -> int | None:
    with _reserve(project) as data:
        pool = sorted(n for n in data.get(prefix) or [] if n not in used)
        if not pool:
            data[prefix] = []
            return None
        data[prefix] = pool[1:]
        return pool[0]


def used(project: Project, prefix: str) -> list[str]:
    """本地已经用掉的编号。"""
    if prefix == "CHG":
        return project.used_change_ids()
    from . import maintain  # 避免循环导入
    return maintain.used_ids(project, prefix)


def top_up(project: Project, prefixes: tuple[str, ...]) -> list[str]:
    """能连远端时，把本机预先占好的号补到 ids.reserve 个（默认 2；0 表示不预先占）。连不上就算了。返回说明。"""
    name = remote_name(project)
    want = int((project.config.get("ids") or {}).get("reserve", 2) or 0)
    if not name or want <= 0 or not _networked(name):
        return []
    notes = []
    for prefix in prefixes:
        have = _reserved_numbers(project, prefix)
        if len(have) >= want:
            continue
        nums = [n for n in (number(u) for u in used(project, prefix)) if n is not None]
        got = claim(project, prefix, name, nums + have, want - len(have))
        if got is None:
            break
        with _reserve(project) as data:
            data[prefix] = sorted(set(data.get(prefix) or []) | set(got))
        notes.append(f"预先占住了编号 {'、'.join(fmt(prefix, n) for n in got)}（连不上远端时用）")
    return notes


# ---------- 本机号段 ----------

def host_code(project: Project) -> int:
    """本机代号（六位）：主机名、网卡地址、项目路径。不同机器、同一台机器上的不同克隆各不相同。AIPM_HOST_CODE 可以指定。"""
    forced = os.environ.get("AIPM_HOST_CODE")
    if forced and forced.isdigit():
        return int(forced) % 10 ** 6
    seed = f"{socket.gethostname()}|{uuid.getnode()}|{project.root.resolve()}"
    return int(hashlib.sha256(seed.encode()).hexdigest(), 16) % 10 ** 6


def _local_number(project: Project, prefix: str, nums: list[int]) -> int:
    base = LOCAL_BASE + host_code(project) * 10 ** 4
    mine = [n for n in nums if base <= n < base + 10 ** 4]
    return (max(mine) + 1) if mine else base + 1


def _unclaimed_path(project: Project) -> Path:
    return project.root / ".aipm" / "ids" / "unclaimed.json"


def _remember_unclaimed(project: Project, item: str) -> None:
    with _reserve(project) as data:  # 同一把锁
        data.setdefault("unclaimed", [])
        if item not in data["unclaimed"]:
            data["unclaimed"].append(item)


def settle(project: Project) -> str | None:
    """推送任何东西之前：本机号段里分配了、还没在远端占住的号，补占一次。补占不了（连不上）就留到下一次（这次也推不上去）。
    别处已经占了同一个号（本机代号撞了）：返回说明，调用方不推送，交给人。"""
    name = remote_name(project)
    path = _reserve_path(project)
    if not name or not path.is_file() or not _networked(name):
        return None
    pending = list(json.loads(path.read_text(encoding="utf-8")).get("unclaimed") or [])
    if not pending:
        return None
    by_prefix: dict[str, list[int]] = {}
    for item in pending:
        n = number(item)
        if n is not None:
            by_prefix.setdefault(item.split("-", 1)[0], []).append(n)
    for prefix, nums in by_prefix.items():
        try:
            got = claim(project, prefix, name, [], len(nums), exact=nums)
        except AipmError as e:
            return (f"本机分配的编号和别处撞了：{e}。引擎没有推送任何东西（状态和分支都留在本机），需要人处理："
                    "把本机这几个对象改用新的编号，或确认别处那个可以作废")
        if got is None:
            return None
        with _reserve(project) as data:
            data["unclaimed"] = [x for x in data.get("unclaimed") or [] if not (x.startswith(prefix + "-") and number(x) in got)]
    return None
