"""develop 阶段的编排：在临时目录里用真实的 git 仓库走完 worktree 创建、提交核对、合并和闸门。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from aipm import cli
from aipm.repo import spawn_fast

from conftest import PLAN_BODY, Workspace, cached_state

CHG = "CHG-0001"
ENV_VARS = ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_TASK", "AIPM_HOME", "AIPM_STATE_ROOT")
# 实现和测试都就位才算通过，用来代替真实的测试命令
TEST_COMMAND = "test -f src/onboarding/impl.txt && test -f tests/unit/onboarding/case.txt"


def git(root, *args: str) -> str:
    argv, fast = spawn_fast(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args])
    r = subprocess.run(argv, capture_output=True, text=True, **fast)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def commit_file(root: Path, rel: str, message: str, content: str = "x\n") -> None:
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)


class DevWorkspace(Workspace):
    def commit_all(self, message: str) -> None:
        """在变更的工作区里提交。配置（aipm.yaml、lanes.yaml）改在主检出里，不在这里，可能没有东西可提交。"""
        git(self.work, "add", "-A")
        if git(self.work, "status", "--porcelain"):
            git(self.work, "commit", "-q", "-m", message)

    def wt(self, role: str) -> Path:
        return self.root / ".aipm" / "worktrees" / self.change / role

    def as_role(self, monkeypatch, role: str | None) -> None:
        for var in ENV_VARS:
            monkeypatch.delenv(var, raising=False)
        if role:
            monkeypatch.setenv("AIPM_ROLE", role)
            monkeypatch.setenv("AIPM_CHANGE", self.change)
            monkeypatch.setenv("AIPM_STATE_ROOT", str(self.root))

    def finish_all_work(self, monkeypatch) -> None:
        """两个角色各自在工作区里完成任务并提交。"""
        commit_file(self.wt("dev"), "src/onboarding/impl.txt", "T-01 实现引导页")
        commit_file(self.wt("test"), "tests/unit/onboarding/case.txt", "T-02 跳转逻辑单测")
        for role, task in (("dev", "T-01"), ("test", "T-02")):
            self.as_role(monkeypatch, role)
            assert self.run("task", "done", task)[0] == 0
        self.as_role(monkeypatch, None)


@pytest.fixture
def dev(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    """一个已进入 develop 阶段、上游产物都已提交的变更。"""
    monkeypatch.chdir(tmp_path)
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    ws = DevWorkspace(tmp_path, capsys)

    def build():
        git(tmp_path, "init", "-q", "-b", "main")
        assert cli.main(["init"]) == 0
        config = tmp_path / "aipm.yaml"
        # 这里用退出码冒充测试命令，没有逐个用例的结果：明确放弃 V7。V7 自己的测试在 test_evidence.py
        config.write_text(config.read_text(encoding="utf-8").replace('test: ""', f"test: {json.dumps(TEST_COMMAND)}")
                          .replace("  skip: false", "  skip: true"), encoding="utf-8")
        git(tmp_path, "add", "-A")
        git(tmp_path, "commit", "-q", "-m", "init")
        assert cli.main(["new", "--title", "新手引导", "--by", "alice"]) == 0
        ws.to_architect_filled()

    cached_state("dev", tmp_path, build)
    return ws


@pytest.fixture
def started(dev) -> DevWorkspace:
    def build():
        dev.commit_all("上游文档")
        assert dev.run("submit")[0] == 0
        code, out = dev.run("develop", "start")
        assert code == 0, out

    cached_state("started", dev.root, build)
    return dev


# ---------- 进入 develop ----------

def test_entering_develop_requires_committed_upstream(dev):
    code, out = dev.run("submit")
    assert code == 2 and "必须已提交" in out and "tech-plan.md" in out
    assert dev.status()["stage"] == "architect"  # 没有推进

    dev.commit_all("上游文档")
    code, out = dev.run("submit")
    assert code == 0, out
    s = dev.status()
    assert s["stage"] == "develop" and s["baseline_commit"] == git(dev.work, "rev-parse", "HEAD")


def test_develop_start_refused_before_develop_stage(dev):
    code, out = dev.run("develop", "start")
    assert code == 2 and "不在 develop 阶段" in out


# ---------- 技术方案的条件审批 ----------

def submit_architect(dev) -> tuple[dict, str]:
    dev.commit_all("上游文档")
    code, out = dev.run("submit")
    assert code == 0, out
    return dev.status(), out


def test_plain_plan_is_auto_approved(dev):
    s, out = submit_architect(dev)
    assert (s["stage"], s["state"]) == ("develop", "in_progress")
    assert "无需人工审批" in out
    assert [a["artifact"] for a in s["approvals"]] == ["intent.md", "spec.md"]


def test_contract_change_requires_human_approval(dev):
    (dev.work / "contracts").mkdir(exist_ok=True)  # 空目录不进 git，工作区里没有它
    (dev.work / "contracts" / "schema.sql").write_text("CREATE TABLE t (id TEXT PRIMARY KEY);\n", encoding="utf-8")
    dev.review_clean()  # 契约改了，审查要重做
    code, out = dev.run("submit")  # 契约还没提交也算改动
    assert code == 0 and "修改了契约" in out and "contracts/schema.sql" in out
    s = dev.status()
    assert (s["stage"], s["state"]) == ("architect", "awaiting_approval")
    code, out = dev.run("status")
    assert "需要审批的原因：修改了契约" in out

    # 批准时同样要求上游已提交
    code, out = dev.run("approve", "--by", "alice")
    assert code == 2 and "必须已提交" in out
    dev.commit_all("上游文档")
    assert dev.run("approve", "--by", "alice")[0] == 0
    s = dev.status()
    assert s["stage"] == "develop" and s["approvals"][-1]["artifact"] == "tech-plan.md"
    assert s["approval_reasons"] == []


def test_rejected_plan_goes_back_and_is_rechecked(dev):
    (dev.work / "contracts").mkdir(exist_ok=True)  # 空目录不进 git，工作区里没有它
    (dev.work / "contracts" / "schema.sql").write_text("CREATE TABLE t (id TEXT PRIMARY KEY);\n", encoding="utf-8")
    dev.review_clean()
    assert dev.run("submit")[0] == 0
    assert dev.run("reject", "--by", "alice", "--reason", "不需要新表")[0] == 0
    assert (dev.status()["state"], dev.status()["approval_reasons"]) == ("in_progress", [])
    # 去掉契约改动后重新审查、重新提交，不再需要审批
    (dev.work / "contracts" / "schema.sql").unlink()
    dev.review_clean()
    s, out = submit_architect(dev)
    assert s["stage"] == "develop"


@pytest.mark.parametrize("old, new, expected", [
    ("| 新增引导页 | 是 |", "| 删除旧字段 | 否 |", "有不向后兼容的改动"),
    ("- 新增外部依赖或服务：无", "- 新增外部依赖或服务：Redis，用于缓存引导进度", "引入了新的外部依赖或服务（新增外部依赖或服务：Redis"),
])
def test_declared_risks_require_human_approval(dev, old, new, expected):
    body = PLAN_BODY.replace(old, new).replace("- 迁移步骤：", "- 迁移步骤：双写后切换").replace("- 回滚步骤：", "- 回滚步骤：切回")
    dev.write_body("tech-plan.md", body)
    dev.review_clean()
    s, out = submit_architect(dev)
    assert s["state"] == "awaiting_approval" and expected in out


def test_large_plans_and_unknown_conditions_require_approval(dev):
    lanes_file = dev.root / "lanes.yaml"  # 配置从主检出读
    text = lanes_file.read_text(encoding="utf-8")
    lanes_file.write_text(text.replace("{tasks_over: 8}", "{tasks_over: 1}"), encoding="utf-8")
    code, out = dev.run("submit")
    assert code == 0 and "方案规模较大（任务数 2 超过 1）" in out
    assert dev.run("reject", "--by", "alice", "--reason", "重来")[0] == 0

    # 写错的条件不能被当成“没命中”而放行
    lanes_file.write_text(text.replace("{tasks_over: 8}", "{task_over: 8}"), encoding="utf-8")
    code, out = dev.run("submit")
    assert code == 0 and "无法识别的条件 task_over" in out
    assert dev.status()["state"] == "awaiting_approval"


def test_rule_with_several_conditions_needs_all_of_them(dev):
    lanes_file = dev.root / "lanes.yaml"
    text = lanes_file.read_text(encoding="utf-8")
    lanes_file.write_text(text.replace("{tasks_over: 8}", "{tasks_over: 1, declared_breaking: true}"), encoding="utf-8")
    s, out = submit_architect(dev)
    assert s["stage"] == "develop"  # 任务数超了，但没有破坏性改动


# ---------- 工作区 ----------

def test_worktrees_are_isolated_and_start_from_baseline(started):
    baseline = started.status()["baseline_commit"]
    assert started.wt("dev").is_dir() and started.wt("test").is_dir()
    assert not started.wt("e2e").exists()  # 这个变更没有 e2e 任务
    for role in ("dev", "test"):
        assert git(started.wt(role), "rev-parse", "HEAD") == baseline
        assert git(started.wt(role), "branch", "--show-current") == f"wt/{CHG}/{role}"
        assert (started.wt(role) / "changes" / CHG / "tech-plan.md").is_file()  # 都能读到方案

    commit_file(started.wt("dev"), "src/onboarding/impl.txt", "T-01 实现")
    # test 的工作区里看不到实现代码
    assert not (started.wt("test") / "src" / "onboarding" / "impl.txt").exists()
    # 工作区不会被主检出当成未提交的改动
    assert ".aipm" not in git(started.root, "status", "--porcelain")
    # 再次运行不会重建
    code, out = started.run("develop", "start")
    assert code == 0 and "已存在" in out and "新建" not in out


def test_guard_reads_live_state_from_main_checkout_inside_a_worktree(started, monkeypatch):
    wt = started.wt("dev")
    # 状态不在代码分支上：工作区里没有任何一份 status.yaml，只能通过 AIPM_STATE_ROOT 读主检出的 .aipm/state/
    assert not (wt / "changes" / CHG / "status.yaml").exists() and not (wt / ".aipm").exists()

    monkeypatch.chdir(wt)
    started.as_role(monkeypatch, "dev")
    assert started.run("guard", "write", "--path", str(wt / "src/onboarding/impl.txt"))[0] == 0
    code, out = started.run("guard", "write", "--path", str(wt / "contracts/schema.sql"))
    assert code == 2 and "只读" in out
    code, out = started.run("guard", "write", "--path", str(started.root / "src/onboarding/impl.txt"))
    assert code == 2 and "请在你的工作区" in out
    assert started.run("guard", "write", "--path", str(started.dir / "change-requests/CR-001.yaml"))[0] == 2
    code, out = started.run("guard", "write", "--path", str(started.state_dir / "status.yaml"))
    assert code == 2 and "引擎状态" in out


def test_dev_cannot_write_tests_that_sit_inside_the_source_directory(started, monkeypatch):
    config = started.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace('  src: ["src/**"]', '  src: ["src/**", "tests/**"]'), encoding="utf-8")
    wt = started.wt("dev")
    monkeypatch.chdir(wt)
    started.as_role(monkeypatch, "dev")
    assert started.run("guard", "write", "--path", str(wt / "src/onboarding/impl.txt"))[0] == 0
    code, out = started.run("guard", "write", "--path", str(wt / "tests/unit/onboarding/a.txt"))
    assert code == 2 and "dev 不能修改测试" in out


# ---------- 任务状态 ----------

def test_task_status_updates_respect_roles(started, monkeypatch):
    started.as_role(monkeypatch, "test")
    code, out = started.run("task", "done", "T-01")
    assert code == 2 and "是 dev 的任务" in out
    code, out = started.run("task", "done", "T-77")
    assert code == 2 and "没有任务" in out

    monkeypatch.chdir(started.wt("dev"))  # 从工作区里运行，状态写到主检出
    started.as_role(monkeypatch, "dev")
    assert started.run("task", "start", "T-01")[0] == 0
    assert started.status()["tasks"]["T-01"]["status"] == "in_progress"
    code, out = started.run("task", "done", "T-01")
    assert code == 0 and "剩余：T-02" in out
    assert started.status()["tasks"]["T-01"]["status"] == "done"


# ---------- 合并 ----------

def test_full_develop_flow_to_deploy(started, monkeypatch):
    code, out = started.run("develop", "merge")
    assert code == 2 and "未完成的任务" in out

    started.finish_all_work(monkeypatch)
    assert "commands.test" not in str(started.check()["V2"])  # 配置了测试命令
    assert started.check()["V2"]["status"] == "fail"  # 合并前变更的工作区里还没有产出

    code, out = started.run("develop", "merge")
    assert code == 0, out
    assert (started.work / "src/onboarding/impl.txt").is_file()
    assert (started.work / "tests/unit/onboarding/case.txt").is_file()
    assert not (started.root / "src/onboarding/impl.txt").exists()  # 主检出不动

    checks = started.check()
    # 其余闸门都通过了，只差独立的代码审查（V10，审查报告 C1）：没审过出不了 develop
    assert {k: v["status"] for k, v in checks.items() if k.startswith("V")} == {**{f"V{i}": "pass" for i in range(1, 7)}, "V7": "skip", "V8": "skip",
                                                                                "V9": "pass", "V10": "fail"}
    assert started.run("submit")[0] == 1
    started.review_pass("code")
    assert started.check()["V10"]["status"] == "pass"
    code, out = started.run("submit")
    assert code == 0, out
    assert (started.status()["stage"], started.status()["state"]) == ("deploy", "in_progress")


def test_merge_is_idempotent(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    head = git(started.work, "rev-parse", "HEAD")
    code, out = started.run("develop", "merge")
    assert code == 0 and out.count("已合并过") == 2
    assert git(started.work, "rev-parse", "HEAD") == head
    # 每个角色合并进来的提交记在引擎状态里，不靠解析合并提交的标题
    assert started.status()["merged"] == {"dev": git(started.wt("dev"), "rev-parse", "HEAD"),
                                          "test": git(started.wt("test"), "rev-parse", "HEAD")}


@pytest.mark.parametrize("rel, message, expected", [
    ("src/onboarding/extra.txt", "补充实现", "没有任务 ID"),
    ("src/billing/invoice.txt", "T-01 顺手改了账单", "改了任务范围之外的文件：src/billing/invoice.txt"),
    ("src/onboarding/extra.txt", "T-02 用了别人的任务号", "不属于 dev 的任务"),
    ("src/onboarding/extra.txt", "T-42 不存在的任务", "引用了不存在的任务：T-42"),
    ("contracts/schema.sql", "T-01 改契约", "develop 期间被改动的上游文件：contracts/schema.sql"),
    (f"changes/{CHG}/spec.md", "T-01 改 spec", f"develop 期间被改动的上游文件：changes/{CHG}/spec.md"),
])
def test_merge_refuses_out_of_bounds_commits(started, monkeypatch, rel, message, expected):
    started.finish_all_work(monkeypatch)
    commit_file(started.wt("dev"), rel, message)
    head = git(started.work, "rev-parse", "HEAD")
    code, out = started.run("develop", "merge")
    assert code == 2 and expected in out
    assert git(started.work, "rev-parse", "HEAD") == head  # 一个分支都没合并


def test_merge_refuses_uncommitted_work_and_a_workspace_off_its_branch(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    (started.wt("dev") / "src/onboarding/wip.txt").write_text("x", encoding="utf-8")
    code, out = started.run("develop", "merge")
    assert code == 2 and "未提交的改动" in out
    (started.wt("dev") / "src/onboarding/wip.txt").unlink()

    git(started.work, "switch", "-q", "-c", "scratch")  # 有人在变更的工作区里切走了分支
    code, out = started.run("develop", "merge", "--change", CHG)
    assert code == 2 and f"没有停在 chg/{CHG} 上" in out and f"switch chg/{CHG}" in out
    git(started.work, "switch", "-q", f"chg/{CHG}")

    # 主检出在哪个分支、有什么未提交的改动，都和合并无关
    git(started.root, "switch", "-q", "-c", "scratch2")
    (started.root / "src").mkdir(exist_ok=True)
    (started.root / "src" / "unrelated.txt").write_text("x", encoding="utf-8")
    code, out = started.run("develop", "merge", "--change", CHG)
    assert code == 0, out


def test_conflicting_branches_are_rolled_back(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    # 主检出和 dev 分支改了同一个文件的同一处
    commit_file(started.wt("dev"), "src/onboarding/impl.txt", "T-01 改实现", "dev 的版本\n")
    commit_file(started.work, "src/onboarding/impl.txt", "T-01 变更分支上的改动", "变更分支的版本\n")
    head = git(started.work, "rev-parse", "HEAD")
    code, out = started.run("develop", "merge")
    assert code == 2 and "冲突" in out and "src/onboarding/impl.txt" in out
    assert git(started.work, "rev-parse", "HEAD") == head
    assert git(started.work, "status", "--porcelain", "--untracked-files=no") == ""


# ---------- 闸门 ----------

def test_gate_catches_commits_made_directly_on_the_change_branch(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    commit_file(started.work, "src/billing/invoice.txt", "顺手改一下")
    commit_file(started.work, "contracts/schema.sql", "T-01 改契约")
    checks = started.check()
    assert "没有任务 ID" in "\n".join(checks["V4"]["messages"])
    assert "contracts/schema.sql" in "\n".join(checks["V5"]["messages"])
    assert started.run("submit")[0] == 1


def test_engine_state_never_lands_on_the_change_branch(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    # 任务状态、合并记录都在状态分支上：变更的工作区没有要提交的东西，也就不会有不带任务 ID 的“记账”提交
    assert git(started.work, "status", "--porcelain") == "" and git(started.root, "status", "--porcelain") == ""
    assert git(started.state, "log", "-1", "--format=%s", "--", f"changes/{CHG}/status.yaml") == f"aipm develop merge：{CHG}"
    assert started.check()["V4"]["status"] == "pass"
    # 迁移时删除旧位置状态文件的那个提交没有任务 ID，也不算违规
    commit_file(started.work, f"changes/{CHG}/status.yaml", "旧版本留在代码分支上的状态文件", "stage: develop\n")
    git(started.work, "rm", "-q", f"changes/{CHG}/status.yaml")
    git(started.work, "commit", "-q", "-m", "引擎状态移到状态分支")
    assert started.check()["V4"]["status"] == "pass"


def test_undeclared_dependency_change_is_caught(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    assert started.check()["V6"]["status"] == "pass"
    commit_file(started.work, "package.json", "T-01 加个依赖", "{}\n")
    assert "package.json" in "\n".join(started.check()["V6"]["messages"])
    assert started.check()["V6"]["status"] == "fail"


def test_open_change_request_blocks_develop_exit(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    cr = started.state_dir / "change-requests" / "CR-001.yaml"
    cr.parent.mkdir(parents=True, exist_ok=True)
    cr.write_text("id: CR-001\nstatus: open\n", encoding="utf-8")
    assert "CR-001" in "\n".join(started.check()["V3"]["messages"])
    cr.write_text("id: CR-001\nstatus: rejected\n", encoding="utf-8")
    assert started.check()["V3"]["status"] == "pass"
