"""工作台接入项目要的两条只读命令（03-workbench.md 第 2 节“接入一个项目”、第 7 节“签名密钥用不了”）：

- aipm init --check：这个目录能不能接入（Git 仓库、有提交、是仓库的根目录、不在别的项目里），接入时主干是哪个、会建什么。
  只看不改，aipm init 本身不变。
- aipm doctor signing：签名密钥能不能用，登记的是谁、能做什么。签一份不记录的内容，不写审计日志、流转记录和状态。
"""
from __future__ import annotations

import json
from pathlib import Path

from aipm import cli
from test_develop import dev, git  # noqa: F401


def run(capsys, *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    return code, json.loads(out)


def listing(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if ".git" not in p.parts)


def commit(root: Path, name: str = "README.md") -> None:
    (root / name).write_text("hi\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first")


# ---------- aipm init --check ----------

def test_check_outside_git_says_what_is_needed_and_creates_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    code, data = run(capsys, "init", "--check", "--json")
    assert code == 1 and data["ok"] is False and data["initialized"] is False
    assert data["git"]["repo"] is False and data["git"]["available"] is True
    assert "不是 Git 仓库" in data["problems"][0] and "git init" in data["problems"][0]
    assert listing(tmp_path) == ["notes.txt"]


def test_check_a_repo_without_commits(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q", "-b", "trunk")
    code, data = run(capsys, "init", "--check", "--json")
    assert code == 1 and data["git"]["repo"] and data["git"]["commits"] is False and data["git"]["branch"] == "trunk"
    assert "还没有提交" in data["problems"][0]
    assert not (tmp_path / "aipm.yaml").exists()


def test_check_a_repo_that_can_be_connected(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q", "-b", "trunk")
    commit(tmp_path)
    before = listing(tmp_path)
    code, data = run(capsys, "init", "--check", "--json")
    assert code == 0 and data["ok"] and data["problems"] == [] and data["notes"] == []
    assert data["base_branch"] == "trunk" and data["git"]["dirty"] == 0
    assert "aipm.yaml" in data["creates"]
    assert listing(tmp_path) == before and git(tmp_path, "branch", "--list", "aipm-state") == ""
    # 没提交的改动：能接入，只提示
    (tmp_path / "README.md").write_text("changed\n", encoding="utf-8")
    code, data = run(capsys, "init", "--check", "--json")
    assert code == 0 and data["git"]["dirty"] == 1 and "没提交的改动它看不到" in data["notes"][0]
    # 接入之后：已接入，主干从 aipm.yaml 读
    assert cli.main(["init"]) == 0
    code, data = run(capsys, "init", "--check", "--json")
    assert code == 0 and data["initialized"] and data["creates"] == [] and data["base_branch"] == "trunk"


def test_check_a_subdirectory_points_at_the_repository_root(tmp_path, monkeypatch, capsys):
    git(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path)
    sub = tmp_path / "web"
    sub.mkdir()
    monkeypatch.chdir(sub)
    code, data = run(capsys, "init", "--check", "--json")
    assert code == 1 and "不是仓库的根目录" in data["problems"][0] and str(tmp_path.resolve()) in data["problems"][0]


def test_check_inside_another_project(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path)
    assert cli.main(["init"]) == 0
    sub = tmp_path / "docs"
    sub.mkdir()
    monkeypatch.chdir(sub)
    code, data = run(capsys, "init", "--check", "--json")
    assert code == 1 and data["inside_project"] == str(tmp_path.resolve())
    assert any("AIPM 项目" in p for p in data["problems"])


# ---------- aipm doctor signing ----------

def audit_lines(ws) -> int:
    f = ws.state / "audit" / "human.jsonl"
    return len(f.read_text(encoding="utf-8").splitlines()) if f.is_file() else 0


def test_signing_check_names_the_approver_and_records_nothing(dev, capsys):
    commits = git(dev.root, "rev-list", "--count", "refs/heads/aipm-state")
    audits = audit_lines(dev)
    history = (dev.state / "history").exists() and sorted(p.read_bytes() for p in (dev.state / "history").rglob("*") if p.is_file())
    code, data = run(capsys, "doctor", "signing", "--json")
    assert code == 0 and data["ok"] and data["enabled"] and data["problem"] is None
    assert data["name"] == "alice" and data["can"] == ["all"] and data["approvers"] == ["alice", "bob"]
    assert data["key"].endswith("key-key")
    assert git(dev.root, "rev-list", "--count", "refs/heads/aipm-state") == commits
    assert audit_lines(dev) == audits
    assert history == ((dev.state / "history").exists() and sorted(p.read_bytes() for p in (dev.state / "history").rglob("*") if p.is_file()))


def test_signing_check_without_a_key_or_with_an_unregistered_key(dev, capsys, monkeypatch, tmp_path):
    monkeypatch.delenv("AIPM_SIGNING_KEY")
    code, data = run(capsys, "doctor", "signing", "--json")
    assert code == 1 and data["ok"] is False and data["key"] is None and "AIPM_SIGNING_KEY" in data["problem"]
    from conftest import signing_key
    other, _ = signing_key("stranger")
    monkeypatch.setenv("AIPM_SIGNING_KEY", str(other))
    code, data = run(capsys, "doctor", "signing", "--json")
    assert code == 1 and "没有登记" in data["problem"]
    monkeypatch.setenv("AIPM_SIGNING_KEY", str(tmp_path / "missing"))
    code, data = run(capsys, "doctor", "signing", "--json")
    assert code == 1 and "不存在" in data["problem"]


def test_signing_check_when_signing_is_off(dev, capsys):
    config = dev.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("  signing: required", "  signing: off", 1), encoding="utf-8")
    code, data = run(capsys, "doctor", "signing", "--json")
    assert code == 0 and data["ok"] and data["enabled"] is False


def test_signing_check_is_refused_in_agent_sessions(dev, capsys, monkeypatch):
    monkeypatch.setenv("AIPM_ROLE", "dev")
    capsys.readouterr()
    assert cli.main(["doctor", "signing", "--json"]) == 2
    assert "agent 会话不能运行" in capsys.readouterr().err
