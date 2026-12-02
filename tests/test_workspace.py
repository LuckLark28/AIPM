"""每个变更一个工作区：主检出不动、多个变更并行、先后发布时跟上主干、关闭和取消时清理、关闭后文档仍读得到。"""
from __future__ import annotations

import json
import sys

import yaml

from aipm import cli, lanes
from aipm.repo import Project
from conftest import PLAN_BODY, TRACE_REST
from test_deploy import set_config, write_release_plan, deploying  # noqa: F401
from test_develop import CHG, TEST_COMMAND, DevWorkspace, commit_file, dev, git, started  # noqa: F401
from test_dispatch import AIPM, calls, dispatch, planned, use_agents, worker
from test_lanes import repo

OTHER = "CHG-0002"
# 项目的发布脚本：把主干快进到被确认的提交。主干检出在哪个工作区，就在那里快进，那个工作区和主干对得上
FF_DEPLOY = """#!/bin/sh
set -eu
new="$AIPM_RELEASE_COMMIT"
old=$(git rev-parse refs/heads/main)
git merge-base --is-ancestor "$old" "$new" || { echo "主干前进了，不能快进" >&2; exit 1; }
where=$(git worktree list --porcelain | awk '/^worktree /{w=substr($0,10)} $0=="branch refs/heads/main"{print w}')
if [ -n "$where" ]; then git -C "$where" merge -q --ff-only "$new"; else git update-ref refs/heads/main "$new" "$old"; fi
"""
FF_SCRIPTS = {"deploy.sh": FF_DEPLOY, "health.sh": "#!/bin/sh\ntrue\n", "rollback.sh": "#!/bin/sh\ntrue\n"}


def main_checkout(root) -> tuple:
    """主检出的样子：在哪个分支、停在哪个提交、有哪些未提交的改动。"""
    return git(root, "branch", "--show-current"), git(root, "rev-parse", "HEAD"), git(root, "status", "--porcelain")


def ff_release_plan(ws) -> None:
    """发布方案引用真的会移动主干的脚本，写在变更的工作区里并提交。"""
    write_release_plan(ws, ws.change)
    for name, body in FF_SCRIPTS.items():
        (ws.work / "scripts" / "release" / name).write_text(body, encoding="utf-8")
    ws.commit_all("发布方案")


def branches(root, pattern: str) -> list[str]:
    return git(root, "for-each-ref", "--format=%(refname:lstrip=2)", pattern).split()


# ---------- 主检出不动 ----------

def test_main_checkout_is_untouched_from_creation_to_close(tmp_path, monkeypatch, capsys):
    repo(tmp_path, monkeypatch)
    set_config(DevWorkspace(tmp_path, capsys), 'command: ""                # 例如 "scripts/metric.sh {query}"', 'command: "echo 0.4"')
    commit_file(tmp_path, "notes.txt", "指标来源和一个无关的文件", "原样\n")
    # 主检出停在主干上，还有和变更无关的未提交改动
    (tmp_path / "notes.txt").write_text("主检出里没提交的改动\n", encoding="utf-8")
    (tmp_path / "scratch.txt").write_text("未跟踪的文件\n", encoding="utf-8")
    before = main_checkout(tmp_path)

    assert cli.main(["new", "--title", "新手引导", "--by", "alice"]) == 0
    ws = DevWorkspace(tmp_path, capsys)
    ws.to_architect_filled()
    ws.commit_all("上游文档")
    assert ws.run("submit")[0] == 0 and ws.run("develop", "start")[0] == 0
    ws.finish_all_work(monkeypatch)
    assert ws.run("develop", "merge")[0] == 0
    ws.review_pass("code")  # develop 出口的独立代码审查（审查报告 C1）
    assert ws.run("submit")[0] == 0
    ff_release_plan(ws)
    assert ws.run("submit")[0] == 0 and ws.run("approve", "--by", "alice")[0] == 0
    assert main_checkout(tmp_path) == before  # 到发布之前，主检出的分支、提交和未提交的改动都没被动过
    assert list((tmp_path / "changes").iterdir()) == [] and not (tmp_path / "src").exists()  # 文档和代码都不在主检出里

    approved = ws.status()["approvals"][-1]["commit"]
    code, out = ws.run("deploy", "run", "--by", "alice")
    assert code == 0, out
    # 发布脚本把主干快进到被确认的提交：主检出还在主干上，和主干对得上，无关的改动还在
    branch, head, dirty = main_checkout(tmp_path)
    assert (branch, head, dirty) == ("main", approved, before[2])
    assert (tmp_path / "src/onboarding/impl.txt").is_file()

    code, out = ws.run("monitor", "run", "--at", "2099-01-01T00:00:00Z")
    assert code == 0 and "变更已关闭" in out and f"已清理 {CHG} 的工作区和角色分支" in out
    assert ws.status()["state"] == "done" and main_checkout(tmp_path) == (branch, head, dirty)
    # 关闭了：工作区、角色分支、已进主干的变更分支都清理掉
    assert not (tmp_path / ".aipm" / "worktrees" / CHG).exists()
    assert branches(tmp_path, "refs/heads/wt/") == [] and branches(tmp_path, "refs/heads/chg/") == []
    assert git(tmp_path, "worktree", "list").count("\n") == 1  # 只剩主检出和状态分支
    # 文档仍然读得到：随发布进了主干
    change = Project(tmp_path).change(CHG)
    assert [t["id"] for t in change.trace["tests"]] == ["TS-01"] and "新手引导" in change.read("intent.md")
    assert ws.run("status", "--change", CHG)[0] == 0


# ---------- 多个变更并行 ----------

# reviewer 逐条给“满足”（审查报告 C1、C2：技术方案、代码都按所在的阶段），审完、没有意见，提交出阶段
REVIEW = f"{AIPM} review verdict AC-1 pass --evidence trace.yaml && {AIPM} review done && {AIPM} submit"


def second_change_in_review(a, monkeypatch) -> DevWorkspace:
    """在 a（CHG-0001，develop）进行的同时，CHG-0002 走到技术方案等审查。人在它的工作区里推进它，主检出不用切换。"""
    assert a.run("new", "--title", "第二个", "--by", "alice")[0] == 0
    b = DevWorkspace(a.root, a.capsys, OTHER)
    monkeypatch.chdir(b.work)  # 不带 --change：命令按所在的工作区找到变更
    b.to_architect()
    b.write_trace(**TRACE_REST)
    b.write_body("tech-plan.md", PLAN_BODY)
    b.commit_all("技术方案")
    restore = b.as_role_env("architect")
    try:
        assert b.run("review", "request", "--change", OTHER)[0] == 0
    finally:
        restore()
    monkeypatch.chdir(a.root)
    return b


def test_two_changes_advance_in_the_same_round_without_affecting_each_other(started, monkeypatch):
    a = started
    b = second_change_in_review(a, monkeypatch)
    assert sorted(planned(a)) == [(CHG, "dev", "完成任务 T-01"), (CHG, "test", "完成任务 T-02"), (OTHER, "reviewer", "审查技术方案")]

    # 一个变更改了敏感路径：只有它被升级通道，另一个照常
    (b.work / "src" / "auth").mkdir(parents=True)
    (b.work / "src" / "auth" / "session.ts").write_text("x\n", encoding="utf-8")
    jobs = planned(a)
    assert (OTHER, None) in [(c, r) for c, r, _ in jobs] and (CHG, "dev", "完成任务 T-01") in jobs
    assert a.run("lane", "verify", "--change", CHG)[0] == 0
    (b.work / "src" / "auth" / "session.ts").unlink()

    # 一个变更改了契约：只算它的改动，另一个看不到
    (b.work / "contracts").mkdir()
    (b.work / "contracts" / "schema.sql").write_text("CREATE TABLE t (id TEXT);\n", encoding="utf-8")
    project = Project(a.root)
    assert "contracts/schema.sql" in lanes.changed_since_base(project.change(OTHER))
    assert "contracts/schema.sql" not in lanes.changed_since_base(project.change(CHG))
    assert any("修改了契约" in r for r in lanes.triggered(project.change(OTHER), "architect"))
    assert lanes.triggered(project.change(CHG), "architect") == [] and a.check()["G2"]["status"] == "pass"
    (b.work / "contracts" / "schema.sql").unlink()

    # 一个变更的已批准文档被改：只有它停下
    spec = b.dir / "spec.md"
    approved = spec.read_text(encoding="utf-8")
    spec.write_text(approved + "\n悄悄加的一句\n", encoding="utf-8")
    jobs = planned(a)
    assert not [j for j in jobs if j[0] == OTHER] and (CHG, "dev", "完成任务 T-01") in jobs
    spec.write_text(approved, encoding="utf-8")

    # 同一轮里推进两个变更：a 的两个开发角色在各自的工作区，b 的 reviewer 在 b 的工作区
    use_agents(a, {"dev": worker("T-01", "src/onboarding/impl.txt"), "test": worker("T-02", "tests/unit/onboarding/case.txt"),
                   "reviewer": REVIEW})
    first = dispatch(a)[0]
    assert sorted((r["change_id"], r["role"]) for r in first["results"]) == [(CHG, "dev"), (CHG, "test"), (OTHER, "reviewer")]
    assert all(r["ok"] and r["progressed"] for r in first["results"])
    where = {(c[0], c[1]): c[2] for c in calls(a)}
    assert where[("reviewer", OTHER)] == str(b.work) and where[("dev", CHG)] == str(a.wt("dev"))
    assert (b.status()["stage"], a.status()["stage"]) == ("develop", "develop")

    # 下一轮：引擎合并 a 的产出、为 b 建工作区，各在各的工作区里
    second = dispatch(a)[0]
    assert sorted((j["change_id"], j["action"]) for j in second["jobs"]) == [(CHG, "merge_submit"), (OTHER, "start")]
    assert all(r["ok"] or r.get("handed_off") for r in second["results"])
    assert (a.work / "src/onboarding/impl.txt").is_file() and not (b.work / "src/onboarding/impl.txt").exists()
    # a 的其余闸门都通过了：引擎请独立的代码审查（审查报告 C1），reviewer 在 a 的工作区里审；
    # 它审完运行的 aipm submit 重新过 develop 的全部闸门，出阶段
    assert [(j["role"], j["cwd"]) for j in dispatch(a, "--change", CHG)[0]["jobs"]] == [("reviewer", str(a.work))]
    assert a.status()["stage"] == "deploy" and set(a.status()["merged"]) == {"dev", "test"} and "merged" not in b.status()
    assert b.status()["baseline_commit"] == git(b.work, "rev-parse", "HEAD") != git(a.work, "rev-parse", "HEAD")
    assert b.wt("dev").is_dir() and git(a.root, "branch", "--show-current") == "main"


# ---------- 先后发布：后发布的先跟上主干 ----------

def hotfix_released_first(a, monkeypatch, files: dict[str, str]) -> DevWorkspace:
    """在 a 等待发布的时候，一个紧急修复（CHG-0002）先走完并发布，主干前进。"""
    scope = sorted({f.split("/")[0] + "/" + f.split("/")[1] + "/**" for f in files if f.startswith("src/")})
    assert a.run("new", "--title", "紧急修复", "--lane", "hotfix", "--origin", "incident", "--rollback", "attempted",
                 "--scope", scope[0], "--test-path", "tests/unit/orders/page.test.ts", "--by", "alice")[0] == 0
    b = DevWorkspace(a.root, a.capsys, OTHER)
    b.commit_all("hotfix 文档")
    hot = ["--change", OTHER]
    assert b.run("develop", "start", *hot)[0] == 0
    for rel, body in files.items():
        commit_file(b.wt("dev"), rel, "T-01 修复", body)
    commit_file(b.wt("test"), "tests/unit/orders/page.test.ts", "T-02 回归测试")
    for role, task in (("dev", "T-01"), ("test", "T-02")):
        b.as_role(monkeypatch, role)
        assert b.run("task", "done", task)[0] == 0
    b.as_role(monkeypatch, None)
    assert b.run("develop", "merge", *hot)[0] == 0
    b.review_pass("code")  # develop 出口的独立代码审查（审查报告 C1）
    assert b.run("submit", *hot)[0] == 0
    ff_release_plan(b)
    assert b.run("submit", *hot)[0] == 0 and b.run("approve", *hot, "--by", "alice")[0] == 0
    code, out = b.run("deploy", "run", *hot, "--by", "alice")
    assert code == 0 and f"已清理 {OTHER} 的工作区和角色分支" in out, out  # hotfix 在确认时就完成了，发布进主干后清理
    assert git(a.root, "rev-parse", "main") == b.status()["approvals"][-1]["commit"]
    return b


def waiting_for_release(deploying):
    """CHG-0001 等发布：测试命令换成不看具体文件的（两个变更的文件不同），发布方案换成真的移动主干的。"""
    set_config(deploying, f"test: {json.dumps(TEST_COMMAND)}", 'test: "true"')
    ff_release_plan(deploying)
    assert deploying.run("submit", "--change", CHG)[0] == 0
    return deploying


def test_later_release_catches_up_with_trunk_before_it_is_approved(deploying, monkeypatch):
    a = waiting_for_release(deploying)
    hotfix_released_first(a, monkeypatch, {"src/orders/page.ts": "修复\n"})
    code, out = a.run("approve", "--change", CHG, "--by", "alice")
    assert code == 2 and "主干 main 在这个变更切出之后又前进了" in out and "aipm dispatch" in out

    # 引擎自己把主干合进来、重新过 deploy 闸门，不启动任何角色；仍然等人确认
    [job] = dispatch(a, "--dry-run", "--change", CHG)[0]["jobs"]
    assert (job["action"], job["role"]) == ("catch_up", None)
    [result] = dispatch(a, "--change", CHG)[0]["results"]
    assert result["ok"] and "已把主干 main" in result["note"] and "重新过 deploy 阶段的闸门：全部通过" in result["note"]
    assert a.status()["state"] == "awaiting_approval" and calls(a) == []
    assert (a.work / "src/orders/page.ts").is_file()

    assert a.run("approve", "--change", CHG, "--by", "alice")[0] == 0
    code, out = a.run("deploy", "run", "--change", CHG, "--by", "alice")
    assert code == 0, out
    assert git(a.root, "show", "main:src/orders/page.ts") == "修复" and git(a.root, "show", "main:src/onboarding/impl.txt") == "x"


def test_catching_up_with_a_conflict_pauses_and_names_the_files(deploying, monkeypatch):
    a = waiting_for_release(deploying)
    hotfix_released_first(a, monkeypatch, {"src/onboarding/impl.txt": "紧急修复的版本\n"})  # 和 a 改了同一个文件
    before = git(a.work, "rev-parse", "HEAD")
    [result] = dispatch(a, "--change", CHG)[0]["results"]
    assert result["ok"] is False and result["paused"] is True
    s = a.status()
    assert s["state"] == "blocked" and "跟上主干时合并不了" in s["blocked_reason"] and "src/onboarding/impl.txt" in s["blocked_reason"]
    # 合并已撤销，工作区干净；没有启动任何角色去空转
    assert git(a.work, "rev-parse", "HEAD") == before and git(a.work, "status", "--porcelain") == "" and calls(a) == []
    assert "git merge main" in yaml.safe_load((a.state / "signals" / "SIG-0002.yaml").read_text(encoding="utf-8"))["summary"]

    # 人在变更的工作区里解决冲突，然后恢复：不再落后，照常往下走
    git(a.work, "merge", "-q", "-X", "ours", "main")
    assert a.run("resume", "--change", CHG, "--reason", "冲突已解决", "--by", "alice")[0] == 0
    # deploy 阶段的闸门都通过了：引擎自己提交出阶段（转给人确认），不再启动 releaser
    assert [(j["role"], j["action"]) for j in dispatch(a, "--dry-run", "--change", CHG)[0]["jobs"]] == [(None, "submit")]


# ---------- 取消时清理 ----------

def test_cancel_removes_workspaces_and_says_where_the_work_went(started, monkeypatch):
    started.finish_all_work(monkeypatch)
    assert started.run("develop", "merge")[0] == 0
    commit_file(started.wt("dev"), "src/onboarding/more.txt", "T-01 还没合并的改动")
    unmerged = git(started.wt("dev"), "rev-parse", "HEAD")
    (started.wt("test") / "tests/unit/onboarding/wip.txt").write_text("x", encoding="utf-8")

    code, out = started.run("cancel", "--reason", "需求取消", "--by", "alice")
    assert code == 0 and f"已清理 {CHG} 的工作区和角色分支" in out
    assert f"变更分支 chg/{CHG} 保留" in out and "不在主干上的提交" in out
    assert f"wt/{CHG}/dev 上有没合并进变更分支的提交" in out and unmerged[:10] in out
    assert "test 的工作区里没提交的改动已随工作区删除：tests/unit/onboarding/wip.txt" in out
    assert not (started.root / ".aipm" / "worktrees" / CHG).exists() and branches(started.root, "refs/heads/wt/") == []
    assert branches(started.root, "refs/heads/chg/") == [f"chg/{CHG}"]  # 合并进来的产出和文档都在上面
    # 已取消的变更的文档从保留的分支上读
    assert Project(started.root).change(CHG).trace["tasks"][0]["id"] == "T-01"
    assert git(started.root, "show", f"chg/{CHG}:src/onboarding/impl.txt") == "x"


def test_cancelling_a_change_with_nothing_of_its_own_deletes_its_branch(dev):
    assert dev.run("new", "--title", "空的", "--by", "alice")[0] == 0
    code, out = dev.run("cancel", "--change", OTHER, "--reason", "不做了", "--by", "alice")
    assert code == 0 and f"变更分支 chg/{OTHER} 上的提交都已在主干 main 上，分支已删除" in out
    assert branches(dev.root, f"refs/heads/chg/{OTHER}") == [] and not (dev.root / ".aipm" / "worktrees" / OTHER).exists()


# ---------- 配置只从主检出读；工作区丢了能找回 ----------

def test_config_edited_inside_a_workspace_does_not_change_the_engine(started, monkeypatch):
    for where in (started.work, started.wt("dev")):  # 角色在自己的工作区里改了配置（守卫拦不住 shell）
        config = where / "aipm.yaml"
        config.write_text(config.read_text(encoding="utf-8").replace('dev:\n    write: ["@src"]', 'dev:\n    write: ["**"]')
                          .replace(json.dumps(TEST_COMMAND), '"true"'), encoding="utf-8")
        rules = where / "lanes.yaml"
        rules.write_text(rules.read_text(encoding="utf-8").replace("min_lane: critical", "min_lane: feature"), encoding="utf-8")

    monkeypatch.chdir(started.wt("dev"))
    started.as_role(monkeypatch, "dev")
    code, out = started.run("guard", "write", "--path", str(started.wt("dev") / "contracts/schema.sql"))
    assert code == 2 and "只读" in out  # 权限仍按主检出里的配置
    started.as_role(monkeypatch, None)

    monkeypatch.chdir(started.work)  # 人在变更的工作区里运行命令，配置同样从主检出读
    v2 = started.check()["V2"]
    assert v2["status"] == "fail" and TEST_COMMAND in v2["messages"][0]
    commit_file(started.work, "src/auth/session.ts", "T-01 顺手改了登录")
    assert json.loads(started.run("lane", "verify", "--json")[1])["required"] == "critical"


def test_lost_workspace_is_checked_out_again_from_its_branch(started, capsys):
    git(started.root, "worktree", "remove", "--force", str(started.work))
    code, out = started.run("check", "--change", CHG)
    assert "已从分支 chg/CHG-0001 重新检出" in out and "tech-plan.md 不存在" not in out
    assert (started.dir / "tech-plan.md").is_file() and git(started.work, "branch", "--show-current") == f"chg/{CHG}"
