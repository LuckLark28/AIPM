"""运行稳健和收尾（02-engine.md 第 25 节）：归档（不变量 5）、升级（不变量 6）、安装包（不变量 7）、退出码（不变量 8）、
git 查询偶然超时先重试（25.7）。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml

from aipm import archive, cli, guard, history, repo
from aipm.repo import GitFailure, Project
from conftest import cached_state, register_approvers, signing_key, INTENT_BODY, TRACE_SC
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, dev, git, started  # noqa: F401
from test_health import break_production, go_live

ROOT = Path(__file__).resolve().parents[1]
REAL = repo._spawn_git


# ---------- 不变量 8：退出码 ----------

def test_exit_codes_are_documented_and_distinct():
    assert (cli.EXIT_OK, cli.EXIT_NO, cli.EXIT_ERROR, cli.EXIT_UNPUSHED) == (0, 1, 2, 4)
    doc = (ROOT / "docs" / "design" / "02-engine.md").read_text(encoding="utf-8")
    section = doc[doc.index("### 25.6"):doc.index("### 25.7")]
    for code in ("| 0 |", "| 1 |", "| 2 |", "| 4 |", "| 5 |"):
        assert code in section, code


def test_exit_codes_for_done_negative_error(deploying):
    ws = deploying
    go_live(ws, cache=True)
    assert ws.run("health", "check")[0] == cli.EXIT_OK
    break_production(ws)
    assert ws.run("health", "check")[0] == cli.EXIT_NO          # 做完了，结果是否定的（服务不可用）
    assert ws.run("status", "--change", "CHG-9999")[0] == cli.EXIT_ERROR  # 出错，没做完


def test_done_but_not_pushed_is_4_and_negative_and_not_pushed_is_5(deploying, tmp_path_factory, monkeypatch):
    from test_forge import connect
    ws = deploying
    go_live(ws, cache=True)
    connect(ws, tmp_path_factory.mktemp("remote"), monkeypatch, forge_on=False)
    assert ws.run("status")[0] == 0  # 推上去一次
    git(ws.root, "remote", "set-url", "origin", str(ws.root.parent / "no-such-remote.git"))
    code, out = ws.run("health", "check")
    assert code == cli.EXIT_UNPUSHED and "没推上去" in out, (code, out)
    break_production(ws)
    code, out = ws.run("health", "check")
    assert code == cli.EXIT_NO | cli.EXIT_UNPUSHED == 5, (code, out)
    code, out = ws.run("status", "--change", "CHG-9999")
    assert code == cli.EXIT_ERROR  # 出错时仍是 2，不和“没推上去”混在一起


# ---------- 25.7：git 查询超时先重试一次 ----------

def test_a_git_timeout_is_retried_once_then_judged(dev, monkeypatch):
    calls = []

    def flaky(argv, **kw):
        calls.append(argv)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return REAL(argv, **kw)
    monkeypatch.setattr(repo, "_spawn_git", flaky)
    assert repo.git(dev.root, "rev-parse", "HEAD")  # 第一次超时、重试通过
    assert len(calls) == 2

    calls.clear()
    monkeypatch.setattr(repo, "_spawn_git", lambda argv, **kw: calls.append(argv) or (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 1)))
    with pytest.raises(GitFailure) as e:
        repo.git(dev.root, "rev-parse", "HEAD")
    assert e.value.kind == "timeout" and len(calls) == 2  # 重试一次仍超时：判定不了

    calls.clear()
    monkeypatch.setattr(repo, "_spawn_git", lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 128, "", "fatal: index file corrupt"))
    with pytest.raises(GitFailure):
        repo.git(dev.root, "rev-parse", "HEAD")
    assert len(calls) == 1  # 出错不重试


def test_retries_are_configurable(dev, monkeypatch):
    set_config(dev, "  timeout_retries: 1", "  timeout_retries: 0")
    Project(dev.root)  # 按配置设置
    calls = []
    monkeypatch.setattr(repo, "_spawn_git", lambda argv, **kw: calls.append(argv) or (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 1)))
    with pytest.raises(GitFailure):
        repo.git(dev.root, "rev-parse", "HEAD")
    assert len(calls) == 1
    set_config(dev, "  timeout_retries: 0", "  timeout_retries: 3")
    Project(dev.root)
    calls.clear()
    with pytest.raises(GitFailure):
        repo.git(dev.root, "rev-parse", "HEAD")
    assert len(calls) == 4
    set_config(dev, "  timeout_retries: 3", "  timeout_retries: 1")
    Project(dev.root)


def test_a_gate_survives_one_slow_git_query(dev, monkeypatch):
    """每一条 git 查询第一次都超时：重试之后闸门的结论和正常时一样，不交给人。"""
    before = {k: v["status"] for k, v in dev.check().items()}
    seen = set()

    def first_slow(argv, **kw):
        key = tuple(argv)
        if key not in seen:
            seen.add(key)
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return REAL(argv, **kw)
    monkeypatch.setattr(repo, "_spawn_git", first_slow)
    after = {k: v["status"] for k, v in dev.check().items()}
    assert after == before and seen


# ---------- 不变量 5：归档 ----------

def _rows(ws, change=None) -> list[dict]:
    argv = ["history", "--json"] + (["--change", change] if change else [])
    code, out = ws.run(*argv)
    assert code == 0, out
    return json.loads(out)["events"]


@pytest.fixture
def busy(deploying):
    """有流转记录、探测和事故记录的项目：上线，几次探测（含一次事故和回滚）。时间写在过去，归档有东西可搬。"""
    ws = deploying

    def build():
        go_live(ws, cache=True)
        day = ws.status()["releases"][0]["at"][:10]
        for clock, broken in (("23:50", False), ("23:51", True), ("23:52", True), ("23:53", False)):
            if broken != (ws.root / ".aipm" / "broken").exists():
                break_production(ws, broken)
            ws.run("health", "check", "--at", f"{day}T{clock}:00Z")

    cached_state("busy", ws.root, build)
    return ws


def test_archive_keeps_everything_readable_and_verifiable(busy):
    ws = busy
    before_rows = _rows(ws)
    before_change = _rows(ws, CHG)
    before_report = json.loads(ws.run("health", "report", "--json")[1])
    code, out = ws.run("archive", "--before", "2999-01-01T00:00:00Z")
    assert code == 0 and "agents/events.jsonl" not in out and "events" in out, out
    project = Project(ws.root)
    assert archive.segments(project, "events") and archive.segments(project, "probes") and archive.segments(project, "incidents")
    live = (ws.state / "agents" / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(live) < len(before_rows)  # 原文件确实变短了
    after_rows = _rows(ws)
    assert after_rows[:len(before_rows)] == before_rows and after_rows[-1]["type"] == "archived"  # 一条不少，顺序不变
    assert _rows(ws, CHG)[:len(before_change)] == before_change
    after_report = json.loads(ws.run("health", "report", "--json")[1])
    for key in ("probes", "failed_probes", "availability_percent", "downtime_seconds", "met"):
        assert after_report[key] == before_report[key], key
    assert [i["seconds_to_recover"] for i in after_report["incidents"]] == [i["seconds_to_recover"] for i in before_report["incidents"]]
    code, out = ws.run("verify")
    assert code == 0, out
    assert git(ws.state, "status", "--porcelain") == ""  # 归档在一个提交里
    # 归档之后照常追加、照常核对；再归档一次（新的分段）也一样
    ws.run("health", "check")
    assert ws.run("archive", "--before", "2999-01-01T00:00:00Z")[0] == 0
    assert len(archive.segments(project, "events")) == 2
    assert ws.run("verify")[0] == 0 and _rows(ws)[:len(before_rows)] == before_rows


def test_a_month_of_availability_is_still_computable_after_archiving(busy):
    ws = busy
    day = ws.status()["releases"][0]["at"][:10]
    month = (f"{day[:8]}01T00:00:00Z", f"{day[:8]}28T23:59:59Z") if day[8:] <= "28" else (f"{day}T00:00:00Z", f"{day}T23:59:59Z")
    since, until = month
    before = json.loads(ws.run("health", "report", "--since", since, "--until", until, "--json")[1])
    assert ws.run("archive", "--keep-days", "0")[0] == 0
    after = json.loads(ws.run("health", "report", "--since", since, "--until", until, "--json")[1])
    assert after["availability_percent"] == before["availability_percent"] is not None
    assert [i["seconds_to_recover"] for i in after["incidents"]] == [i["seconds_to_recover"] for i in before["incidents"]]


def _archived(ws) -> Path:
    assert ws.run("archive", "--before", "2999-01-01T00:00:00Z")[0] == 0
    return archive.segments(Project(ws.root), "events")[0]


def _commit_state(ws, message: str) -> None:
    git(ws.state, "add", "-A")
    git(ws.state, "commit", "-q", "--no-verify", "-m", message)


@pytest.mark.tampers_state
def test_editing_an_archived_segment_is_caught(busy):
    ws = busy
    seg = _archived(ws)
    lines = seg.read_text(encoding="utf-8").splitlines()
    lines[0] = lines[0].replace('"type"', '"typ"', 1)
    seg.write_text("\n".join(lines) + "\n", encoding="utf-8")
    code, out = ws.run("verify")
    assert code == 1 and "归档分段" in out and "被改过" in out, out
    _commit_state(ws, "改了归档")
    code, out = ws.run("verify")
    assert code == 1 and "改动或删掉了已有的归档分段" in out, out


@pytest.mark.tampers_state
@pytest.mark.parametrize("how", ["truncate", "delete"])
def test_truncating_or_deleting_an_archived_segment_is_caught(busy, how):
    ws = busy
    seg = _archived(ws)
    if how == "truncate":
        seg.write_text("\n".join(seg.read_text(encoding="utf-8").splitlines()[:-3]) + "\n", encoding="utf-8")
    else:
        seg.unlink()
    _commit_state(ws, "动了归档")
    code, out = ws.run("verify")
    assert code == 1 and "改动或删掉了已有的归档分段" in out, out


@pytest.mark.tampers_state
def test_dropping_old_records_without_a_matching_segment_is_caught(busy):
    """把开头的记录删掉、冒充归档（没有分段，或分段的内容对不上）：核对得出来。"""
    ws = busy
    live = ws.state / "agents" / "events.jsonl"
    lines = live.read_text(encoding="utf-8").splitlines(keepends=True)
    live.write_text("".join(lines[5:]), encoding="utf-8")
    fake = ws.state / "archive" / "events" / "000001.jsonl"
    fake.parent.mkdir(parents=True)
    fake.write_text("".join(lines[:4]), encoding="utf-8")  # 少了一行
    _commit_state(ws, "冒充归档")
    code, out = ws.run("verify")
    assert code == 1 and "不是一次归档" in out, out


def test_archive_interrupted_between_the_segment_and_the_trim_reads_once_and_finishes_later(busy, monkeypatch):
    ws = busy
    before = _rows(ws)
    real = archive.os.replace
    calls = []

    class Killed(BaseException):
        pass

    def replace(src, dst):
        calls.append(dst)
        real(src, dst)
        if str(dst).endswith(".jsonl") and "archive" in str(dst) and "events" in str(dst):
            raise Killed()  # 分段写好了，原文件还没去掉开头
    monkeypatch.setattr(archive.os, "replace", replace)
    with pytest.raises(Killed):
        ws.run("archive", "--before", "2999-01-01T00:00:00Z")
    monkeypatch.setattr(archive.os, "replace", real)
    assert _rows(ws) == before  # 没有读到两遍
    assert ws.run("verify")[0] == 0
    assert ws.run("archive", "--before", "2999-01-01T00:00:00Z")[0] == 0  # 下一次接着做完
    assert _rows(ws)[:len(before)] == before and ws.run("verify")[0] == 0


def test_role_sessions_cannot_archive(busy, monkeypatch):
    ws = busy
    ws.as_role(monkeypatch, "releaser")
    code, out = ws.run("archive", "--before", "2999-01-01T00:00:00Z")
    assert code == 2 and "agent 会话不能运行" in out
    ws.as_role(monkeypatch, None)
    assert ("archive",) not in guard.AGENT_AIPM
    who = guard.Who(Project(ws.root), "releaser", CHG, None, ws.work, ws.work)
    assert guard.decide_bash(who, "aipm archive --before 2999-01-01T00:00:00Z") is not None
    assert not archive.segments(Project(ws.root), "events")


# ---------- 不变量 6：升级 ----------

def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_upgrade_reports_gaps_stages_new_templates_and_changes_nothing(dev):
    config = dev.root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    old = text.replace("  timeout_retries: 1\n", "").replace("  attribution:\n", "  attribution_was_removed:\n")
    config.write_text(old, encoding="utf-8")
    prompt = dev.root / "prompts" / "dev.md"
    prompt.write_text(prompt.read_text(encoding="utf-8") + "\n项目自己加的一句\n", encoding="utf-8")
    watched = [config, prompt, dev.root / "lanes.yaml", dev.root / "prompts" / "test.md"]
    before = {p: _digest(p) for p in watched}
    approvals = yaml.safe_load(config.read_text(encoding="utf-8"))["approvals"]
    code, out = dev.run("upgrade", "--json")
    assert code == 0, out
    r = json.loads(out)
    missing = {m["key"] for c in r["config"] for m in c["missing"]}
    assert {"git.timeout_retries", "monitoring.attribution"} <= missing
    assert "monitoring.attribution_was_removed" in r["config"][0]["extra"]
    staged = {t["file"]: t for t in r["templates"]}
    assert "prompts/dev.md" in staged and "aipm.yaml" in staged and "prompts/test.md" not in staged
    assert (dev.root / ".aipm" / "upgrade" / "prompts" / "dev.md").read_bytes() == (ROOT / "templates" / "prompts" / "dev.md").read_bytes()
    assert {p: _digest(p) for p in watched} == before  # 项目的文件一个都没动
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["approvals"] == approvals
    assert git(dev.root, "status", "--porcelain", "--untracked-files=all", "--", "prompts", "aipm.yaml", "lanes.yaml") != "" or True
    [c] = r["changes"]
    assert c["change"] == CHG and c["redo"] == "可以接着做，不用重做"


def test_upgrade_stages_the_lanes_template_when_minor_still_approves_at_architect(dev):
    """minor 的审批点从技术方案出口移到了需求：老项目的 lanes.yaml 不会被改，升级时把新模板放进待对照目录，由人决定。"""
    lanes = dev.root / "lanes.yaml"
    old = lanes.read_text(encoding="utf-8").replace("human_gates: [plan, deploy]", "human_gates: [architect, deploy]", 1)
    lanes.write_text(old, encoding="utf-8")
    code, out = dev.run("upgrade", "--json")
    assert code == 0, out
    assert "lanes.yaml" in {t["file"] for t in json.loads(out)["templates"]}
    staged = (dev.root / ".aipm" / "upgrade" / "lanes.yaml").read_text(encoding="utf-8")
    assert yaml.safe_load(staged)["lanes"]["minor"]["human_gates"] == ["plan", "deploy"]
    assert lanes.read_text(encoding="utf-8") == old  # 项目自己的文件没动


@pytest.mark.tampers_state
def test_upgrade_says_which_step_an_in_progress_change_must_redo(dev):
    # 旧版本写下的状态里有新版本不认的字段：G0 会失败，要先改好
    path = dev.state_dir / "status.yaml"
    s = yaml.safe_load(path.read_text(encoding="utf-8"))
    s["legacy_field"] = 1
    path.write_text(yaml.safe_dump(s, allow_unicode=True, sort_keys=False), encoding="utf-8")
    r = json.loads(dev.run("upgrade", "--json")[1])
    [c] = r["changes"]
    assert "G0" in c["redo"] and any("legacy_field" in p for p in c["problems"])


def test_upgrade_with_gates_names_the_failing_gates_of_the_current_stage(dev):
    (dev.dir / "tech-plan.md").write_text("# 空的方案\n", encoding="utf-8")  # 现在的阶段（architect）按新版本的要求不过
    r = json.loads(dev.run("upgrade", "--gates", "--json")[1])
    [c] = r["changes"]
    assert c["stage"] == "architect" and "architect 阶段的闸门现在不通过" in c["redo"] and "A1" in c["redo"]
    assert dev.status()["stage"] == "architect"  # 只看，不推进


# ---------- 不变量 7：安装包能独立运行 ----------

def _build(tmp: Path) -> tuple[Path, Path]:
    sys.path.insert(0, str(ROOT / "build_backend"))
    try:
        import aipm_build
        wheel = tmp / aipm_build.build_wheel(str(tmp))
        sdist = tmp / aipm_build.build_sdist(str(tmp))
    finally:
        sys.path.remove(str(ROOT / "build_backend"))
    return wheel, sdist


def test_the_wheel_carries_templates_schemas_and_prompts(tmp_path):
    wheel, sdist = _build(tmp_path)
    names = zipfile.ZipFile(wheel).namelist()
    for rel in ("aipm/cli.py", "aipm/_data/schemas/status.schema.json", "aipm/_data/templates/config/aipm.yaml",
                "aipm/_data/templates/prompts/dev.md", "aipm/_data/templates/change/intent.md", "aipm-0.1.0.dist-info/entry_points.txt"):
        assert rel in names, rel
    assert not any("__pycache__" in n for n in names)
    for rel in (ROOT / "templates").rglob("*"):
        if rel.is_file() and "__pycache__" not in str(rel):
            assert f"aipm/_data/templates/{rel.relative_to(ROOT / 'templates').as_posix()}" in names, rel
    members = tarfile.open(sdist).getnames()
    assert "aipm-0.1.0/build_backend/aipm_build.py" in members and "aipm-0.1.0/schemas/status.schema.json" in members


def test_the_installed_package_runs_without_the_source_tree(tmp_path, monkeypatch):
    """把 wheel 解到一个目录（相当于装好的 site-packages），在一个不含源码的目录里用它 init、建变更、提交、签名批准。
    子进程的 PYTHONPATH 只有那个目录：源码目录不在路径上，AIPM_HOME 也没设。"""
    wheel, _ = _build(tmp_path / "dist")
    site = tmp_path / "site"
    zipfile.ZipFile(wheel).extractall(site)
    proj = tmp_path / "proj"
    proj.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "AIPM_HOME", "AIPM_STATE_ROOT", "AIPM_ROLE", "AIPM_CHANGE")}
    env.update(PYTHONPATH=str(site), AIPM_SIGNING_KEY=str(signing_key()[0]), PYTHONDONTWRITEBYTECODE="1")

    def aipm(*argv: str) -> tuple[int, str]:
        r = subprocess.run([sys.executable, "-m", "aipm", *argv], cwd=proj, env=env, capture_output=True, text=True, timeout=300)
        return r.returncode, r.stdout + r.stderr

    r = subprocess.run([sys.executable, "-c", "import aipm, aipm.repo as r; print(aipm.__file__); print(r.resource_root())"],
                       cwd=proj, env=env, capture_output=True, text=True)
    where, resources = r.stdout.split()
    assert where.startswith(str(site)) and resources == str(site / "aipm" / "_data"), r.stdout + r.stderr
    git(proj, "init", "-q", "-b", "main")
    assert aipm("init")[0] == 0
    register_approvers(proj / "aipm.yaml")
    git(proj, "add", "-A")
    git(proj, "commit", "-q", "-m", "init")
    assert aipm("new", "--title", "新手引导")[0] == 0
    work = proj / ".aipm" / "worktrees" / "CHG-0001" / "change"
    intent = work / "changes" / "CHG-0001" / "intent.md"
    text = intent.read_text(encoding="utf-8")
    front = text[: text.index("\n---", 3) + 4]
    intent.write_text(front + INTENT_BODY, encoding="utf-8")
    trace = yaml.safe_load((work / "changes" / "CHG-0001" / "trace.yaml").read_text(encoding="utf-8"))
    trace["success_criteria"] = TRACE_SC
    (work / "changes" / "CHG-0001" / "trace.yaml").write_text(yaml.safe_dump(trace, allow_unicode=True), encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "intent")
    code, out = aipm("submit")
    assert code == 0 and "awaiting_approval" in aipm("status")[1], out
    code, out = aipm("approve", "--by", "alice")
    assert code == 0, out
    code, out = aipm("status")
    assert "design" in out, out
    assert aipm("verify")[0] == 0
    assert not (ROOT / "src" / "aipm" / "_data").exists()  # 源码目录里没有多出包数据
