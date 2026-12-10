"""git 查询判定不了（超时、出错）时不能当成“没有”，更不能当成通过或跳过（审查报告 G6；02-engine.md 第 20 节）。

1. repo.git 把三种结果分开：有答案（含否定的回答）、不存在（不在仓库里、没有这个引用或路径）、判定不了（超时、出错）。
2. 对每个用到 git 的闸门各验证一次：把 git 换成“超时”“出错”，结果是失败，说明里写明是哪条查询、是超时还是出错，
   归属是人（gates.UNDETERMINED）。用到 git 的闸门是在正常的 git 下实际观察出来的，新增的闸门自动在内。
"""
from __future__ import annotations

import subprocess

import pytest

from aipm import checks, evidence, gates, repo
from aipm.repo import GitFailure, Project
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, dev, git, started  # noqa: F401
from test_evidence import REPORT, finish
from test_incident import FIX, incident_and_rollback, outage, scope_and_work  # noqa: F401


# ---------- 1. 三种结果分开 ----------

def test_absent_answers_are_none_and_failures_raise(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a")
    git(tmp_path, "add", "a.txt")
    git(tmp_path, "commit", "-q", "-m", "a")
    head = repo.git(tmp_path, "rev-parse", "HEAD")
    assert head and len(head) == 40
    outside = tmp_path.parent / "not-a-repo-here"
    outside.mkdir(exist_ok=True)
    assert repo.git(outside, "rev-parse", "HEAD") is None                          # 不在仓库里
    assert repo.git(tmp_path, "rev-parse", "--verify", "--quiet", "refs/heads/nope") is None  # 没有这个引用
    assert repo.git(tmp_path, "show", "HEAD:missing.txt") is None                  # 没有这个路径
    assert repo.git(tmp_path, "merge-base", "--is-ancestor", head, "refs/heads/main") == ""
    assert repo.git_show(tmp_path, "HEAD", "missing.txt") is None
    assert repo.git(tmp_path / "gone", "status") is None                           # 目录不在了

    def timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    monkeypatch.setattr(repo, "_spawn_git", timeout)
    with pytest.raises(GitFailure) as e:
        repo.git(tmp_path, "rev-parse", "HEAD")
    assert e.value.kind == "timeout" and "超时" in str(e.value) and "git rev-parse HEAD" in str(e.value)

    def broken(argv, **kw):
        return subprocess.CompletedProcess(argv, 128, "", "fatal: unable to read tree 1234abcd (object file is corrupt)")
    monkeypatch.setattr(repo, "_spawn_git", broken)
    with pytest.raises(GitFailure) as e:
        repo.git(tmp_path, "diff", "--name-only", "HEAD")
    assert e.value.kind == "error" and "出错" in str(e.value) and "corrupt" in str(e.value)

    def missing(argv, **kw):
        raise FileNotFoundError("git")
    monkeypatch.setattr(repo, "_spawn_git", missing)
    with pytest.raises(GitFailure):
        repo.git(tmp_path, "status")


def test_the_timeout_comes_from_the_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from aipm import cli
    assert cli.main(["init"]) == 0
    text = (tmp_path / "aipm.yaml").read_text(encoding="utf-8")
    (tmp_path / "aipm.yaml").write_text(text.replace("  timeout_seconds: 60", "  timeout_seconds: 7"), encoding="utf-8")
    seen = []
    real = repo._spawn_git
    monkeypatch.setattr(repo, "_spawn_git", lambda argv, **kw: (seen.append(kw["timeout"]), real(argv, **kw))[1])
    Project(tmp_path)
    repo.git(tmp_path, "status")
    assert seen[-1] == 7.0
    (tmp_path / "aipm.yaml").write_text(text, encoding="utf-8")
    Project(tmp_path)
    assert repo.GIT_TIMEOUT == 60.0


# ---------- 2. 每个用到 git 的闸门 ----------

def _every_gate():
    yield from ((g, getattr(gates, {"G0": "g0_structure", "G1": "g1_approved_unchanged", "G2": "g2_lane_fits",
                                    "G3": "g3_approvals_signed"}[g])) for g in gates.COMMON)
    for stage, fns in gates.STAGE_CHECKS.items():
        yield from ((gates.gate_id(f), f) for f in fns)


def _uses_git(change, fn, monkeypatch) -> bool:
    """正常的 git 下，这个闸门有没有用到 git 下结论。复用检查结果时的“干不干净”不算（那只决定要不要复用）。"""
    calls = []
    real = repo._spawn_git
    monkeypatch.setattr(repo, "_spawn_git", lambda argv, **kw: (calls.append(argv), real(argv, **kw))[1])
    monkeypatch.setattr(checks, "_state_of", lambda cwd: None)
    fn(gates.Context(change))
    monkeypatch.setattr(repo, "_spawn_git", real)
    return bool(calls)


def _check_all(change, monkeypatch, only=None) -> set[str]:
    covered = set()
    for gid, fn in _every_gate():
        if only and gid not in only:
            continue
        if not _uses_git(change, fn, monkeypatch):
            continue
        covered.add(gid)
        for kind, fake in (("timeout", lambda argv, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, kw["timeout"]))),
                           ("error", lambda argv, **kw: subprocess.CompletedProcess(argv, 128, "", "fatal: index file corrupt"))):
            monkeypatch.setattr(repo, "_spawn_git", fake)
            r = gates._timed(change, change.status["stage"], gid, fn, gates.Context(change))
            monkeypatch.setattr(repo, "_spawn_git", REAL)
            text = "".join(r.messages)
            assert r.status == "fail", f"{gid} 在 git {kind} 时是 {r.status}：{text}"
            assert "git 查询判定不了" in text and "git " in text, f"{gid}：{text}"
            assert ("超时" if kind == "timeout" else "出错") in text, f"{gid}：{text}"
            assert r.owned == {gates.UNDETERMINED: r.messages}, f"{gid} 的归属：{r.owned}"
    return covered


REAL = repo._spawn_git


@pytest.fixture
def merged(started, monkeypatch):
    ws = started
    set_config(ws, 'test_report: ""', f"test_report: '{REPORT}'")
    set_config(ws, "  skip: true", "  skip: false")
    finish(ws, monkeypatch, "test_ts01_redirect src/onboarding/impl.txt\n")
    assert ws.run("develop", "merge")[0] == 0
    return ws


def test_every_gate_that_uses_git_fails_when_git_times_out_or_errs(deploying, monkeypatch):
    change = Project(deploying.root).change(CHG)
    covered = _check_all(change, monkeypatch)
    # 不是空转：通道、契约的兼容性、提交核对、AI 配置、发布方案这些闸门确实用到了 git
    assert {"G2", "A5", "V4", "V5", "V6", "R3", "R5"} <= covered, covered


def test_develop_evidence_gates_fail_when_git_fails(merged, monkeypatch):
    """V7（改动之前的代码）、V8（以前交付的测试被改过：让它有一条）。"""
    change = Project(merged.root).change(CHG)
    monkeypatch.setattr(evidence, "delivered_tests", lambda c: [{"change": "CHG-0000", "id": "TS-01", "path": "tests/unit/onboarding/old.txt"}])
    covered = _check_all(change, monkeypatch, only={"V7", "V8"})
    assert covered == {"V7", "V8"}


def test_the_reproduction_gate_fails_when_git_fails(outage, monkeypatch):
    """V9：事故的修复在出问题的提交上核对复现测试。"""
    incident_and_rollback(outage)
    f = scope_and_work(outage, monkeypatch)
    assert f.run("develop", "merge", "--change", FIX)[0] == 0
    change = Project(outage.root).change(FIX)
    assert _check_all(change, monkeypatch, only={"V9"}) == {"V9"}


def test_g2_in_a_repository_without_the_trunk_fails_instead_of_skipping(deploying):
    set_config(deploying, "base_branch: main", "base_branch: trunk-that-does-not-exist")
    change = Project(deploying.root).change(CHG)
    r = gates.g2_lane_fits(gates.Context(change))
    assert r.status == "fail" and "trunk-that-does-not-exist" in r.messages[0]


def test_a_whole_gate_run_with_git_down_never_passes(deploying, monkeypatch):
    change = Project(deploying.root).change(CHG)
    monkeypatch.setattr(repo, "_spawn_git", lambda argv, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 1)))
    results = gates.run(change, "deploy")
    assert not gates.passed(results)
    assert all(r.status != "skip" for r in results if r.id in ("G2", "R3", "R5"))


# ---------- 3. 回滚途中 git 判定不了：是回滚失败，不是悄悄停下 ----------

def test_a_git_failure_while_reading_the_rollback_plan_is_a_failed_rollback_not_a_silent_stop(deploying, monkeypatch):
    """事故已经判定，回滚之前读被确认的发布方案时 git 超时。错误不能直接冒出去：那样事故记着、回滚没做，
    之后的探测看到“这次事故已经处置过”就不再回滚，也没有人被叫到。要记成回滚失败，发起紧急处理，交给人。"""
    from test_health import break_production, check, go_live
    from test_release import log

    ws = deploying
    go_live(ws, cache=True)
    released = ws.status()["releases"][0]["at"][:10]
    assert check(ws, f"{released}T23:50:00Z")[0] == 0
    break_production(ws)
    assert check(ws, f"{released}T23:51:00Z")[0] == 1

    def fake(argv, **kw):
        if "show" in argv and any("deploy-plan.yaml" in a for a in argv):
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return REAL(argv, **kw)
    monkeypatch.setattr(repo, "_spawn_git", fake)
    code, r = check(ws, f"{released}T23:52:00Z")
    monkeypatch.setattr(repo, "_spawn_git", REAL)
    said = "\n".join(r["notes"])
    assert code == 1 and "回滚失败" in said and "git 查询判定不了" in said and "紧急变更" in said, said
    assert r["incident"]["rollback"]["ok"] is False and r["incident"]["rollback"]["urgent"]["hotfix"]
    assert log(ws)[-1] != "rolled-back"                      # 回滚命令确实没有执行，记录里如实写着失败
    last = ws.status()["releases"][-1]
    assert (last["action"], last["ok"]) == ("rollback", False) and "回滚命令没有执行" in last["detail"]
    from aipm import incident
    record = incident.load(Project(ws.root), r["incident"]["signal"])
    assert record["outcome"] == "handed_to_human" and record["cause"] == "rollback_failed", record


def test_an_engine_error_in_the_middle_of_a_rollback_still_hands_the_incident_to_a_person(deploying, monkeypatch):
    """回滚途中引擎自己出错（这里让记录发布动作这一步出错）：事故要记成回滚失败、交给人，不能只留一行错误。"""
    from aipm import cli, incident
    from aipm.repo import AipmError
    from test_health import break_production, check, go_live

    ws = deploying
    go_live(ws, cache=True)
    released = ws.status()["releases"][0]["at"][:10]
    assert check(ws, f"{released}T23:50:00Z")[0] == 0
    break_production(ws)
    assert check(ws, f"{released}T23:51:00Z")[0] == 1
    monkeypatch.setattr(cli, "_rollback", lambda *a, **kw: (_ for _ in ()).throw(AipmError("状态写不了")))
    code, r = check(ws, f"{released}T23:52:00Z")
    said = "\n".join(r["notes"])
    assert code == 1 and "回滚没有做完" in said and "状态写不了" in said, said
    assert r["incident"]["rollback"]["ok"] is False
    record = incident.load(Project(ws.root), r["incident"]["signal"])
    assert record["outcome"] == "handed_to_human" and record["cause"] == "rollback_failed", record


def test_a_git_failure_while_cleaning_up_after_the_rollback_does_not_turn_it_into_a_failure(deploying, monkeypatch):
    """回滚命令执行成功之后，清理临时工作区的 git 超时：回滚照样算成功（它确实执行了），不能记成回滚失败、另开紧急变更。"""
    from test_health import break_production, check, go_live
    from test_release import log

    ws = deploying
    go_live(ws, cache=True)
    released = ws.status()["releases"][0]["at"][:10]
    assert check(ws, f"{released}T23:50:00Z")[0] == 0
    break_production(ws)
    assert check(ws, f"{released}T23:51:00Z")[0] == 1
    seen = []

    def fake(argv, **kw):
        if "worktree" in argv and "remove" in argv:
            seen.append(argv)
            if len(seen) == 2:  # 第一次是执行之前的清理，第二次是执行之后的
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return REAL(argv, **kw)
    monkeypatch.setattr(repo, "_spawn_git", fake)
    code, r = check(ws, f"{released}T23:52:00Z")
    monkeypatch.setattr(repo, "_spawn_git", REAL)
    said = "\n".join(r["notes"])
    assert len(seen) >= 2 and log(ws)[-1] == "rolled-back"
    assert r["incident"]["rollback"]["ok"] is True and "回滚后服务恢复可用" in said and "紧急变更" not in said, said
    last = [x for x in ws.status()["releases"] if x["action"] == "rollback"][-1]
    assert last["ok"] is True
