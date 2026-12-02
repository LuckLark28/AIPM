"""aipm new 的分支行为。在临时目录里建真实的 git 仓库来测。"""
from __future__ import annotations

import subprocess

import pytest

from aipm import cli


def git(root, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for var in ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_HOME"):
        monkeypatch.delenv(var, raising=False)
    git(tmp_path, "init", "-q", "-b", "main")
    assert cli.main(["init"]) == 0
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def test_each_change_gets_its_own_workspace_branched_from_base(repo):
    (repo / "notes.txt").write_text("主检出里无关的改动\n", encoding="utf-8")
    assert cli.main(["new", "--title", "第一个", "--by", "alice"]) == 0
    first = repo / ".aipm" / "worktrees" / "CHG-0001" / "change"
    # 主检出不动：还在主干上，无关的改动还在，变更的文档不在这里
    assert git(repo, "branch", "--show-current") == "main" and (repo / "notes.txt").is_file()
    assert git(repo, "status", "--porcelain") == "?? notes.txt"
    assert git(first, "branch", "--show-current") == "chg/CHG-0001" and (first / "changes" / "CHG-0001" / "intent.md").is_file()
    # 在第一个变更的工作区里提交，让它领先主干
    git(first, "add", "-A")
    git(first, "commit", "-q", "-m", "first change")

    assert cli.main(["new", "--title", "第二个", "--by", "alice"]) == 0
    second = repo / ".aipm" / "worktrees" / "CHG-0002" / "change"
    assert git(second, "branch", "--show-current") == "chg/CHG-0002"
    # 第二个分支的起点是主干，不包含第一个变更的提交
    assert git(repo, "rev-parse", "chg/CHG-0002") == git(repo, "rev-parse", "main")
    assert git(repo, "ls-tree", "-r", "--name-only", "chg/CHG-0002", "changes") == ""
    assert git(repo, "branch", "--show-current") == "main"


def test_base_branch_is_configurable(repo):
    git(repo, "branch", "develop")
    path = repo / "aipm.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("base_branch: main", "base_branch: develop"), encoding="utf-8")
    git(repo, "commit", "-q", "-am", "use develop")  # 主干前进一步，与 develop 分叉
    assert cli.main(["new", "--title", "x", "--by", "alice"]) == 0
    assert git(repo, "rev-parse", "chg/CHG-0001") == git(repo, "rev-parse", "develop")


def test_missing_base_branch_refuses_to_create_a_change(repo, capsys):
    path = repo / "aipm.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("base_branch: main", "base_branch: trunk"), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["new", "--title", "x", "--by", "alice"]) == 2
    assert "主干分支 trunk 不存在" in capsys.readouterr().err
    # 没有工作区就没法工作：不留下半个变更
    assert not (repo / ".aipm" / "state" / "changes" / "CHG-0001").exists()
    assert git(repo, "branch", "--list", "chg/*") == "" and git(repo, "branch", "--show-current") == "main"
