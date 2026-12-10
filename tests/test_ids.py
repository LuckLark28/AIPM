"""编号不撞（审查报告 A6，02-engine.md 25.4，不变量 4）。两个克隆加一个裸仓库，模拟共用一个远端的两台机器。

“同时建”的模拟：B 的命令开始时不拉取（monkeypatch 掉 state.pull 和 remote.start），B 的本地状态里看不到 A 刚建的，
和两台机器在同一时刻各自算编号一样。没有占用编号的机制时，两边都会得到 CHG-0001，各自往下做，推送时才撞上。
"""
from __future__ import annotations

import os
import subprocess

import pytest
import yaml

from aipm import ids, remote, state
from aipm.repo import Project
from test_develop import git
from test_remote import assert_never_forced, machine_a, machine_b, pushes, unreachable  # noqa: F401


def no_pull(monkeypatch) -> None:
    """这条命令开始时不和远端同步：本地看不到别处刚建的东西（两台机器同时在算编号）。"""
    monkeypatch.setattr(state, "pull", lambda project: None)
    monkeypatch.setattr(remote, "start", lambda project: [])


def ingest(ws, summary: str) -> str:
    code, out = ws.run("signal", "ingest", "--type", "feedback", "--summary", summary, "--source", "客服", "--json")
    assert code in (0, 4), out  # 4：记下了，没推上去（断网时）
    return yaml.safe_load(out[out.index("{"):out.rindex("}") + 1])["id"]


@pytest.fixture
def two(tmp_path, monkeypatch, capsys):
    a, bare = machine_a(tmp_path, monkeypatch, capsys)
    b = machine_b(tmp_path, bare, monkeypatch, capsys)
    monkeypatch.chdir(b.root)
    assert b.run("status")[0] == 0  # B 建好自己的状态目录
    return a, b, bare


def at(ws, monkeypatch):
    monkeypatch.chdir(ws.root)
    return ws


def test_two_machines_creating_changes_at_the_same_time_get_different_numbers(two, monkeypatch, pushes):
    a, b, bare = two
    assert at(a, monkeypatch).run("new", "--title", "A 的需求", "--by", "alice")[0] == 0
    with monkeypatch.context() as m:
        no_pull(m)
        code, out = at(b, monkeypatch).run("new", "--title", "B 的需求", "--by", "alice")
    assert code == 0, out
    assert "CHG-0002" in out  # A 已经在远端占了 CHG-0001
    # 两边都推上去了，没有撞（状态分支的变基没有冲突，变更分支各是各的）
    assert git(bare, "rev-parse", "--verify", "chg/CHG-0001") and git(bare, "rev-parse", "--verify", "chg/CHG-0002")
    assert at(a, monkeypatch).run("status", "--all")[0] == 0
    titles = {cid: yaml.safe_load((a.state / "changes" / cid / "status.yaml").read_text(encoding="utf-8"))["title"]
              for cid in ("CHG-0001", "CHG-0002")}
    assert titles == {"CHG-0001": "A 的需求", "CHG-0002": "B 的需求"}
    # 远端记着谁占了哪个号
    claims = git(bare, "for-each-ref", "--format=%(refname)", "refs/aipm/ids/")
    assert "refs/aipm/ids/CHG-0001" in claims and "refs/aipm/ids/CHG-0002" in claims
    assert_never_forced(pushes)


def test_signals_and_candidates_too(two, monkeypatch):
    a, b, bare = two
    sa = ingest(at(a, monkeypatch), "A 收到的反馈")
    with monkeypatch.context() as m:
        no_pull(m)
        sb = ingest(at(b, monkeypatch), "B 收到的反馈")
    assert (sa, sb) == ("SIG-0001", "SIG-0002")
    code, out = at(a, monkeypatch).run("candidate", "new", "--title", "A 的候选", "--signal", sa, "--problem", "p", "--proposal", "q",
                                       "--lane", "minor", "--users-affected", "few", "--severity", "low", "--confidence", "low", "--json")
    assert code == 0, out
    with monkeypatch.context() as m:
        no_pull(m)
        code, out = at(b, monkeypatch).run("candidate", "new", "--title", "B 的候选", "--signal", sb, "--problem", "p",
                                           "--proposal", "q", "--lane", "minor", "--users-affected", "few", "--severity", "low",
                                           "--confidence", "low", "--json")
    assert code == 0 and yaml.safe_load(out[out.index("{"):out.rindex("}") + 1])["id"] == "CAND-0002", out
    assert at(a, monkeypatch).run("status")[0] in (0, 2)  # 拉取
    assert sorted(p.name for p in (a.state / "signals").glob("SIG-*.yaml")) == ["SIG-0001.yaml", "SIG-0002.yaml"]
    assert sorted(p.name for p in (a.state / "candidates").glob("CAND-*.yaml")) == ["CAND-0001.yaml", "CAND-0002.yaml"]


def test_numbers_from_before_are_kept_and_new_ones_continue_after_them(tmp_path, monkeypatch, capsys):
    """已有的编号保持有效：接远端之前建的 CHG-0001、CHG-0002 不改，新的从 CHG-0003 起。"""
    from conftest import Workspace
    from test_forge import connect
    from aipm import cli
    root = tmp_path / "p"
    root.mkdir()
    monkeypatch.chdir(root)
    git(root, "init", "-q", "-b", "main")
    assert cli.main(["init"]) == 0
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    ws = Workspace(root, capsys)
    assert ws.run("new", "--title", "一", "--by", "alice")[0] == 0 and ws.run("new", "--title", "二", "--by", "alice")[0] == 0
    connect(ws, tmp_path, monkeypatch, forge_on=False)
    code, out = ws.run("new", "--title", "三", "--by", "alice")
    assert code == 0 and "CHG-0003" in out, out
    assert sorted(p.name for p in (ws.state / "changes").iterdir()) == ["CHG-0001", "CHG-0002", "CHG-0003"]


def test_offline_numbers_come_from_the_reserve_then_from_this_machines_own_range(two, monkeypatch):
    a, b, bare = two
    at(a, monkeypatch)
    project = Project(a.root)
    remote.reset()
    assert ids.top_up(project, ("SIG",))  # 能连远端时预先占好两个
    reserved = sorted(__import__("json").loads((a.root / ".aipm" / "ids" / "reserve.json").read_text())["SIG"])
    assert reserved == [1, 2]
    url = git(a.root, "remote", "get-url", "origin")
    git(a.root, "remote", "set-url", "origin", str(a.root.parent / "gone.git"))  # 连不上
    first, second, third = (ingest(a, f"断网时的反馈 {n}") for n in range(3))
    assert (first, second) == ("SIG-0001", "SIG-0002")  # 预先占好的
    code = ids.host_code(project)
    assert third == f"SIG-{ids.LOCAL_BASE + code * 10 ** 4 + 1}"  # 用完了：本机号段，不连远端也不会和别处相同
    # 网络恢复：推送之前先在远端补占本机号段里的号，然后推
    git(a.root, "remote", "set-url", "origin", url)
    code_, out = a.run("status")
    assert code_ == 0, out
    assert git(bare, "rev-parse", "--verify", f"refs/aipm/ids/{third}")
    assert third in git(bare, "ls-tree", "--name-only", "aipm-state", "signals/")


def test_agent_sessions_do_not_touch_the_network_for_numbers(two, monkeypatch):
    """会话不碰网络：要编号时用本机预先占好的，没有就用本机号段，由调度器推送之前补占。"""
    a, b, bare = two
    at(a, monkeypatch)
    seen = []
    real = subprocess.run

    def run(argv, *x, **k):
        if isinstance(argv, list) and argv and os.path.basename(argv[0]) == "git" and ("ls-remote" in argv or "push" in argv):
            seen.append(argv)
        return real(argv, *x, **k)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("AIPM_ROLE", "triager")
    project = Project(a.root)
    got = ids.allocate(project, "SIG", [])
    assert seen == [] and ids.number(got) >= ids.LOCAL_BASE


def test_a_clash_in_this_machines_range_stops_pushing_and_is_handed_over(two, monkeypatch):
    """两台机器的本机代号撞了（概率约百万分之一，这里强制成一样）、又都在断网时建了信号：后补占的一方发现撞了，
    什么都不推，退出码 4，说明要人处理。"""
    a, b, bare = two
    monkeypatch.setenv("AIPM_HOST_CODE", "123456")
    for ws in (a, b):
        at(ws, monkeypatch)
        url = git(ws.root, "remote", "get-url", "origin")
        git(ws.root, "remote", "set-url", "origin", str(ws.root.parent / "gone.git"))
        sig = ingest(ws, f"{ws.root.name} 断网时的反馈")
        assert sig == f"SIG-{ids.LOCAL_BASE + 123456 * 10 ** 4 + 1}"
        git(ws.root, "remote", "set-url", "origin", url)
    assert at(a, monkeypatch).run("status")[0] == 0  # A 先补占、推上去
    pushed = git(bare, "rev-parse", "aipm-state")
    code, out = at(b, monkeypatch).run("status")
    assert code == 4 and "撞了" in out and "没有推送任何东西" in out, (code, out)
    assert git(bare, "rev-parse", "aipm-state") == pushed  # B 什么都没推


def test_without_a_remote_numbers_are_local_and_no_network_is_touched(tmp_path, monkeypatch, capsys):
    from aipm import cli
    from conftest import Workspace
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q", "-b", "main")
    assert cli.main(["init"]) == 0
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    seen = []
    real = subprocess.run

    def run(argv, *x, **k):
        if isinstance(argv, list) and argv and os.path.basename(argv[0]) == "git" and ("ls-remote" in argv or "push" in argv or "fetch" in argv):
            seen.append(argv)
        return real(argv, *x, **k)
    monkeypatch.setattr(subprocess, "run", run)
    ws = Workspace(tmp_path, capsys)
    code, out = ws.run("new", "--title", "一", "--by", "alice")
    assert code == 0 and "CHG-0001" in out and seen == []
    assert not (tmp_path / ".aipm" / "ids").exists()
