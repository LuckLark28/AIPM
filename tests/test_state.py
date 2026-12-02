"""引擎状态放在状态分支上：自动提交、换检出还在、推送和重试、迁移旧布局、调度锁、原子写入。"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

from aipm import cli, repo, state
from aipm.repo import Project

ENV_VARS = ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_TASK", "AIPM_HOME", "AIPM_STATE_ROOT")


def git(root, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       capture_output=True, text=True)
    assert r.returncode == 0 or not check, r.stderr
    return r.stdout.strip()


def aipm(capsys, *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def make_project(root: Path, remote: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    assert cli.main(["init"]) == 0
    if remote:
        config = root / "aipm.yaml"
        config.write_text(config.read_text(encoding="utf-8").replace('  remote: ""', f"  remote: {remote}"), encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def commits(root: Path) -> list[str]:
    return git(root / ".aipm" / "state", "log", "--format=%s").splitlines()


def status_of(root: Path, cid: str = "CHG-0001") -> dict:
    return yaml.safe_load((root / ".aipm" / "state" / "changes" / cid / "status.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    return make_project(tmp_path)


# ---------- 状态分支 ----------

def test_init_sets_up_an_orphan_state_branch_outside_the_code(project):
    state_root = project / ".aipm" / "state"
    assert (state_root / ".git").is_file() and git(state_root, "branch", "--show-current") == "aipm-state"
    # 孤立分支：和主干没有共同的历史；主检出里看不到它（.aipm/ 被忽略）
    assert git(project, "merge-base", "main", "aipm-state", check=False) == ""
    assert git(project, "status", "--porcelain") == ""
    assert (state_root / "aipm-state.yaml").is_file() and git(state_root, "status", "--porcelain") == ""


def test_each_command_commits_once_and_says_what_happened(project, capsys):
    before = len(commits(project))
    assert aipm(capsys, "new", "--title", "第一个", "--by", "alice")[0] == 0
    assert len(commits(project)) == before + 1
    assert commits(project)[0] == "aipm new：CHG-0001 新建，feature plan/in_progress"
    # 主检出不动；文档在变更的工作区里，状态在状态分支上
    assert git(project, "status", "--porcelain") == ""
    assert git(project / ".aipm" / "worktrees" / "CHG-0001" / "change", "status", "--porcelain") == "?? changes/"

    # 只读的命令不提交
    assert aipm(capsys, "status", "--all")[0] == 0
    assert len(commits(project)) == before + 1

    # 一条命令写了几个文件（候选和两条信号），合成一次提交
    for summary in ("反馈一", "反馈二"):
        assert aipm(capsys, "signal", "ingest", "--type", "feedback", "--summary", summary, "--source", "s")[0] == 0
    count = len(commits(project))
    assert aipm(capsys, "candidate", "new", "--title", "t", "--signal", "SIG-0001", "--signal", "SIG-0002",
                "--problem", "p", "--proposal", "q", "--by", "alice")[0] == 0
    assert len(commits(project)) == count + 1
    files = git(project / ".aipm" / "state", "show", "--name-only", "--format=", "HEAD").splitlines()
    # 流转记录和状态在同一次提交里
    assert sorted(files) == ["agents/events.jsonl", "candidates/CAND-0001.yaml", "signals/SIG-0001.yaml", "signals/SIG-0002.yaml"]
    body = git(project / ".aipm" / "state", "log", "-1", "--format=%B")
    assert "命令：aipm candidate new" in body and "执行者：人或 CI" in body


def test_stage_transitions_are_named_in_the_commit(project, capsys):
    assert aipm(capsys, "new", "--title", "x", "--by", "alice")[0] == 0
    assert aipm(capsys, "cancel", "--change", "CHG-0001", "--reason", "不做了", "--by", "alice")[0] == 0
    assert commits(project)[0] == "aipm cancel：CHG-0001 feature plan/in_progress → feature plan/cancelled"


def test_failed_command_still_commits_what_it_wrote(project, capsys, monkeypatch):
    original = cli.cmd_signal_ingest

    def write_then_fail(args):
        original(args)
        raise repo.AipmError("模拟：写完状态之后出错")

    monkeypatch.setattr(cli, "cmd_signal_ingest", write_then_fail)
    code, _, err = aipm(capsys, "signal", "ingest", "--type", "feedback", "--summary", "x", "--source", "s")
    assert code == 2 and "模拟" in err
    state_root = project / ".aipm" / "state"
    assert git(state_root, "status", "--porcelain") == ""  # 没有留下未提交的改动
    assert "命令以退出码 2 结束" in git(state_root, "log", "-1", "--format=%B")
    assert "signals/SIG-0001.yaml" in git(state_root, "show", "--name-only", "--format=", "HEAD")

    # 意料之外的异常照样往外抛，写下的状态照样提交
    def write_then_crash(args):
        original(args)
        raise RuntimeError("模拟：引擎的错误")

    monkeypatch.setattr(cli, "cmd_signal_ingest", write_then_crash)
    with pytest.raises(RuntimeError):
        cli.main(["signal", "ingest", "--type", "feedback", "--summary", "y", "--source", "s"])
    assert git(state_root, "status", "--porcelain") == ""
    assert "signals/SIG-0002.yaml" in git(state_root, "show", "--name-only", "--format=", "HEAD")


def test_dispatch_commits_each_round(project, capsys):
    assert aipm(capsys, "signal", "ingest", "--type", "feedback", "--summary", "x", "--source", "s")[0] == 0
    config = project / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace('command: ""\n  max_minutes', 'command: "true"\n  max_minutes'),
                      encoding="utf-8")
    git(project, "commit", "-qam", "agent")
    assert aipm(capsys, "dispatch", "--rounds", "2")[0] == 0
    # 每轮都启动了 triager（什么都没做）：每轮结束提交一次，调度状态和埋点都在里面
    assert commits(project)[:2] == ["aipm dispatch（第 2 轮）", "aipm dispatch（第 1 轮）"]
    assert git(project / ".aipm" / "state", "status", "--porcelain") == ""
    for rev in ("HEAD", "HEAD~1"):
        assert "agents/events.jsonl" in git(project / ".aipm" / "state", "show", "--name-only", "--format=", rev)


# ---------- 换一个检出，状态还在 ----------

def test_clean_clone_sees_the_same_state(project, capsys, tmp_path_factory, monkeypatch):
    assert aipm(capsys, "new", "--title", "共享的变更", "--by", "alice")[0] == 0
    assert aipm(capsys, "signal", "ingest", "--type", "feedback", "--summary", "x", "--source", "s")[0] == 0
    clone = tmp_path_factory.mktemp("clone") / "work"
    git(clone.parent, "clone", "-q", str(project), str(clone))
    assert not (clone / ".aipm").exists()

    monkeypatch.chdir(clone)
    code, out, err = aipm(capsys, "status", "--all", "--json")
    assert code == 0, err
    assert [c["change_id"] for c in json.loads(out)["changes"]] == ["CHG-0001"]
    assert "已从 origin/aipm-state 取得状态分支 aipm-state" in err
    assert status_of(clone) == status_of(project)
    assert [s["id"] for s in json.loads(aipm(capsys, "signal", "list", "--json")[1])["signals"]] == ["SIG-0001"]
    assert git(clone, "status", "--porcelain") == ""


def test_state_written_before_git_init_moves_onto_the_branch(tmp_path, capsys, monkeypatch):
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init"]) == 0 and cli.main(["new", "--title", "先于 git", "--by", "alice"]) == 0
    assert not (tmp_path / ".aipm" / "state" / ".git").exists()  # 不在 git 仓库里：普通目录，不提交
    git(tmp_path, "init", "-q", "-b", "main")
    code, _, err = aipm(capsys, "status")
    assert code == 0 and "已建立状态分支 aipm-state" in err
    assert status_of(tmp_path)["title"] == "先于 git"
    assert git(tmp_path / ".aipm" / "state", "status", "--porcelain") == ""
    assert "changes/CHG-0001/status.yaml" in git(tmp_path / ".aipm" / "state", "ls-files")
    assert not list((tmp_path / ".aipm").glob("state.import-*"))


def test_state_root_is_rebuilt_after_the_local_checkout_is_lost(project, capsys):
    assert aipm(capsys, "new", "--title", "x", "--by", "alice")[0] == 0
    shutil.rmtree(project / ".aipm")
    assert aipm(capsys, "status", "--change", "CHG-0001")[0] == 0
    assert status_of(project)["title"] == "x"


# ---------- 远端：推送和冲突重试 ----------

@pytest.fixture
def shared(tmp_path, monkeypatch, capsys):
    """一个裸仓库当远端，两台机器 a、b 各一个检出，都配置了 state.remote: origin。"""
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    a = tmp_path / "a"
    monkeypatch.chdir(tmp_path)
    a.mkdir()
    monkeypatch.chdir(a)
    make_project(a, remote="origin")
    git(a, "remote", "add", "origin", str(remote))
    git(a, "push", "-q", "origin", "main")
    assert aipm(capsys, "new", "--title", "共享的变更", "--by", "alice")[0] == 0
    b = tmp_path / "b"
    git(tmp_path, "clone", "-q", str(remote), str(b))
    return a, b, remote


def test_commits_are_pushed_and_picked_up_elsewhere(shared, capsys, monkeypatch):
    a, b, remote = shared
    assert git(remote, "rev-parse", "aipm-state") == git(a / ".aipm" / "state", "rev-parse", "HEAD")
    monkeypatch.chdir(b)
    assert aipm(capsys, "signal", "ingest", "--type", "feedback", "--summary", "b 记的", "--source", "s")[0] == 0
    assert git(remote, "rev-parse", "aipm-state") == git(b / ".aipm" / "state", "rev-parse", "HEAD")
    # a 的下一条命令先拉取，看得到 b 记的信号
    monkeypatch.chdir(a)
    code, out, _ = aipm(capsys, "signal", "list", "--json")
    assert [s["summary"] for s in json.loads(out)["signals"]] == ["b 记的"]


def test_rejected_push_is_rebased_and_retried(shared, capsys, monkeypatch):
    a, b, remote = shared
    # a 在本地多了一个提交还没推送，这时 b 先推了
    (a / ".aipm" / "state" / "note.txt").write_text("a 的\n", encoding="utf-8")
    git(a / ".aipm" / "state", "add", "-A")
    git(a / ".aipm" / "state", "commit", "-q", "-m", "a 的提交")
    monkeypatch.chdir(b)
    assert aipm(capsys, "signal", "ingest", "--type", "feedback", "--summary", "b 记的", "--source", "s")[0] == 0

    state.publish(Project(a))
    files = git(remote, "ls-tree", "-r", "--name-only", "aipm-state").splitlines()
    assert "note.txt" in files and "signals/SIG-0001.yaml" in files
    assert git(remote, "log", "-1", "--format=%s", "aipm-state") == "a 的提交"


@pytest.mark.tampers_state  # 直接改状态文件，模拟绕过引擎的改动
def test_conflicting_push_stops_and_explains(shared, capsys, monkeypatch):
    a, b, remote = shared
    path = a / ".aipm" / "state" / "changes" / "CHG-0001" / "status.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("state: in_progress", "state: blocked"), encoding="utf-8")
    git(a / ".aipm" / "state", "commit", "-qam", "a 暂停了它")
    mine = git(a / ".aipm" / "state", "rev-parse", "HEAD")
    monkeypatch.chdir(b)
    assert aipm(capsys, "cancel", "--change", "CHG-0001", "--reason", "b 取消", "--by", "bob")[0] == 0

    with pytest.raises(repo.AipmError) as e:
        state.publish(Project(a))
    assert "合不到一起" in str(e.value) and "changes/CHG-0001/status.yaml" in str(e.value)
    # 本地的提交还在，变基已经撤销，远端没有被覆盖
    assert git(a / ".aipm" / "state", "rev-parse", "HEAD") == mine
    assert git(a / ".aipm" / "state", "status", "--porcelain") == ""
    assert "b 取消" in git(remote, "show", "aipm-state:changes/CHG-0001/status.yaml")

    # 走命令时，同样的冲突在命令开始的拉取里就报出来，命令不执行
    monkeypatch.chdir(a)
    code, _, err = aipm(capsys, "status")
    assert code == 2 and "合不到一起" in err


def test_agent_sessions_commit_locally_and_leave_pushing_to_the_engine(shared, capsys, monkeypatch):
    a, b, remote = shared
    monkeypatch.setenv("AIPM_ROLE", "triager")
    assert aipm(capsys, "signal", "ingest", "--type", "feedback", "--summary", "x", "--source", "s")[0] == 0
    assert git(a / ".aipm" / "state", "rev-parse", "HEAD") != git(remote, "rev-parse", "aipm-state")
    monkeypatch.delenv("AIPM_ROLE")
    assert aipm(capsys, "status")[0] == 0  # 人的下一条命令把它推上去
    assert git(a / ".aipm" / "state", "rev-parse", "HEAD") == git(remote, "rev-parse", "aipm-state")


# ---------- 迁移旧布局 ----------

def old_layout(root: Path) -> None:
    """把状态挪回旧版本的位置，并删掉状态分支：相当于一个用旧版本建起来的项目。"""
    state_root = root / ".aipm" / "state"
    moves = {"changes/CHG-0001/status.yaml": "changes/CHG-0001/status.yaml",
             "changes/CHG-0001/change-requests/CR-001.yaml": "changes/CHG-0001/change-requests/CR-001.yaml",
             "signals/SIG-0001.yaml": "signals/SIG-0001.yaml",
             "agents/state.json": ".aipm/agents/state.json", "agents/events.jsonl": ".aipm/agents/events.jsonl",
             "health/probes.jsonl": ".aipm/health/probes.jsonl"}
    for new, old in moves.items():
        (root / old).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(state_root / new, root / old)
    git(root, "worktree", "remove", "--force", str(state_root))
    git(root, "branch", "-D", "aipm-state")


@pytest.mark.legacy_record  # 模拟旧版本建起来的项目：它的记录是旧格式，没有建立变更的那一条
def test_old_layout_is_migrated_once_and_old_files_removed(project, capsys):
    assert aipm(capsys, "new", "--title", "旧项目里的变更", "--by", "alice")[0] == 0
    assert aipm(capsys, "signal", "ingest", "--type", "feedback", "--summary", "x", "--source", "s")[0] == 0
    state_root = project / ".aipm" / "state"
    (state_root / "changes" / "CHG-0001" / "change-requests").mkdir()
    (state_root / "changes" / "CHG-0001" / "change-requests" / "CR-001.yaml").write_text("id: CR-001\n", encoding="utf-8")
    (state_root / "agents").mkdir(exist_ok=True)
    (state_root / "agents" / "state.json").write_text("{}", encoding="utf-8")
    (state_root / "agents" / "events.jsonl").write_text('{"type": "session"}\n', encoding="utf-8")
    (state_root / "health").mkdir()
    (state_root / "health" / "probes.jsonl").write_text('{"ok": true}\n', encoding="utf-8")
    expected = status_of(project)
    old_layout(project)
    git(project, "add", "changes/CHG-0001/status.yaml")  # 旧版本的场景脚本会把状态提交到代码分支上
    git(project, "commit", "-q", "-m", "记账")
    (project / "signals" / "handlers.py").write_text("# 项目自己的代码，碰巧叫 signals\n", encoding="utf-8")

    code, out, err = aipm(capsys, "status", "--json")
    assert code == 0, err
    assert json.loads(out)["changes"][0]["title"] == "旧项目里的变更"  # stdout 只有命令自己的输出
    assert "已从旧位置搬过来 6 个文件" in err and "旧位置的 6 个文件已从工作区删除" in err
    assert "其中 1 个在当前分支上提交过，请提交这次删除" in err
    assert status_of(project) == expected
    assert commits(project)[0] == "aipm：建立状态目录，从旧位置迁移 6 个文件"
    for old in ("changes/CHG-0001/status.yaml", "changes/CHG-0001/change-requests", "signals/SIG-0001.yaml",
                ".aipm/agents/state.json", ".aipm/agents/events.jsonl", ".aipm/health"):
        assert not (project / old).exists(), old
    assert (project / "signals" / "handlers.py").is_file()  # 只搬引擎自己起名的文件
    assert (state_root / "agents" / "events.jsonl").read_text(encoding="utf-8") == '{"type": "session"}\n'
    assert git(state_root, "status", "--porcelain") == ""

    # 再运行一次：什么都不用做
    count = len(commits(project))
    code, _, err = aipm(capsys, "status")
    assert code == 0 and err == "" and len(commits(project)) == count


def test_files_reappearing_in_old_places_are_never_imported(project, capsys):
    """状态目录建好之后，旧位置再出现的文件（例如切到一个提交过旧状态的分支）不导入：内容一样的删掉，不一样的留着并说明。"""
    assert aipm(capsys, "new", "--title", "x", "--by", "alice")[0] == 0
    forged = project / "changes" / "CHG-0009" / "status.yaml"
    forged.parent.mkdir(parents=True)
    forged.write_text((project / ".aipm" / "state" / "changes" / "CHG-0001" / "status.yaml").read_text(encoding="utf-8")
                      .replace("CHG-0001", "CHG-0009"), encoding="utf-8")
    same = project / "changes" / "CHG-0001" / "status.yaml"
    same.parent.mkdir(parents=True)
    shutil.copyfile(project / ".aipm" / "state" / "changes" / "CHG-0001" / "status.yaml", same)

    code, out, err = aipm(capsys, "status", "--all", "--json")
    assert [c["change_id"] for c in json.loads(out)["changes"]] == ["CHG-0001"]
    assert "没有导入也没有删除：changes/CHG-0009/status.yaml" in err
    assert forged.exists() and not same.exists()


def test_linked_worktrees_do_not_get_a_state_branch(project, capsys, tmp_path_factory, monkeypatch):
    other = tmp_path_factory.mktemp("wt") / "w"
    git(project, "worktree", "add", "-q", "--detach", str(other))
    monkeypatch.chdir(other)
    assert aipm(capsys, "status", "--all")[0] == 0
    assert not (other / ".aipm" / "state" / ".git").exists()
    assert git(project, "worktree", "list").count("\n") == 2  # 主检出、状态分支、这个工作区


# ---------- 调度锁 ----------

def test_only_one_dispatch_runs_at_a_time(project, capsys):
    lock, holder = cli._dispatch_lock(Project(project))
    assert lock is not None and holder is None
    try:
        code, out, _ = aipm(capsys, "dispatch", "--json")
        data = json.loads(out)
        assert code == 0 and data["skipped"] and data["rounds"] == [] and "进程" in data["running"]
        code, out, _ = aipm(capsys, "dispatch")
        assert "已有一个 aipm dispatch 在运行" in out and "这次什么都没做" in out
        assert aipm(capsys, "dispatch", "--dry-run")[0] == 0  # 只看计划不用排队
    finally:
        lock.close()
    code, out, _ = aipm(capsys, "dispatch", "--json")
    assert code == 0 and "skipped" not in json.loads(out)


# ---------- 守卫 ----------

@pytest.mark.parametrize("rel", [".aipm/state/changes/CHG-0001/status.yaml", ".aipm/state/signals/SIG-0001.yaml",
                                 ".aipm/state/agents/state.json", ".aipm/state/health/probes.jsonl", ".aipm/state/new.txt"])
def test_guard_denies_the_state_root_to_every_role(project, capsys, monkeypatch, rel):
    assert aipm(capsys, "new", "--title", "x", "--by", "alice")[0] == 0
    monkeypatch.setenv("AIPM_CHANGE", "CHG-0001")
    for role in yaml.safe_load((project / "aipm.yaml").read_text(encoding="utf-8"))["roles"]:
        monkeypatch.setenv("AIPM_ROLE", role)
        code, _, err = aipm(capsys, "guard", "write", "--path", str(project / rel))
        assert code == 2 and "引擎状态" in err and "只由引擎写" in err, role


def test_guard_keeps_denying_old_locations_without_old_config(project, capsys, monkeypatch):
    assert aipm(capsys, "new", "--title", "x", "--by", "alice")[0] == 0
    config = (project / "aipm.yaml").read_text(encoding="utf-8")
    assert "engine_state" not in config and "change_requests" not in config  # 新模板里没有这两项
    monkeypatch.setenv("AIPM_CHANGE", "CHG-0001")
    monkeypatch.setenv("AIPM_ROLE", "planner")
    for rel in ("changes/CHG-0001/status.yaml", "changes/CHG-0001/change-requests/CR-001.yaml",
                "signals/SIG-0001.yaml", "candidates/CAND-0001.yaml"):
        assert aipm(capsys, "guard", "write", "--path", rel)[0] == 2, rel
    assert aipm(capsys, "guard", "write", "--path", "changes/CHG-0001/intent.md")[0] == 0
    # 旧配置里自定义的 engine_state 照样拦，哪怕角色本来能写那个路径
    (project / "aipm.yaml").write_text(config.replace("  upstream_docs:", '  engine_state: ["changes/*/intent.md"]\n  upstream_docs:'),
                                       encoding="utf-8")
    code, _, err = aipm(capsys, "guard", "write", "--path", "changes/CHG-0001/intent.md")
    assert code == 2 and "只由引擎写" in err


# ---------- 原子写入 ----------

def test_writes_are_atomic_for_concurrent_readers(tmp_path):
    path = tmp_path / "status.yaml"
    small = {"state": "in_progress"}
    big = {"state": "done", "notes": ["很长的一行内容" * 50] * 100}
    repo.dump_yaml(small, path)
    stop, seen, errors = threading.Event(), set(), []

    def reader():
        while not stop.is_set():
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                seen.add(data["state"])
                assert data in (small, big)
            except Exception as e:  # 读到写了一半的文件
                errors.append(e)

    t = threading.Thread(target=reader)
    t.start()
    for i in range(100):
        repo.dump_yaml(big if i % 2 else small, path)
    stop.set()
    t.join()
    assert errors == [] and seen
    assert [p.name for p in tmp_path.iterdir()] == ["status.yaml"]  # 没有留下临时文件


def test_jsonl_readers_skip_a_line_still_being_written(tmp_path):
    path = tmp_path / "events.jsonl"
    repo.append_line(path, json.dumps({"n": 1}))
    with path.open("a", encoding="utf-8") as f:
        f.write('{"n": 2, "par')  # 另一个进程写到一半
    assert repo.read_jsonl(path) == [{"n": 1}]
