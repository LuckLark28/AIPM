"""“改动之前的代码”从这次变更开始写实现之前算（起点 origin_commit），退回上游再回到 develop 时不变（02-engine.md 第 6 节“起点和基准”）。

以前每次进入 develop 都把 baseline_commit 设成当时的 HEAD：L3 被同意、退回、重新批准再回到 develop 时，HEAD 已经有第一轮的实现，
V7 在“已经有实现”的代码上核对“改动之前应当失败”，保留下来的测试都被判成“在没有这次改动的代码上也全部通过”。
现在分成两个：起点（第一次进入 develop 时记下，之后只随合进来的主干移动）给所有“对照改动之前”的判断用；
baseline_commit（这一轮开发的基准）照旧每次进入 develop 重设，给工作区从哪里切出、V4、V5 用。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from aipm import evidence, history, workspace
from aipm.repo import Project
from test_cr_scope import SPEC_2, accept, back_to_develop, raise_l3, two  # noqa: F401
from test_deploy import set_config
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_dispatch import dispatch, done
from test_evidence import REAL, REPORT, TS_FILE

TS2_FILE = "tests/unit/finish/end.test.ts"  # TS-02 登记的文件
TS2_REAL = "test_ts02_end src/finish/end.txt\n"  # 依赖第一轮就做好的实现（src/finish/end.txt）
SPEC_FIXED = SPEC_2.replace("进入引导第一步", "进入引导第一步；已完成引导的用户不再进入")


def v7(ws) -> tuple[str, str]:
    status, messages = evidence.check(Project(ws.root).change(CHG))
    return status, "\n".join(messages)


@pytest.fixture
def first_round(two, monkeypatch):
    """第一轮：两条验收标准的实现和测试都做完了、合并进了变更的工作区，然后 dev 对 AC-1 提了 L3。"""
    ws = two
    set_config(ws, '  test_report: ""', f"  test_report: '{REPORT}'")
    set_config(ws, "  skip: true", "  skip: false")
    commit_file(ws.wt("dev"), "src/onboarding/impl.txt", "T-01 实现引导页")
    commit_file(ws.wt("dev"), "src/finish/end.txt", "T-03 结束跳转")
    commit_file(ws.wt("test"), "tests/unit/onboarding/case.txt", "T-02 跳转逻辑单测")
    commit_file(ws.wt("test"), TS_FILE, "T-02 跳转逻辑单测", REAL)
    commit_file(ws.wt("test"), TS2_FILE, "T-04 结束跳转单测", TS2_REAL)
    for role, task in (("dev", "T-01"), ("dev", "T-03"), ("test", "T-02"), ("test", "T-04")):
        done(ws, monkeypatch, role, task)
    code, out = ws.run("develop", "merge")
    assert code == 0, out
    assert (ws.work / "src/finish/end.txt").is_file()  # 第一轮的实现已经在变更的工作区里
    first = ws.status()
    raise_l3(ws, monkeypatch, tasks=())
    assert accept(ws)[0] == 0
    assert ws.status()["stage"] == "design"
    return ws, first


def test_kept_tests_are_checked_against_the_code_before_the_first_round(first_round, tmp_path_factory):
    """复现：L3 被同意、保留了 T-03、T-04（TS-02 的文件第一轮就写好了），重新批准后回到 develop，TS-02 过 V7。"""
    ws, first = first_round
    back_to_develop(ws, SPEC_FIXED)
    s = ws.status()
    assert (s["tasks"]["T-03"]["status"], s["tasks"]["T-04"]["status"], s["tasks"]["T-01"]["status"]) == ("done", "done", "pending")
    status, said = v7(ws)
    assert status == "pass", said
    # 这一轮的基准是现在的 HEAD（有第一轮的实现）；起点不变
    assert s["baseline_commit"] == git(ws.work, "rev-parse", "HEAD") != first["baseline_commit"]
    assert s["origin_commit"] == first["origin_commit"] == first["baseline_commit"]
    # 改动之前的代码里没有第一轮的实现，测试是现在的
    before = tmp_path_factory.mktemp("before") / "tree"
    assert evidence.without_the_change(Project(ws.root).change(CHG), before)
    assert not (before / "src/finish/end.txt").exists() and not (before / "src/onboarding/impl.txt").exists()
    assert (before / TS2_FILE).is_file()


def test_tests_inside_the_source_directory_are_not_taken_back_with_the_code(first_round, tmp_path_factory):
    """测试目录在源码目录里面：退回实现代码时测试还是现在的，也不算改过的实现。"""
    ws, _ = first_round
    back_to_develop(ws, SPEC_FIXED)
    config = ws.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace('  src: ["src/**"]', '  src: ["src/**", "tests/**"]'), encoding="utf-8")
    before, change = tmp_path_factory.mktemp("before") / "tree", Project(ws.root).change(CHG)
    assert "tests/**" in change.project.config["paths"]["src"] and evidence.without_the_change(change, before)
    assert (before / TS2_FILE).is_file() and not (before / "src/finish/end.txt").exists()
    assert set(evidence.changed_sources(change)) == {"src/onboarding/impl.txt", "src/finish/end.txt"}


def test_a_hollow_test_is_still_caught_after_coming_back(first_round):
    ws, _ = first_round
    back_to_develop(ws, SPEC_FIXED)
    commit_file(ws.work, TS_FILE, "T-02 改成恒真", "test_ts01_redirect -\n")
    status, said = v7(ws)
    assert status == "fail" and said.startswith("TS-01：") and "在没有这次改动的代码上也全部通过" in said
    assert "TS-02" not in said


def test_catching_up_with_trunk_while_back_upstream_moves_the_origin(first_round, tmp_path_factory):
    """退回期间引擎把主干合进来：改动之前的代码含主干新来的实现，不含这次变更的实现。只依赖主干新来的实现的测试仍是空洞的。"""
    ws, first = first_round
    commit_file(ws.root, "src/other/lib.txt", "别的变更已经发布的实现")
    trunk = git(ws.root, "rev-parse", "HEAD")
    [result] = dispatch(ws, "--change", CHG)[0]["results"]
    assert result["ok"] is True and "已把主干" in result["note"], result
    s = ws.status()
    assert s["origin_commit"] == trunk and s["stage"] == "design"  # 跟上主干时就移了，流转记录里看得到
    moved = [e for e in history.read(Project(ws.root)) if e["type"] == "update" and "origin_commit" in (e.get("fields") or {})]
    assert moved and moved[-1]["fields"]["origin_commit"]["to"] == trunk and trunk in moved[-1]["refs"]["commits"]
    back_to_develop(ws, SPEC_FIXED)
    assert ws.status()["origin_commit"] == trunk
    before = tmp_path_factory.mktemp("before") / "tree"
    assert evidence.without_the_change(Project(ws.root).change(CHG), before)
    assert (before / "src/other/lib.txt").is_file()
    assert not (before / "src/finish/end.txt").exists() and not (before / "src/onboarding/impl.txt").exists()
    status, said = v7(ws)
    assert status == "pass", said
    # 变异检查看的“这次改过的行”也不含主干带进来的文件
    assert set(evidence.changed_sources(Project(ws.root).change(CHG))) == {"src/onboarding/impl.txt", "src/finish/end.txt"}
    commit_file(ws.work, TS2_FILE, "T-04 只依赖主干的实现", "test_ts02_end src/other/lib.txt\n")
    status, said = v7(ws)
    assert status == "fail" and said.startswith("TS-02：") and "在没有这次改动的代码上也全部通过" in said


def test_a_manual_merge_of_trunk_is_picked_up_when_entering_develop(first_round):
    """人解决跟上主干的冲突时自己合并的主干：回到 develop 时按分叉点移起点。"""
    ws, _ = first_round
    commit_file(ws.root, "src/other/lib.txt", "别的变更已经发布的实现")
    trunk = git(ws.root, "rev-parse", "HEAD")
    git(ws.work, "merge", "--no-ff", "--no-edit", "main")
    back_to_develop(ws, SPEC_FIXED)
    assert ws.status()["origin_commit"] == trunk


def test_an_old_status_file_without_the_field_behaves_as_before(first_round):
    """没有 origin_commit 的旧状态文件：develop 里的判断照旧用 baseline_commit。"""
    ws, _ = first_round
    back_to_develop(ws, SPEC_FIXED)
    change = Project(ws.root).change(CHG)
    with change.locked_status() as s:
        s.pop("origin_commit")
    status, said = v7(ws)
    assert status == "fail" and "TS-02：在没有这次改动的代码上也全部通过" in said  # 和以前一样


def test_an_old_status_file_coming_back_uses_the_previous_baseline_as_origin(first_round):
    """旧状态文件退回期间升级了引擎：回到 develop 时，起点取上一轮的 baseline_commit（上一轮开始写实现之前）。"""
    ws, first = first_round
    change = Project(ws.root).change(CHG)
    with change.locked_status() as s:
        s.pop("origin_commit")
    back_to_develop(ws, SPEC_FIXED)
    assert ws.status()["origin_commit"] == first["baseline_commit"]
    assert v7(ws)[0] == "pass"


def test_a_change_that_never_went_back_keeps_one_commit(started):
    s = started.status()
    assert s["origin_commit"] == s["baseline_commit"] == git(started.work, "rev-parse", "HEAD")


def test_origin_does_not_follow_a_trunk_that_already_has_the_change(first_round):
    """主干已经包含起点（这个变更发布过又被回滚、重新打开）：分叉点上有这次变更自己的实现，起点不移。"""
    ws, first = first_round
    git(ws.root, "merge", "--no-ff", "--no-edit", f"chg/{CHG}")
    change = Project(ws.root).change(CHG)
    status = ws.status()
    assert workspace.follow_trunk(change, status) is None and status["origin_commit"] == first["origin_commit"]


def test_an_origin_that_is_itself_a_trunk_commit_still_follows_trunk(first_round):
    """直接从 develop 开始的通道，起点本身就是主干上的提交：主干当然包含它，这不说明变更发布过。
    合进新的主干之后起点照样移，别人的改动不算成这次变更的。"""
    ws, _ = first_round
    change = Project(ws.root).change(CHG)
    status = ws.status()
    status["origin_commit"] = start = git(ws.work, "merge-base", "HEAD", "main")  # 切出变更分支的那个主干提交
    assert workspace.follow_trunk(change, status) is None  # 还没有合进新的主干
    commit_file(ws.root, "src/other/lib.txt", "别的变更已经发布的实现")
    trunk = git(ws.root, "rev-parse", "HEAD")
    git(ws.work, "merge", "--no-ff", "--no-edit", "main")
    assert workspace.follow_trunk(change, status) and status["origin_commit"] == trunk != start
    # 这之后主干把这个变更也合了进去（发布过）：不再移
    git(ws.root, "merge", "--no-ff", "--no-edit", f"chg/{CHG}")
    commit_file(ws.root, "src/other/more.txt", "之后别的变更")
    git(ws.work, "merge", "--no-ff", "--no-edit", "main")
    assert workspace.follow_trunk(change, status) is None and status["origin_commit"] == trunk
