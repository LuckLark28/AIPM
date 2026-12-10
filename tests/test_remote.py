"""变更分支和主干的远端同步（审查报告 A4；02-engine.md 第 21 节）。远端是临时目录里的裸仓库。不变量（编号同第 21.7 节）：

3. 绝不强推，不覆盖别人的提交：引擎只推状态分支、变更分支、主干（发布成功时、只能快进）；被拒绝时取回重新判断，合不上就停下交给人。
   源码里每一处 push 逐个归类，没有 --force、-f、+ 开头的引用规格；实际运行时抓到的每一条推送也一样。
4. 线上恢复不依赖代码托管平台：远端连不上时，探测、事故判定、回滚、事故记录照常在本机完成并提交，命令说明“没推上去”，之后补推；
   远端操作有超时、不等凭据输入。
5. 两台机器：A 上推进到一半的变更，B 从远端的分支接着做；A、B 同时推进同一个变更时，后推的一方停下交给人，谁的提交都不丢。
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from aipm import cli, remote, repo, state
from aipm.repo import Project
from conftest import Workspace
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_forge import connect
from test_health import PROBE, break_production
from test_release import log

SRC = Path(__file__).resolve().parents[1] / "src" / "aipm"
FORCE = re.compile(r"(^|\s)(--force\S*|-f|--mirror|--delete|-d)(\s|$)")


# ---------- 不变量 3：每一处 push 都归了类，没有强推 ----------

# 引擎里每一处推送：推什么。新增一处不在这里，测试就失败
PUSHES = {("state", "publish"): "状态分支 aipm-state", ("remote", "_push"): "变更分支 chg/<id>、主干（发布成功之后，只推被发布的提交）"}


def push_sites() -> dict[tuple[str, str], list[ast.Call]]:
    found: dict[tuple[str, str], list[ast.Call]] = {}
    for path in sorted(SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            for call in (c for c in ast.walk(fn) if isinstance(c, ast.Call)):
                if any(isinstance(a, ast.Constant) and a.value == "push" for a in call.args):
                    found.setdefault((path.stem, fn.name), []).append(call)
    return found


def test_every_push_in_the_engine_is_classified_and_never_forced():
    found = push_sites()
    assert set(found) == set(PUSHES), f"推送的地方和归类表对不上：{sorted(found)}"
    for site, calls in found.items():
        for call in calls:
            for a in call.args:
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    assert not FORCE.search(f" {a.value} "), (site, a.value)
                    assert not a.value.startswith("+"), (site, a.value)
                if isinstance(a, ast.JoinedStr):  # f-string 的引用规格：不以 + 开头
                    first = a.values[0] if a.values else None
                    assert not (isinstance(first, ast.Constant) and str(first.value).startswith("+")), site
    with pytest.raises(ValueError):
        remote._refspec("+refs/heads/main", "refs/heads/main")


@pytest.fixture
def pushes(monkeypatch):
    """实际运行时引擎发出的每一条 git 推送和取回：命令行和真正传下去的环境变量（在 subprocess.run 这一层抓）。"""
    seen: list[tuple[list[str], dict]] = []
    real = subprocess.run

    def run(argv, *a, **kw):
        engine = isinstance(argv, list) and argv and os.path.basename(argv[0]) == "git" and "user.name=t" not in argv  # 测试自己的 git 带着这个身份
        if engine and ("push" in argv or "fetch" in argv):
            seen.append((list(argv), dict(kw.get("env") or {})))
        return real(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    return seen


def assert_never_forced(seen) -> None:
    for argv, env in seen:
        if "push" in argv:
            words = argv[argv.index("push"):]
            assert not any(w.startswith("--force") or w in ("-f", "--mirror", "--delete", "-d") for w in words), argv
            assert not any(w.startswith("+") for w in words[1:]), argv
        assert env.get("GIT_TERMINAL_PROMPT") == "0", argv  # 不等凭据输入
    assert any("push" in argv for argv, _ in seen)


def release_script(ws) -> None:
    """发布脚本照示例项目的做法：在主干检出的地方把主干快进到被确认的提交。"""
    script = ws.work / "scripts" / "release" / "deploy.sh"
    script.write_text('#!/bin/sh\ncd "$AIPM_PROJECT_ROOT" && git merge -q --ff-only "$AIPM_RELEASE_COMMIT" && '
                      'echo deployed >> .aipm/release.log\n', encoding="utf-8")
    ws.commit_all("发布脚本把主干快进到被确认的提交")


@pytest.fixture
def linked(deploying, tmp_path_factory, monkeypatch):
    where = tmp_path_factory.mktemp("remote")
    connect(deploying, where, monkeypatch, forge_on=False)
    return deploying, where / "remote.git"


def test_release_pushes_the_released_commit_to_trunk_fast_forward_only(linked, pushes):
    ws, bare = linked
    release_script(ws)
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    released = git(ws.work, "rev-parse", "HEAD")
    code, out = ws.run("deploy", "run", "--by", "alice")
    assert code == 0 and "主干 main 已推到 origin" in out, out
    assert git(bare, "rev-parse", "main") == released == git(ws.root, "rev-parse", "main")
    assert git(bare, "rev-parse", "aipm-state") == git(ws.state, "rev-parse", "HEAD")
    assert_never_forced(pushes)
    # 人自己在本地主干上的提交（没有发布过）不推
    commit_file(ws.root, "NOTES.md", "人自己的提交")
    assert ws.run("status")[0] == 0
    assert git(bare, "rev-parse", "main") == released


def test_trunk_is_not_forced_over_someone_elses_commit(linked, tmp_path_factory, pushes):
    ws, bare = linked
    release_script(ws)
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    # 发布之前，别处直接往远端主干推了一个提交
    other = tmp_path_factory.mktemp("other") / "c"
    git(other.parent, "clone", "-q", str(bare), str(other))
    commit_file(other, "HOTFIX.md", "别处的提交")
    git(other, "push", "-q", "origin", "main")
    theirs = git(bare, "rev-parse", "main")
    code, out = ws.run("deploy", "run", "--by", "alice")
    assert code == 2 and "不能发布" in out and f"origin 上的主干 main" in out, out  # 发布之前就拦住了：不会盖掉别处的发布
    assert git(bare, "rev-parse", "main") == theirs
    # 本地主干落后、又没法快进（人在主检出里有改动）的时候，同样拦住
    assert_never_forced(pushes)


def test_a_diverged_trunk_is_left_to_a_person(linked, pushes):
    ws, bare = linked
    release_script(ws)
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    project = Project(ws.root)
    # 模拟：发布之后、推送之前，远端主干被别处改写成和本地分叉的样子（引擎不强推，只说明）
    assert ws.run("deploy", "run", "--by", "alice")[0] == 0
    git(bare, "update-ref", "refs/heads/main", git(ws.root, "rev-parse", "main~1"))  # 远端主干被退回到发布之前
    tmp = ws.root.parent / "rewrite"
    git(ws.root.parent, "clone", "-q", str(bare), str(tmp))
    commit_file(tmp, "THEIRS.md", "别处在旧主干上的提交")
    git(tmp, "push", "-q", "origin", "main")
    theirs = git(bare, "rev-parse", "main")
    assert remote.fetch(project) is None  # 命令开始时的取回
    notes = remote.push_trunk(project)
    assert notes and "不强推" in notes[0] and git(bare, "rev-parse", "main") == theirs, notes
    code, out = ws.run("status")  # 走命令也一样：说明，不推
    assert "分叉了" in out and git(bare, "rev-parse", "main") == theirs, out
    assert_never_forced(pushes)


# ---------- 不变量 5：两台机器 ----------

def machine_a(tmp_path, monkeypatch, capsys) -> tuple[Workspace, Path]:
    for var in ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_TASK", "AIPM_HOME", "AIPM_STATE_ROOT"):
        monkeypatch.delenv(var, raising=False)
    a = tmp_path / "a"
    a.mkdir()
    monkeypatch.chdir(a)
    git(a, "init", "-q", "-b", "main")
    assert cli.main(["init"]) == 0
    git(a, "add", "-A")
    git(a, "commit", "-q", "-m", "init")
    ws = Workspace(a, capsys)
    connect(ws, tmp_path, monkeypatch, forge_on=False)
    git(a, "add", "-A")
    git(a, "commit", "-q", "-m", "接上远端")  # 配置随主干共享：B 克隆下来就是同一份
    git(a, "push", "-q", "origin", "main")
    return ws, tmp_path / "remote.git"


def machine_b(tmp_path, bare: Path, monkeypatch, capsys) -> Workspace:
    b = tmp_path / "b"
    git(tmp_path, "clone", "-q", str(bare), str(b))
    monkeypatch.chdir(b)
    return Workspace(b, capsys)


def test_a_change_started_on_one_machine_continues_on_another(tmp_path, monkeypatch, capsys, pushes):
    a, bare = machine_a(tmp_path, monkeypatch, capsys)
    assert a.run("new", "--title", "新手引导", "--by", "alice")[0] == 0
    a.to_plan_filled()
    git(a.work, "add", "-A")
    git(a.work, "commit", "-q", "-m", "A 写的 intent")
    assert a.run("submit")[0] == 0  # 结束时推送变更分支和状态
    tip = git(a.work, "rev-parse", "HEAD")
    assert git(bare, "rev-parse", f"chg/{CHG}") == tip

    b = machine_b(tmp_path, bare, monkeypatch, capsys)
    code, out = b.run("status", "--change", CHG)
    assert code == 0 and "awaiting_approval" in out, out
    assert git(b.work, "rev-parse", "HEAD") == tip  # 工作区从远端的分支重建
    assert b.run("approve", "--change", CHG, "--by", "alice")[0] == 0  # B 接着做
    b.write_body("spec.md", __import__("conftest").SPEC_BODY)
    b.write_trace(acceptance_criteria=__import__("conftest").TRACE_AC)
    git(b.work, "add", "-A")
    git(b.work, "commit", "-q", "-m", "B 写的 spec")
    b.review_pass("spec")  # design 出口的独立审查（审查报告 C2）：记录在状态分支上，随状态推送
    assert b.run("submit", "--change", CHG)[0] == 0
    b_tip = git(b.work, "rev-parse", "HEAD")
    assert git(bare, "rev-parse", f"chg/{CHG}") == b_tip

    # 回到 A：下一条命令让 A 的分支快进到 B 推的，状态也是 B 推进之后的
    monkeypatch.chdir(a.root)
    code, out = a.run("status", "--change", CHG)
    assert code == 0 and "design" in out and git(a.work, "rev-parse", "HEAD") == b_tip, out
    assert_never_forced(pushes)


def test_two_machines_advancing_the_same_change_stop_the_later_one(tmp_path, monkeypatch, capsys, pushes):
    a, bare = machine_a(tmp_path, monkeypatch, capsys)
    assert a.run("new", "--title", "新手引导", "--by", "alice")[0] == 0
    assert a.run("status")[0] == 0
    b = machine_b(tmp_path, bare, monkeypatch, capsys)
    assert b.run("status", "--change", CHG)[0] == 0  # B 有了工作区
    # 两边同时推进：各自在变更分支上提交
    commit_file(b.work, f"changes/{CHG}/b.md", "B 的提交")
    b_commit = git(b.work, "rev-parse", "HEAD")
    monkeypatch.chdir(a.root)
    commit_file(a.work, f"changes/{CHG}/a.md", "A 的提交")
    a_commit = git(a.work, "rev-parse", "HEAD")
    assert a.run("status", "--change", CHG)[0] == 0  # A 先推上去
    assert git(bare, "rev-parse", f"chg/{CHG}") == a_commit
    # B 后推：取回时就发现两边各有对方没有的提交，停下交给人，什么都不动
    monkeypatch.chdir(b.root)
    code, out = b.run("status", "--change", CHG)
    assert "各有对方没有的提交" in out and "已暂停，交给人" in out, out
    s = b.status()
    assert s["state"] == "blocked" and s["paused"]["gate"] == "远端"
    assert git(bare, "rev-parse", f"chg/{CHG}") == a_commit       # A 的提交在远端，没被覆盖
    assert git(b.root, "rev-parse", f"chg/{CHG}") == b_commit       # B 的提交在 B 本地，没被丢掉
    assert git(b.work, "rev-parse", "HEAD") == b_commit
    # 再来一次也不会推：变更已经暂停，不改原因
    code, out = b.run("status", "--change", CHG)
    assert git(bare, "rev-parse", f"chg/{CHG}") == a_commit and b.status()["state"] == "blocked"
    assert_never_forced(pushes)


# ---------- 不变量 4：远端连不上时，线上恢复照常 ----------

def unreachable(ws, seconds: int = 5) -> None:
    """远端变成一个连上去就卡住的地址（ext 协议启动一个睡觉的进程）：只有超时能让它结束。"""
    git(ws.root, "config", "protocol.ext.allow", "always")
    git(ws.root, "remote", "set-url", "origin", f"ext::sleep {seconds}")


def test_rollback_happens_and_is_recorded_while_the_remote_is_down(linked, monkeypatch, pushes):
    ws, bare = linked
    config = ws.root / "aipm.yaml"
    c = yaml.safe_load(config.read_text(encoding="utf-8"))
    c["monitoring"]["health"]["command"] = PROBE
    config.write_text(yaml.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    assert ws.run("deploy", "run", "--by", "alice")[0] == 0
    pushed_state = git(bare, "rev-parse", "aipm-state")
    c = yaml.safe_load(config.read_text(encoding="utf-8"))
    c["remote"]["timeout_seconds"] = 2
    config.write_text(yaml.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")
    url = git(ws.root, "remote", "get-url", "origin")
    unreachable(ws)
    before = len(pushes)
    released = ws.status()["releases"][0]["at"][:10]
    break_production(ws)
    ws.capsys.readouterr()
    clock = time.monotonic()
    cli.main(["health", "check", "--at", f"{released}T23:51:00Z", "--json"])  # 第一次失败：还不算事故
    cli.main(["health", "check", "--at", f"{released}T23:52:00Z", "--json"])
    out = ws.capsys.readouterr()
    took = time.monotonic() - clock
    r = json.loads(out.out[out.out.rindex('{\n  "checks"'):])["checks"][0]
    said = "\n".join(r["notes"])
    # 回滚照常做了、记下了、在本机提交了
    assert f"{CHG} 已回滚" in said and "回滚后服务恢复可用" in said and log(ws)[-1] == "rolled-back", said
    s = ws.status()
    assert s["releases"][-1]["action"] == "rollback" and s["state"] == "blocked"
    assert git(ws.state, "status", "--porcelain") == ""  # 状态在本机提交了
    assert "rollback" in git(ws.state, "show", "HEAD:changes/CHG-0001/status.yaml")
    # 如实说明没推上去；远端操作有超时，不会一直等
    assert "没推上去" in out.err and git(bare, "rev-parse", "aipm-state") == pushed_state, out.err
    # 远端确实卡住了（每条命令等满一次 2 秒的超时），而且一条命令只等一次：状态分支连不上之后，代码分支不再去连
    # （数引擎发出的取回次数，不靠用时的上限：并行跑测试时用时不稳）
    assert took > 3.5, took
    fetches = [argv for argv, _ in pushes[before:] if "fetch" in argv]
    assert len(fetches) == 2, fetches
    # 远端恢复之后，下一条命令把记录补推上去
    git(ws.root, "remote", "set-url", "origin", url)
    assert ws.run("status")[0] == 0
    assert git(bare, "rev-parse", "aipm-state") == git(ws.state, "rev-parse", "HEAD")
    assert "rollback" in git(bare, "show", "aipm-state:changes/CHG-0001/status.yaml")
    assert_never_forced(pushes)


def test_a_dead_remote_does_not_stop_ordinary_commands(linked, monkeypatch):
    ws, bare = linked
    git(ws.root, "remote", "set-url", "origin", str(ws.root.parent / "no-such-remote.git"))
    commit_file(ws.work, f"changes/{CHG}/late.md", "本地的提交")
    code, out = ws.run("submit")
    assert code == 4 and "没推上去" in out, out  # 做完了、没推上去：退出码 4，和“命令出错”（2）分开（第 25.6 节）
    assert ws.status()["state"] == "awaiting_approval"  # 命令本身做完了
    assert "提示：从 origin 取回" in out or "拉取状态分支" in out
    # agent 的命令不推送，也不能把同一个进程里上一条命令“没推上去”的记录算成自己的（测试都在一个进程里跑，会一个连累一个）
    assert ws.run_as("dev", "status")[0] == 0


# ---------- CI 的调度作业没有发布凭据：--no-release ----------

def test_dispatch_without_release_credentials_leaves_policy_releases_to_the_deploy_job(deploying, monkeypatch):
    from aipm import agents
    real = agents.plan

    def plan(project, *a, **k):
        jobs, waiting = real(project, *a, **k)
        return jobs + [agents.Job(f"{CHG}:engine:release", "engine", None, CHG, deploying.work, "按策略发布", action="auto_release")], waiting

    monkeypatch.setattr(agents, "plan", plan)
    monkeypatch.setattr(cli, "_auto_release", lambda *a: (_ for _ in ()).throw(AssertionError("不该在这里发布")))
    code, out = deploying.run("dispatch", "--no-release", "--json")
    data = json.loads(out[out.index("{"):])
    assert code == 0 and not any(j.get("action") == "auto_release" for r in data["rounds"] for j in r["jobs"])
    assert any("--no-release" in w["reason"] for r in data["rounds"] for w in r["waiting"])
