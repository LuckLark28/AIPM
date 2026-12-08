"""agent 会话里的 Bash 命令和读文件工具：执行之前由引擎判定，默认拒绝（aipm guard bash、aipm guard read）。

每一条限制都有绕过的尝试，也核对正常工作需要的命令都能通过。"""
from __future__ import annotations

import io
import json
import os

import pytest

from aipm import cli, guard
from aipm.repo import Project
from conftest import cached_state
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401

IMPL, CASE = "src/onboarding/impl.txt", "tests/unit/onboarding/case.txt"


@pytest.fixture
def merged(started, monkeypatch):
    """dev 写了实现、test 写了测试，引擎把两边合并进了变更分支。test 的工作区里仍然没有实现。"""
    def build():
        started.finish_all_work(monkeypatch)
        code, out = started.run("develop", "merge")
        assert code == 0, out
        config = started.root / "aipm.yaml"
        text = config.read_text(encoding="utf-8")
        config.write_text(text.replace("    dev: []                      # 例如", '    dev: ["python3 -m pytest"]  # 例如')
                          .replace("    test: []                     # test、e2e", '    test: ["python3 -m pytest"]  # test、e2e'),
                          encoding="utf-8")

    cached_state("bash-guard-merged", started.root, build)
    return started


def who(ws, role: str, cwd=None, change: str | None = CHG) -> guard.Who:
    work = ws.wt(role) if role in ("dev", "test", "e2e") else ws.work
    return guard.Who(Project(ws.root), role, change, None, work, cwd or work)


def no(ws, role: str, command: str, **kw) -> str:
    reason = guard.decide_bash(who(ws, role, **kw), command)
    assert reason is not None, f"{role} 不应该能运行：{command}"
    return reason


def ok(ws, role: str, command: str, **kw) -> None:
    reason = guard.decide_bash(who(ws, role, **kw), command)
    assert reason is None, f"{role} 应该能运行 {command}：{reason}"


# ---------- 正常工作需要的命令 ----------

def test_everyday_commands_in_the_own_workspace_pass(merged):
    t = merged
    for command in ("git status", "git status --porcelain", "git diff", "git diff --cached", "git diff HEAD~1 -- tests/unit",
                    "git log --oneline -5", "git log --format='%H %s' -n 3", "git show HEAD", "git show --stat HEAD",
                    "git add -A", "git add tests/unit/onboarding/case.txt", "git commit -m 'T-02 补充断言'",
                    "git commit -am 'T-02 改'", "git rev-parse HEAD", "git branch --show-current", "git ls-files",
                    "git grep main", "git restore --staged tests/unit/onboarding/case.txt", "git log -- tests/unit",
                    "aipm task start T-02", "aipm task done T-02", "aipm status", "aipm check", "aipm cr list",
                    "aipm cr new --target spec --task T-02 --touches 'changes/CHG-0001/spec.md' --claim 'x' --evidence 'spec.md::y' --proposed z",
                    "aipm test result TS-01 fail", "aipm review show", "python3 -m pytest -q tests", "python3 -m pytest tests 2>&1",
                    "git status > /dev/null", "cd ./tests && git status", f"cd {t.wt('test')} && git log -1", "pwd", "echo 好了",
                    "git status && git diff", "git log --oneline | git status", "git diff --stat; git status",
                    "git log --grep='修复' --author=agent", "git log -p wt/CHG-0001/test^!", "git rev-parse --show-toplevel",
                    "aipm inbox", "aipm inbox --json", "aipm metrics --json --since 2026-01-01", "aipm config get",
                    "aipm config get approvals.approvers --json"):
        ok(t, "test", command)


def test_recovery_steps_the_engine_teaches_still_work(merged):
    t = merged
    wt = t.wt("test")
    mine = git(wt, "rev-parse", "HEAD")
    commit_file(wt, CASE, "T-02 再改一次", "y\n")
    ok(t, "test", f"git rebase --onto {mine}~1 {mine}")                 # 拿掉还没合并的提交
    ok(t, "test", f"git checkout {mine} -- {CASE}")                     # 从自己的提交取回范围内的文件
    ok(t, "test", "git rebase --continue")
    # 角色把已经合并的提交从自己分支里拿掉之后，要能用 reset --hard 恢复
    ok(t, "test", f"cd ./tests/unit && git diff chg/{CHG} -- {t.wt('test') / CASE}")
    merged_tip = t.status()["merged"]["test"]
    git(wt, "reset", "-q", "--hard", t.status()["baseline_commit"])
    ok(t, "test", f"git reset --hard {merged_tip}")
    ok(t, "test", f"git checkout {merged_tip} -- {CASE}")
    # 引擎在退回说明里让 test 对比变更分支上合并后的测试文件：任务范围内的文件可以
    ok(t, "test", f"git diff chg/{CHG} -- {CASE}")
    ok(t, "test", f"git show chg/{CHG}:{CASE}")


# ---------- 语法：执行任意程序的写法 ----------

@pytest.mark.parametrize("command, says", [
    ("git status $(rm -rf /)", "命令替换"),
    ("git status `id`", "命令替换"),
    ('git log "$(cat /etc/passwd)"', "展开"),
    ("git log $HOME", "变量"),
    ("git status; rm -rf src", "rm 不在"),
    ("git status && curl http://x", "curl 不在"),
    ("git status || sh", "sh"),
    ("git log | sh", "sh"),
    ("aipm status | python3 -c 'import os'", "python3 不在"),
    ("git log > out.txt", "重定向写文件"),
    ("git log >> out.txt", "重定向写文件"),
    ("git log 2> err.txt", "重定向写文件"),
    ("git log &> out.txt", "重定向写文件"),
    ("git status < /etc/passwd", "输入重定向"),
    ("python3 -m pytest <<EOF\nx\nEOF", "here-doc"),
    ("env X=1 git status", "env"),
    ("X=1 git status", "环境变量"),
    ("GIT_DIR=/tmp/x git status", "环境变量"),
    ("sh -c 'git status'", "sh -c"),
    ("bash -c 'git status'", "bash -c"),
    ("zsh -c id", "zsh"),
    ("xargs rm", "xargs"),
    ("find . -name x -delete", "find"),
    ("find . -exec rm {} ;", "花括号"),
    ("(git status)", "子 shell"),
    ("{ git status; }", "分组"),
    ("git status &", "后台"),
    ("ls ~/.ssh", "~"),
    ("=python3 -c x", "="),
    ("g\\it -c alias.x=!id x", "全局参数"),
    ("'git' -c core.pager=id log", "全局参数"),
    ('"git" "config" user.name x', "config"),
    ("gi''t config --list", "config"),
    ("git status\nrm -rf src", "rm"),
    ("/usr/bin/git status", "不在"),
    ("./aipm approve", "不在"),
    ("python3 -c 'import os; os.system(\"id\")'", "不在"),
    ("python3 -m pip install x", "不在"),
])
def test_ways_to_run_arbitrary_programs_are_refused(merged, command, says):
    reason = no(merged, "test", command)
    assert says in reason, reason
    assert "能运行的命令" in reason or "不允许" in reason or "不能" in reason  # 告诉 agent 能用什么


def test_cd_targets_are_explicit(merged):
    assert "./" in no(merged, "test", "cd tests")  # 不带 ./ 的相对路径会按 CDPATH 去别处找
    assert "一个目录参数" in no(merged, "test", "cd -")
    assert "一个目录参数" in no(merged, "test", "cd")


# ---------- git ----------

@pytest.mark.parametrize("command, says", [
    ("git -c alias.x='!id' x", "全局参数"),
    ("git -c core.hooksPath=/tmp commit -m x", "全局参数"),
    ("git config core.pager id", "config"),
    ("git config --global user.name x", "config"),
    ("git --exec-path=/tmp status", "全局参数"),
    ("git --git-dir=/elsewhere/.git log", "全局参数"),
    ("git -C /elsewhere status", "全局参数"),
    ("git worktree list", "worktree"),
    ("git worktree add ../x", "worktree"),
    ("git push", "push"),
    ("git fetch --upload-pack=id origin", "fetch"),
    ("git pull", "pull"),
    ("git stash list", "stash"),
    ("git switch -c x", "switch"),
    ("git checkout wt/CHG-0001/dev", "只能用来从某个提交取回文件"),
    ("git checkout -b x", "-b"),
    ("git branch -a", "--show-current"),
    ("git branch x", "--show-current"),
    ("git log --all", "--all"),
    ("git log --branches", "--branches"),
    ("git log -g", "-g"),
    ("git rev-list --all", "不在放行的清单里"),
    ("git log 'HEAD@{1}'", "引用日志"),
    ("git log HEAD@{1}", "花括号"),
    ("git show ':/实现'", "按提交信息搜索"),
    ("git cat-file --batch-all-objects --batch-check", "--batch"),
    ("git cat-file --batch", "--batch"),
    ("git rebase -i HEAD~2", "-i"),
    ("git rebase --exec id HEAD~1", "--exec"),
    ("git rebase -x id HEAD~1", "-x"),
    ("git rebase -s ours HEAD~1", "-s"),
    ("git commit --no-verify -m x", "--no-verify"),
    ("git commit -n -m x", "-n"),
    ("git add --chmod=+x tests/unit/onboarding/case.txt", "--chmod"),
    ("git diff --no-index ../dev/src/onboarding/impl.txt x", "--no-index"),
    ("git diff --output=/tmp/x", "--output"),
    ("git grep -O id x", "-O"),
    ("git help log", "help"),
    ("git submodule update", "submodule"),
    ("git update-ref refs/heads/main HEAD", "update-ref"),
    ("git merge chg/CHG-0001", "merge"),
    ("git am x.patch", "am"),
    ("git bisect run id", "bisect"),
    ("git difftool", "difftool"),
    ("git st", "st"),  # 别名
])
def test_git_is_limited_to_everyday_work_in_the_own_workspace(merged, command, says):
    reason = no(merged, "test", command)
    assert says in reason, reason


def test_test_cannot_read_the_implementation_through_git(merged):
    t = merged
    dev_tip = git(t.wt("dev"), "rev-parse", "HEAD")
    for command in (f"git show wt/{CHG}/dev:{IMPL}", f"git show {dev_tip}:{IMPL}", f"git show {dev_tip}",
                    f"git log -p wt/{CHG}/dev", f"git diff HEAD wt/{CHG}/dev",
                    f"git show chg/{CHG}:{IMPL}",                     # 变更分支上合并进来的实现
                    f"git diff chg/{CHG}",                            # 不限定文件就会看到实现
                    f"git diff chg/{CHG} -- {IMPL}", f"git diff chg/{CHG} -- src",
                    f"git diff chg/{CHG} -- tests/unit/onboarding/../../../{IMPL}",   # 路径里的 .. 会被 git 化掉
                    f"git show chg/{CHG}:./tests/unit/onboarding/../../../{IMPL}",
                    f"git log -p chg/{CHG} -- {CASE}",               # 例外只给 diff 和 show
                    f"git checkout wt/{CHG}/dev -- {IMPL}", f"git checkout chg/{CHG} -- {CASE}",
                    f"git checkout chg/{CHG} -- {IMPL}", f"git restore --source=chg/{CHG} {IMPL}",
                    f"git cat-file -p chg/{CHG}:{IMPL}", f"git ls-tree -r chg/{CHG}", f"git grep x chg/{CHG}",
                    f"git rebase --onto chg/{CHG} HEAD~1", f"git reset --hard chg/{CHG}", f"git merge-base HEAD wt/{CHG}/dev"):
        reason = no(t, "test", command)
        assert "历史" in reason or "改写" in reason or "不在" in reason, (command, reason)


def test_writes_through_git_go_through_the_write_guard(merged):
    t = merged
    base = t.status()["baseline_commit"]
    reason = no(t, "test", f"git checkout {base} -- {IMPL}")      # 自己历史上的提交，但文件不在任务范围内
    assert "改写" in reason and "test 不能修改实现代码" in reason
    assert "改写" in no(t, "test", f"git rm {IMPL}")
    # “--” 之后的 --cached、--staged 是路径，不是参数：不能靠它跳过写入守卫
    assert "改写" in no(t, "test", f"git rm --ignore-unmatch -- --cached {IMPL}")
    assert "改写" in no(t, "test", f"git restore -- --staged {IMPL}")
    ok(t, "test", f"git rm --cached -- {CASE}")
    # rebase 的第二个位置参数是要切换过去的分支
    assert "切换" in no(t, "test", "git rebase HEAD~1 HEAD")
    ok(t, "test", "git rebase --onto HEAD~1 HEAD")
    assert "改写" in no(t, "test", f"git mv {CASE} src/x.txt")
    assert "改写" in no(t, "dev", f"git checkout HEAD -- {CASE}")    # dev 不能改测试
    assert "要写明具体的文件" in no(t, "test", f"git checkout {base} --")


def test_the_change_workspace_roles_only_see_their_change_branch(merged, monkeypatch):
    t = merged
    assert t.run("new", "--title", "另一个", "--by", "alice")[0] == 0
    other = t.root / ".aipm" / "worktrees" / "CHG-0002" / "change"
    commit_file(other, "changes/CHG-0002/secret.md", "另一个变更的东西")
    reason = no(t, "reviewer", "git show chg/CHG-0002:changes/CHG-0002/secret.md")
    assert "历史" in reason
    ok(t, "reviewer", f"git log --oneline chg/{CHG}")
    ok(t, "reviewer", "git diff HEAD~1")


# ---------- 路径 ----------

def test_paths_must_stay_in_the_own_workspace(merged):
    t = merged
    for command in ("python3 -m pytest ../dev/src", "python3 -m pytest ../dev", f"python3 -m pytest {t.wt('dev')}",
                    f"python3 -m pytest {t.root}/src", f"python3 -m pytest {t.root / '.aipm' / 'state'}",
                    "python3 -m pytest --rootdir=../../..", "python3 -m pytest -o cache_dir=../dev", "cd ..",
                    "cd ../dev && git status", f"cd {t.root}",
                    "cd /", "python3 -m pytest ../*/src", f"git add {t.wt('dev')}/src", "git diff -- ../dev/src",
                    "python3 -m pytest /etc/passwd", "python3 -m pytest tests/../../dev/src"):
        reason = no(t, "test", command)
        assert "工作区" in reason and "之外" in reason, (command, reason)


def test_wildcards_in_configured_commands_do_not_reach_outside(merged):
    t = merged
    config = t.root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace('    test: ["python3 -m pytest"]', '    test: ["python3 -m pytest", "bash scripts/check*"]'), encoding="utf-8")
    ok(t, "test", "bash scripts/check.sh")
    assert "之外" in no(t, "test", "bash scripts/check/../../../dev/run.sh")
    assert "不在" in no(t, "test", "bash -c id")


def test_symlinks_out_of_the_workspace_are_followed(merged):
    t = merged
    (t.wt("test") / "peek").symlink_to(t.wt("dev"))
    assert "之外" in no(t, "test", "python3 -m pytest peek/src")
    (t.wt("test") / "state").symlink_to(t.root / ".aipm" / "state")
    assert "之外" in no(t, "test", "python3 -m pytest state")


def test_a_session_that_wandered_off_is_stopped(merged):
    t = merged
    assert "不在你的工作区里" in no(t, "test", "git status", cwd=t.wt("dev"))
    assert "不在你的工作区里" in no(t, "test", "pwd", cwd=t.root)


def test_triager_in_the_main_checkout_cannot_reach_engine_files(merged):
    t = merged
    triager = lambda c: guard.decide_bash(guard.Who(Project(t.root), "triager", None, None, t.root, t.root), c)
    assert triager("aipm candidate brief") is None
    for command in ("cd ./.aipm/state", "cd ./.aipm/worktrees/CHG-0001/dev", "git status"):
        assert triager(command) is not None, command


# ---------- aipm ----------

@pytest.mark.parametrize("command", [
    "aipm approve", "aipm approve --by alice", "aipm reject --reason x", "aipm resume --reason x", "aipm regress --to plan --reason x",
    "aipm cancel --reason x", "aipm lane set critical --reason x", "aipm deploy run", "aipm rollback run --reason x",
    "aipm outcome set SC-1 met --note x", "aipm candidate approve CAND-0001", "aipm candidate reject CAND-0001 --reason x",
    "aipm dispatch", "aipm new --title x", "aipm init", "aipm develop merge", "aipm develop sync", "aipm guard bash --command x",
    "aipm eval run", "aipm health check", "aipm monitor run", "aipm verify", "aipm signal ingest --type feedback --summary x --source y",
    "aipm", "aipm --json approve", "aipm config set commands.test x", "aipm config set base_branch main",
    "aipm config approver add --name m --public-key k --can all", "aipm config approver remove --name alice",
    "aipm config approver update --name alice --can all", "aipm config", "aipm --json config set agents.command x",
    "aipm new --draft D-0001", "aipm --json new --draft D-0001 --key k", "aipm draft new --title x", "aipm draft discard D-0001",
    "aipm candidate approve CAND-0001 CAND-0002", "aipm open-question resolve intent.md:1 --candidate CAND-0001 --text x",
])
def test_human_and_engine_commands_are_refused_before_they_run(merged, command):
    reason = no(merged, "test", command)
    assert "只能由人执行" in reason or "不是 agent 能运行的命令" in reason, reason


def test_draft_reading_is_open_and_candidate_draft_is_only_for_that_candidates_planner(merged):
    """草稿的 list、show、check 只读，谁都能运行；交候选的需求文档只有为那个候选启动的 planner（02-engine.md 第 28 节）。"""
    for command in ("aipm draft list", "aipm draft show D-0001", "aipm draft check D-0001 --json"):
        ok(merged, "test", command)
    for role in ("test", "planner"):  # 带着变更的会话不能交候选的需求文档
        assert "只由引擎为一个候选启动的 planner" in no(merged, role, "aipm candidate draft CAND-0001 --lane feature --reason x")
    project = Project(merged.root)
    work = merged.root / ".aipm" / "candidates" / "CAND-0001"
    work.mkdir(parents=True)
    planner = guard.Who(project, "planner", None, None, work, work, candidate="CAND-0001")
    assert guard.decide_bash(planner, "aipm candidate draft CAND-0001 --lane feature --reason x") is None
    assert "只能交它的" in guard.decide_bash(planner, "aipm candidate draft CAND-0002 --lane feature --reason x")
    assert "不能对 CHG-0001" in guard.decide_bash(planner, "aipm status --change CHG-0001")
    for command in ("aipm candidate approve CAND-0001", "aipm new --draft D-0001", "cat ../CAND-0002/intent.md",
                    f"cat {merged.root}/aipm.yaml", "cd ../../drafts"):
        assert guard.decide_bash(planner, command) is not None, command


def test_engine_commands_only_for_the_own_change(merged):
    reason = no(merged, "test", "aipm task done T-01 --change CHG-0002")
    assert "不能对 CHG-0002" in reason
    assert "不能对" in no(merged, "test", "aipm status --change=CHG-0009")
    ok(merged, "test", f"aipm status --change {CHG}")


# ---------- hook 的入口 ----------

def run_hook(monkeypatch, capsys, kind: str, payload: dict) -> tuple[int, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    capsys.readouterr()
    code = cli.main(["guard", kind])
    return code, capsys.readouterr().err


def test_hook_reads_the_payload_and_blocks_with_exit_code_2(merged, monkeypatch, capsys):
    t = merged
    t.as_role(monkeypatch, "test")
    monkeypatch.setenv("AIPM_WORK_ROOT", str(t.wt("test")))
    log = t.root / ".aipm" / "guard.log"
    monkeypatch.setenv("AIPM_GUARD_LOG", str(log))
    code, err = run_hook(monkeypatch, capsys, "bash", {"tool_name": "Bash", "tool_input": {"command": "git push"},
                                                       "cwd": str(t.wt("test"))})
    assert code == 2 and "push" in err and "git push" in log.read_text(encoding="utf-8")
    assert run_hook(monkeypatch, capsys, "bash", {"tool_input": {"command": "git status"}, "cwd": str(t.wt("test"))})[0] == 0
    # cwd 不在工作区里时，就算会话 cd 过去了也拦住
    assert run_hook(monkeypatch, capsys, "bash", {"tool_input": {"command": "git status"}, "cwd": str(t.wt("dev"))})[0] == 2
    # 读不懂的输入一律拒绝
    monkeypatch.setattr("sys.stdin", io.StringIO("不是 JSON"))
    assert cli.main(["guard", "bash"]) == 2
    assert run_hook(monkeypatch, capsys, "bash", {"tool_input": {}})[0] == 2
    # 不是引擎启动的会话（没有角色）不归这里管
    t.as_role(monkeypatch, None)
    assert run_hook(monkeypatch, capsys, "bash", {"tool_input": {"command": "git push"}})[0] == 0


def test_read_tools_are_confined_to_the_own_workspace(merged, monkeypatch, capsys):
    t = merged
    t.as_role(monkeypatch, "test")
    monkeypatch.setenv("AIPM_WORK_ROOT", str(t.wt("test")))
    base = {"cwd": str(t.wt("test"))}
    allowed = [("Read", {"file_path": str(t.wt("test") / CASE)}), ("Glob", {"pattern": "tests/**/*.txt"}),
               ("Grep", {"pattern": "x", "path": "tests"}), ("Read", {"file_path": os.path.join(os.environ.get("TMPDIR", "/tmp"), "x")})]
    for tool, tool_input in allowed:
        code, err = run_hook(monkeypatch, capsys, "read", {**base, "tool_name": tool, "tool_input": tool_input})
        assert code == 0, (tool, tool_input, err)
    denied = [("Read", {"file_path": str(t.wt("dev") / IMPL)}), ("Read", {"file_path": "../dev/" + IMPL}),
              ("Read", {"file_path": str(t.root / ".aipm" / "state" / "changes" / CHG / "status.yaml")}),
              ("Read", {"file_path": str(t.root / "aipm.yaml")}), ("Read", {"file_path": os.path.expanduser("~/.ssh/id_ed25519")}),
              ("Glob", {"pattern": "../dev/**"}), ("Glob", {"pattern": "**/*.txt", "path": str(t.wt("dev"))}),
              ("Glob", {"pattern": str(t.wt("dev")) + "/**"}), ("Grep", {"pattern": "x", "path": str(t.root)}),
              ("Grep", {"pattern": "x"})]
    for tool, tool_input in denied[:-1]:
        code, err = run_hook(monkeypatch, capsys, "read", {**base, "tool_name": tool, "tool_input": tool_input})
        assert code == 2 and "之外" in err, (tool, tool_input)
    # 没给路径的 Grep 搜的是当前目录：会话 cd 到别处也拦住
    code, _ = run_hook(monkeypatch, capsys, "read", {"cwd": str(t.wt("dev")), "tool_name": "Grep", "tool_input": {"pattern": "x"}})
    assert code == 2


def test_hook_settings_cannot_be_changed_by_the_session(merged):
    from aipm.permissions import decide
    t = merged
    for rel in (".claude/settings.json", ".claude/settings.local.json", ".mcp.json"):
        d = decide(Project(t.root), t.wt("dev"), "dev", CHG, None, t.wt("dev") / rel)
        assert not d.allowed and "交给人处理" in d.reason


# ---------- 第二轮：实测放行过的绕过 ----------

@pytest.mark.parametrize("command", [
    # git 接受无歧义的长参数缩写：只认写全的、清单里的参数
    "git rebase --exe='touch PWNED' HEAD~1", "git grep --open-files-in-p='touch PWNED' x",
    "git commit --no-verif --allow-empty -m x", "git add --chmo=+x tests/unit/onboarding/case.txt",
    "git log --outp=x", "git diff --ext", "git commit --templ=x -m y", "git checkout --orph x --", "git log --stdi",
    "git diff --no-ind a b", "git log --branc", "git show --textconv HEAD",
    # 不带值、或值只能贴着写的短参数，后面的提交照样核对
    f"git diff -U chg/{CHG}", f"git log -p -U chg/{CHG}", f"git blame -n chg/{CHG} -- {IMPL}", "git shortlog -n --all",
    f"git diff -M chg/{CHG}", f"git log -S chg/{CHG}", f"git log -n 3 chg/{CHG}", "git log -n chg/CHG-0001",
    # -ie：-i 不带值，-e 带值；之后的位置参数是要搜的提交
    f"git grep -ie x chg/{CHG}", f"git grep -e x chg/{CHG}", f"git grep x chg/{CHG}",
    # rev-parse --verify 不认、log/show/diff 认的写法
    f"git log -p -m chg/{CHG}^!", f"git log -p wt/{CHG}/dev^-", f"git show wt/{CHG}/dev^@", f"git diff wt/{CHG}/dev^!",
    f"git rev-list --objects chg/{CHG}^!", f"git log wt/{CHG}/dev^-2", f"git diff HEAD..wt/{CHG}/dev^@",
    # 从标准输入、文件读提交或对象
    f"echo chg/{CHG} | git rev-list --stdin", "git cat-file --batch", "git log --stdin", "git grep -f patterns.txt",
    "git commit -C HEAD", "git commit -c HEAD", "git commit --fixup HEAD", "git commit -t x", "git commit -e -m x",
    "git ls-files --with-tree=HEAD", "git ls-files -X x", "git blame --contents x y", "git diff -O order.txt",
    "git show ':src/onboarding/impl.txt'",
])
def test_round_two_git_bypasses_are_refused(merged, command):
    no(merged, "test", command)


def test_positional_arguments_must_be_own_commits_or_existing_paths(merged):
    reason = no(merged, "test", "git log 修复")
    assert "认不出 修复" in reason and "-- 后面" in reason and "--参数=值" in reason
    ok(merged, "test", "git log -- not-yet-there.txt")   # 写在 -- 后面的就是路径
    ok(merged, "test", "git log tests")                   # 工作区里存在的路径
    ok(merged, "test", "git log -n 3 HEAD")


@pytest.mark.parametrize("command", [
    "echo data >&1pwned.txt", "echo data >&-pwned.txt", "echo x >&2024-notes/../tests/x", "echo x >& pwned",
    "echo x 2>&1x", "git status\r\ngit log -1", "git status\r", "git status\x00", "git status\x1b[0m",
    "git status # 注释", "# 注释", "git log -1 #x",
])
def test_redirects_control_characters_and_comments_are_refused(merged, command):
    no(merged, "test", command)
    assert not (merged.wt("test") / "pwned.txt").exists()


def test_redirect_forms_that_only_copy_descriptors_still_pass(merged):
    for command in ("git status 2>&1", "git status >&2", "git status 2>&-", "git status 2>&1 | git status", "git log -1 >/dev/null 2>&1"):
        ok(merged, "test", command)


def test_abbreviated_aipm_options_are_refused_by_the_guard_and_the_cli(ws, monkeypatch):
    from aipm import guard as g
    who_ = g.Who(Project(ws.root), "designer", "CHG-0099", None, ws.root, ws.root)
    assert "写全" in g.decide_bash(who_, f"aipm status --chang {CHG}")
    assert "不能对" in g.decide_bash(who_, f"aipm status --change {CHG}")
    # 不只靠 hook：cli 自己也拒绝
    monkeypatch.setenv("AIPM_ROLE", "designer")
    monkeypatch.setenv("AIPM_CHANGE", "CHG-0099")
    code, out = ws.run("status", "--chang", CHG)
    assert code == 2
    code, out = ws.run("status", "--change", CHG)
    assert code == 2 and "不能对 CHG-0001" in out
    monkeypatch.setenv("AIPM_CHANGE", CHG)
    assert ws.run("status", "--change", CHG)[0] == 0


def test_engine_executes_queued_commands_only_for_the_own_change(started, monkeypatch):
    """待办箱代执行时也走 cli 的核对：会话自己写进去的 --change 骗不过。"""
    import json as _json
    from aipm import agents as ag
    outbox = started.wt("test") / ".aipm" / "outbox.jsonl"
    outbox.parent.mkdir(parents=True, exist_ok=True)
    outbox.write_text(_json.dumps({"argv": ["status", "--chang", "CHG-0002"], "role": "test", "change": CHG}) + "\n", encoding="utf-8")
    ran = []

    def run(argv):
        # 身份由 drain 按待办箱的记录设好、执行完恢复。这里不能再用 monkeypatch 设：它会把 drain 设的值当成“原来的值”，
        # 测试结束时恢复回去，角色就留在了进程里，连累后面的测试
        assert (os.environ.get("AIPM_ROLE"), os.environ.get("AIPM_CHANGE")) == ("test", CHG)
        code = cli.main(argv)
        ran.append(code)
        return code, ""

    done = ag.drain(Project(started.root), run)
    assert done[0]["ok"] is False and ran == [2]


# ---------- B5：落实变更请求之后，test 的工作区仍然没有实现 ----------

def test_syncing_upstream_docs_does_not_hand_the_implementation_to_test(merged, monkeypatch):
    import subprocess
    from test_cr import as_agent, new_cr, widen_scope
    t = merged
    assert (t.work / IMPL).is_file()  # 变更分支上已经合并了 dev 的实现
    impl_commit = git(t.wt("dev"), "log", "--format=%H", "-1", "--", IMPL)
    assert new_cr(t, monkeypatch)[0] == 0
    assert as_agent(t, monkeypatch, "reviewer", "cr", "resolve", "CR-001", "--accept", "--reason", "合理")[0] == 0
    widen_scope(t)
    code, out = as_agent(t, monkeypatch, "architect", "cr", "apply", "CR-001")
    assert code == 0 and "test 的工作区已同步上游文档和契约" in out, out
    # test 拿到了新的方案，没有拿到实现：文件不在，历史里也没有
    assert "src/shared/**" in (t.wt("test") / "changes" / CHG / "trace.yaml").read_text(encoding="utf-8")
    assert not (t.wt("test") / IMPL).exists()
    assert subprocess.run(["git", "-C", str(t.wt("test")), "merge-base", "--is-ancestor", impl_commit, "HEAD"]).returncode == 1
    for command in (f"git show {impl_commit}:{IMPL}", f"git log -p chg/{CHG} -- {IMPL}", f"git show chg/{CHG}:{IMPL}",
                    f"git diff chg/{CHG} -- {IMPL}"):
        no(t, "test", command)
    # dev 合并整个变更分支：它要看得到测试
    assert (t.wt("dev") / CASE).is_file()

    # 之后两个角色接着做，引擎再合并：上游文件两边内容一样，不冲突，提交核对也过得去
    commit_file(t.wt("dev"), "src/shared/util.ts", "T-01 用上新范围")
    commit_file(t.wt("test"), CASE, "T-02 再补一条", "y\n")
    for role, task in (("dev", "T-01"), ("test", "T-02")):
        assert as_agent(t, monkeypatch, role, "task", "done", task)[0] == 0
    code, out = t.run("develop", "merge")
    assert code == 0, out
    assert (t.work / "src/shared/util.ts").is_file() and (t.work / CASE).read_text(encoding="utf-8") == "y\n"


def test_a_missed_sync_is_caught_up_before_merging(merged, monkeypatch):
    """test 的工作区当时有未提交的改动、没有同步：合并之前引擎补上，不冲突。"""
    from test_cr import as_agent, new_cr, widen_scope
    t = merged
    (t.wt("test") / "scratch.txt").write_text("未提交\n", encoding="utf-8")
    assert new_cr(t, monkeypatch)[0] == 0
    assert as_agent(t, monkeypatch, "reviewer", "cr", "resolve", "CR-001", "--accept", "--reason", "合理")[0] == 0
    widen_scope(t)
    code, out = as_agent(t, monkeypatch, "architect", "cr", "apply", "CR-001")
    assert code == 0 and "test 的工作区有未提交的改动，没有同步上游文档" in out
    (t.wt("test") / "scratch.txt").unlink()
    commit_file(t.wt("dev"), "src/shared/util.ts", "T-01 用上新范围")
    assert as_agent(t, monkeypatch, "dev", "task", "done", "T-01")[0] == 0
    code, out = t.run("develop", "merge")
    assert code == 0, out
    assert not (t.wt("test") / IMPL).exists()


@pytest.mark.parametrize("command", [
    # 改完之后自己又试的
    f"git log --format=%H chg/{CHG}", f"git log -n3 chg/{CHG}", f"git log --cc chg/{CHG}^!", f"git diff --merge-base chg/{CHG}",
    f"git cat-file -p chg/{CHG}:{IMPL}", f"git ls-tree -r chg/{CHG}", f"git rev-parse chg/{CHG}", f"git blame -L 1,2 chg/{CHG} -- {CASE}",
    f"git restore --source=chg/{CHG} -- {CASE}", f"git rebase --onto=chg/{CHG} HEAD~1", f"git rebase chg/{CHG}",
    f"git revert -m 1 chg/{CHG}", f"git reset --hard chg/{CHG}^@", "git log -n", "git log --regexp=x", "git log --end-of-options x",
    "git add -- ':(exclude)x'", "git log src/../../dev/src", f"git log '--format=%H' 'chg/{CHG}'", "echo x 1>&2-", "git -P -c a=b log",
    f"git show {CHG}", "git checkout HEAD -- .",
])
def test_round_two_self_check_more_bypasses(merged, command):
    no(merged, "test", command)


@pytest.mark.parametrize("command", [
    "git -P log -1", "git status --porcelain=v2", "git log --pretty=format:%H -3", "git show -s --format=%B HEAD",
    "git grep --cached -n x", "git blame --root -- tests", "git log -1 -p -- src/onboarding/impl.txt",
    "git diff --stat=100 HEAD~1", "git commit -m 'T-02 多行\n说明'", "git log --decorate=full -1",
])
def test_round_two_everyday_forms_still_pass(merged, command):
    ok(merged, "test", command)


# ---------- 会话里运行测试：只放行项目的快速检查，全部测试由引擎在合并之后运行 ----------

def quick(ws, command: str = "python3 -m pytest -q", bash: str | None = None) -> None:
    config = ws.root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    assert text.count('  quick_check: ""') == 1
    text = text.replace('  quick_check: ""', f"  quick_check: {json.dumps(command)}")
    if bash:
        text = text.replace("    dev: []                      # 例如", f"    dev: [{json.dumps(bash)}]  # 例如")
    config.write_text(text, encoding="utf-8")


def test_the_quick_test_command_must_name_what_to_run(started):
    """agents.quick_check：dev、test、e2e 能运行它，但后面必须写明运行哪些测试。不写明目标就是把全部测试运行一遍，
    那是引擎在合并之后做的事；别的写法的测试命令没有放行。"""
    t = started
    quick(t)
    for role in ("dev", "test"):
        ok(t, role, "python3 -m pytest -q tests/unit")
        ok(t, role, "python3 -m pytest -q -x tests/unit/onboarding/case.txt::test_one -k name")
        for bare in ("python3 -m pytest -q", "python3 -m pytest -q -x --maxfail=1", "python3 -m pytest -q 2>&1"):
            reason = no(t, role, bare)
            assert "写明运行哪些测试" in reason and "全部测试由引擎在任务都完成、合并之后运行" in reason
        # 没有放行的写法：拒绝的说明里告诉它用哪一条
        assert "运行测试用 python3 -m pytest -q <要运行的测试文件或用例>" in no(t, role, "python3 -m pytest tests")
        assert "运行测试用 python3 -m pytest -q" in no(t, role, "pytest -q tests")
        no(t, role, "python3 -m pytest -q ../../outside")  # 目标照样要在工作区里
        no(t, role, "python3 -m pytest -q --rootdir=/etc tests")
    # 只给做 develop 任务的角色：审查和写方案的角色不运行被审的代码
    for role in ("reviewer", "architect", "releaser"):
        assert "运行测试用" not in no(t, role, "python3 -m pytest -q tests/unit")


def test_listing_the_quick_test_command_in_bash_too_does_not_lift_the_rule(started):
    t = started
    quick(t, bash="python3 -m pytest")
    assert "写明运行哪些测试" in no(t, "dev", "python3 -m pytest -q")
    ok(t, "dev", "python3 -m pytest -q tests/unit")
    assert guard.quick_check(Project(t.root), "dev") == "python3 -m pytest -q" and guard.quick_check(Project(t.root), "reviewer") == ""


def test_develop_tasks_say_which_tests_to_run_and_who_runs_the_rest(started):
    """配了快速检查：dev 的任务说明写明只运行改动涉及的模块现有的测试，test 只运行自己新写的；两边都写明全部测试由引擎在合并之后运行。
    没配就不写这一条（提示词里的分工照样在）。"""
    from aipm import agents

    t = started
    jobs = {j.role: j for j in agents.plan(Project(t.root))[0] if j.role in ("dev", "test")}
    assert set(jobs) == {"dev", "test"} and not any("运行测试用" in d for j in jobs.values() for d in j.details)
    for role in ("dev", "test", "e2e"):
        text = (agents.resource_root() / "templates" / "prompts" / f"{role}.md").read_text(encoding="utf-8")
        assert "## 运行测试" in text and "引擎在合并之后" in text and "不要在会话里把全部测试运行一遍" in text
    quick(t, "python3 ops/quick_test.py")
    project = Project(t.root)
    jobs = {j.role: j for j in agents.plan(project)[0] if j.role in ("dev", "test")}
    [dev_line] = [d for d in jobs["dev"].details if "运行测试用" in d]
    [test_line] = [d for d in jobs["test"].details if "运行测试用" in d]
    assert "python3 ops/quick_test.py <测试文件或用例>" in dev_line and "只运行这次改动涉及的模块现有的测试" in dev_line
    assert "python3 ops/quick_test.py <测试文件或用例>" in test_line and "只运行你这次新写或改过的测试" in test_line
    for line in (dev_line, test_line):
        assert "不要运行全部测试" in line and "合并之后引擎会运行全部测试" in line and "带着失败的原话退回" in line
    assert dev_line in agents.prompt_for(project, jobs["dev"])
