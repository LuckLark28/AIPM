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


def test_each_change_branches_from_base_not_from_current_branch(repo):
    assert cli.main(["new", "--title", "第一个", "--by", "alice"]) == 0
    assert git(repo, "branch", "--show-current") == "chg/CHG-0001"
    # 在第一个变更的分支上提交，让它领先主干
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first change")

    assert cli.main(["new", "--title", "第二个", "--by", "alice"]) == 0
    assert git(repo, "branch", "--show-current") == "chg/CHG-0002"
    # 第二个分支的起点是主干，不包含第一个变更的提交
    assert git(repo, "merge-base", "chg/CHG-0002", "main") == git(repo, "rev-parse", "main")
    assert git(repo, "rev-parse", "chg/CHG-0002") == git(repo, "rev-parse", "main")
    assert git(repo, "ls-tree", "-r", "--name-only", "chg/CHG-0002", "changes") == ""


def test_base_branch_is_configurable(repo):
    git(repo, "branch", "develop")
    path = repo / "aipm.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("base_branch: main", "base_branch: develop"), encoding="utf-8")
    git(repo, "commit", "-q", "-am", "use develop")  # 主干前进一步，与 develop 分叉
    assert cli.main(["new", "--title", "x", "--by", "alice"]) == 0
    assert git(repo, "rev-parse", "chg/CHG-0001") == git(repo, "rev-parse", "develop")


def test_missing_base_branch_creates_change_without_branch(repo, capsys):
    path = repo / "aipm.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("base_branch: main", "base_branch: trunk"), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["new", "--title", "x", "--by", "alice"]) == 0
    assert "主干分支 trunk 不存在" in capsys.readouterr().out
    assert git(repo, "branch", "--show-current") == "main"
    assert (repo / ".aipm" / "state" / "changes" / "CHG-0001" / "status.yaml").is_file()


def test_no_branch_flag_leaves_git_alone(repo):
    assert cli.main(["new", "--title", "x", "--by", "alice", "--no-branch"]) == 0
    assert git(repo, "branch", "--list", "chg/*") == "" and git(repo, "branch", "--show-current") == "main"
