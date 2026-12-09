"""检查命令的唯一执行入口（审查报告 G4、G5；02-engine.md 第 20 节）：

1. 引擎里所有运行项目命令的地方都归了类，“检查”只有一个入口（checks.run）。新增一处不归类，这里就失败。
2. 检查命令拿不到发布用的凭据：环境变量是白名单；发布类命令照旧拿完整的环境。
3. 复用不能放过问题：只在同一个提交、干净的工作区、同一条命令、同样的环境配置时复用；重跑、“必须失败”的核对、
   fresh() 里每次都真的运行；记录里写明哪次闸门的结果是复用的。
G4：checks.wrapper 把检查命令放进项目指定的环境里执行，引擎只收结果。
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest
import yaml

from aipm import checks, contracts, develop, evidence, gates, history, release
from aipm.repo import Project
from test_deploy import deploying, set_config, write_release_plan  # noqa: F401
from test_develop import CHG, TEST_COMMAND, commit_file, dev, git, started  # noqa: F401
from test_evidence import REPORT, TS_FILE, finish  # noqa: F401

SRC = Path(__file__).resolve().parents[1] / "src" / "aipm"

# 引擎里每一处启动外部进程的地方，和它属于哪一类。新增一处不在这里归类，测试就失败（不归类就不知道它该用哪种环境变量）。
#   check    项目的检查命令：执行 agent 写的代码，只经过 checks.run（白名单环境变量、项目指定的执行环境、可以复用）
#   release  发布类：发布、发布后检查、回滚、健康探测、取数、on_incident、on_urgent。要发布凭据，完整的环境（repo.command_env）
#   session  agent 会话：agents.command、evals.agent_command（自己的白名单，agents.session_env）
#   engine   引擎自己的：git、ssh-keygen，以及 proc.py 自己（启动进程、找子进程）
#   forge    代码托管平台的命令：forge.open、forge.update、forge.reviews。只在 aipm forge sync 里运行（角色会话里拒绝），
#            要平台的令牌，完整的环境去掉审批人和桥接的密钥（第 21 节）
SITES = {
    ("forge", "_call"): "forge",
    ("checks", "run"): "check",
    ("release", "_execute"): "release",
    ("health", "probe"): "release",
    ("maintain", "query"): "release",
    ("maintain", "notify_incident"): "release",
    ("incident", "notify_urgent"): "release",
    ("agents", "launch"): "session",
    ("discuss", "turn"): "session",  # 讨论的一轮（第 30 节）：和后台会话同一套环境变量（agents.session_env）和守卫
    ("evals", "_run_once"): "session",
    ("repo", "_spawn_git"): "engine",
    ("state", "_git"): "engine",
    ("state", "_attach"): "engine",
    ("guard", "run"): "engine",
    ("signing", "_keygen_run"): "engine",
    ("signing", "_sign"): "engine",
    ("proc", "run"): "engine",
    ("proc", "stream"): "engine",
    ("proc", "_children"): "engine",
    ("proc", "_zombie"): "engine",
    # 操作系统级的隔离（第 26 节）：试一下机制能不能用、自检（在隔离里运行引擎自己的探测程序）、代理（以会话的身份执行 aipm 自己）
    ("isolation", "_try"): "engine",
    ("isolation", "selftest"): "engine",
    ("isolation", "keychain_items"): "engine",  # 问系统的钥匙串有没有模型的登录凭据这一项（security，只问有没有，不取内容）
    ("broker", "serve"): "engine",
}
SPAWN = {("proc", "run"), ("proc", "stream"), ("subprocess", "run"), ("subprocess", "Popen"), ("subprocess", "call"), ("subprocess", "check_output"),
         ("subprocess", "check_call"), ("os", "system"), ("os", "popen"), ("asyncio", "create_subprocess_exec"),
         ("asyncio", "create_subprocess_shell")}


def spawn_sites() -> dict[tuple[str, str], list[int]]:
    found: dict[tuple[str, str], list[int]] = {}
    for path in sorted(SRC.glob("*.py")):
        stack: list[str] = []

        class Visitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Call(self, node):
                f = node.func
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                    pair = (f.value.id, f.attr)
                    if pair in SPAWN or (f.value.id == "os" and f.attr.startswith(("exec", "spawn"))):
                        found.setdefault((path.stem, stack[-1] if stack else "<module>"), []).append(node.lineno)
                self.generic_visit(node)

        Visitor().visit(ast.parse(path.read_text(encoding="utf-8")))
    return found


# ---------- 不变量 1：检查命令只有一个执行入口 ----------

def test_every_place_that_starts_a_process_is_classified():
    found = spawn_sites()
    unknown = {k: v for k, v in found.items() if k not in SITES}
    stale = [k for k in SITES if k not in found]
    assert not unknown, f"新增的启动进程的地方没有归类（检查 / 发布类 / 会话 / 引擎自己的）：{unknown}"
    assert not stale, f"归类表里有已经不存在的地方：{stale}"
    assert [k for k, v in SITES.items() if v == "check"] == [("checks", "run")]


def test_check_command_settings_are_only_read_where_checks_run_is_called():
    """配置里的检查命令（commands.test 等、演练命令、evals.test_command）被读出来的函数，都通过 checks.run 运行它。"""
    keys = {"test", "test_report", "export_openapi", "check_schema", "rehearsal_command", "test_command"}
    readers = []
    for path in sorted(SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            reads = any(isinstance(n, ast.Constant) and n.value in keys and _is_lookup(fn, n) for n in ast.walk(fn))
            if reads:
                calls = {(c.func.value.id, c.func.attr) for c in ast.walk(fn) if isinstance(c, ast.Call)
                         and isinstance(c.func, ast.Attribute) and isinstance(c.func.value, ast.Name)}
                readers.append((path.stem, fn.name, ("checks", "run") in calls, ("proc", "run") in calls))
    runners = [r for r in readers if r[3]]
    assert not runners, f"读了检查命令的配置、又直接用 proc.run 运行的：{runners}"
    assert {(m, f) for m, f, via, _ in readers if via} >= {("develop", "run_tests"), ("evidence", "run"), ("release", "plan_errors"),
                                                          ("evals", "_run_tests")}


def _is_lookup(fn, const) -> bool:
    """const 是不是在 .get("x") 或 ["x"] 里用来取配置。"""
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and n.args and n.args[0] is const:
            return True
        if isinstance(n, ast.Subscript) and n.slice is const:
            return True
    return False


# ---------- 不变量 2：检查命令拿不到发布用的凭据 ----------

DUMP = 'env > "$AIPM_PROJECT_ROOT/.aipm/env-{name}.txt"'


def dumped(ws, name: str) -> dict:
    lines = (ws.root / ".aipm" / f"env-{name}.txt").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


@pytest.fixture
def secrets(monkeypatch):
    monkeypatch.setenv("DEPLOY_TOKEN", "deploy-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "cloud-secret")
    monkeypatch.setenv("AIPM_ROLE_HINT", "x")
    monkeypatch.setenv("EXTRA_SETTING", "listed")


def assert_whitelisted(env: dict, ws) -> None:
    assert "AIPM_SIGNING_KEY" not in env and "DEPLOY_TOKEN" not in env and "AWS_SECRET_ACCESS_KEY" not in env
    assert not [k for k in env if k.startswith("AIPM_") and k not in
                ("AIPM_PROJECT_ROOT", "AIPM_WORKSPACE", "AIPM_CHANGE", "AIPM_BASE_BRANCH", "AIPM_TEST_REPORT")]
    assert env["AIPM_PROJECT_ROOT"] == str(ws.root) and "PATH" in env


def test_check_commands_get_a_whitelist_and_release_commands_get_everything(deploying, secrets, monkeypatch):
    ws = deploying
    set_config(ws, f"test: {json.dumps(TEST_COMMAND)}", f"test: {json.dumps(DUMP.format(name='test'))}")
    set_config(ws, 'test_report: ""', f"test_report: {json.dumps(DUMP.format(name='report') + ' ; ' + REPORT)}")
    set_config(ws, "  env: []\n  # 复用", '  env: ["EXTRA_*"]\n  # 复用')
    write_release_plan(ws, rollback={"command": "scripts/release/rollback.sh", "steps": ["切回"], "data_loss": "无",
                                     "rehearsal_command": DUMP.format(name="rehearsal")})
    ws.commit_all("演练命令")
    change = Project(ws.root).change(CHG)
    develop.run_tests(change)
    evidence.run(change, change.workspace, [TS_FILE])
    assert release.plan_errors(change) == []
    contracts._run(change, DUMP.format(name="openapi"), "export_openapi")
    for name in ("test", "report", "rehearsal", "openapi"):
        env = dumped(ws, name)
        assert_whitelisted(env, ws)
        assert env["EXTRA_SETTING"] == "listed" and env["AIPM_CHANGE"] == CHG and "AIPM_ROLE_HINT" not in env
    assert "AIPM_TEST_REPORT" in dumped(ws, "report")

    # 发布类命令照旧拿完整的环境（发布凭据就在调度器、CI 的环境里）
    (ws.work / "scripts" / "release" / "deploy.sh").write_text("#!/bin/sh\n" + DUMP.format(name="deploy") + "\n", encoding="utf-8")
    ws.commit_all("发布脚本记下环境")
    assert ws.run("submit")[0] == 0
    assert ws.run("approve", "--by", "alice")[0] == 0
    ws.run("deploy", "run", "--by", "alice")
    env = dumped(ws, "deploy")
    assert env["DEPLOY_TOKEN"] == "deploy-secret" and env["AWS_SECRET_ACCESS_KEY"] == "cloud-secret"


def test_eval_test_commands_go_through_the_same_entry(tmp_path, secrets, monkeypatch):
    from aipm import evals
    project_dir = tmp_path / "p"
    project_dir.mkdir()
    monkeypatch.chdir(project_dir)
    from aipm import cli
    assert cli.main(["init"]) == 0
    text = (project_dir / "aipm.yaml").read_text(encoding="utf-8")
    (project_dir / "aipm.yaml").write_text(text.replace('test_command: ""', f"test_command: {json.dumps(DUMP.format(name='eval'))}"),
                                           encoding="utf-8")
    (project_dir / ".aipm").mkdir(exist_ok=True)
    ok, _ = evals._run_tests(Project(project_dir), project_dir, ["x"])
    assert ok
    env = dict(l.split("=", 1) for l in (project_dir / ".aipm" / "env-eval.txt").read_text().splitlines() if "=" in l)
    assert "DEPLOY_TOKEN" not in env and "AIPM_SIGNING_KEY" not in env and "AIPM_CHANGE" not in env


# ---------- G4：在项目指定的环境里执行 ----------

def test_the_wrapper_runs_every_check_in_the_projects_environment(deploying, secrets):
    ws = deploying
    log = ws.root / ".aipm" / "wrapped.log"
    wrapper = f'echo "{{cwd}} {{scratch}}" >> {log} && cat {{env_file}} >> {log}.env && env WRAPPED=yes sh -c {{command}}'
    set_config(ws, '  wrapper: ""', f"  wrapper: {json.dumps(wrapper)}")
    set_config(ws, f"test: {json.dumps(TEST_COMMAND)}", f"test: {json.dumps(DUMP.format(name='test') + ' && ' + TEST_COMMAND)}")
    set_config(ws, 'test_report: ""', f"test_report: {json.dumps(REPORT)}")
    change = Project(ws.root).change(CHG)
    ok, note, report = develop.run_tests(change)
    assert ok, note
    assert dumped(ws, "test")["WRAPPED"] == "yes"           # 命令确实是经包装执行的
    cases, error = evidence.run(change, change.workspace, [TS_FILE])
    assert cases is not None, error                         # 结果文件在 {scratch} 里，经包装也收得到
    cwd, scratch = log.read_text().splitlines()[0].split()
    assert cwd == str(change.workspace) and Path(scratch).name.startswith("aipm-check-")
    env_file = log.with_name("wrapped.log.env").read_text()
    assert "AIPM_WORKSPACE=" in env_file and "DEPLOY_TOKEN" not in env_file and "AIPM_SIGNING_KEY" not in env_file


# ---------- 不变量 3：复用不能放过问题 ----------

COUNT = 'echo run >> "$AIPM_PROJECT_ROOT/.aipm/count-{name}" && '


def counted(ws, name: str) -> int:
    path = ws.root / ".aipm" / f"count-{name}"
    return len(path.read_text().splitlines()) if path.is_file() else 0


@pytest.fixture
def counting(deploying):
    set_config(deploying, f"test: {json.dumps(TEST_COMMAND)}", f"test: {json.dumps(COUNT.format(name='test') + TEST_COMMAND)}")
    checks.forget()
    yield deploying
    checks.forget()


def test_same_commit_clean_tree_same_command_is_run_once_and_marked_as_reused(counting):
    ws = counting
    change = Project(ws.root).change(CHG)
    first = {r.id: r for r in gates.run(change, "deploy")}
    with history.gate_purpose("submit"):
        second = {r.id: r for r in gates.run(change, "deploy")}
    assert counted(ws, "test") == 1
    assert not first["R1"].reused and second["R1"].reused and second["R1"].status == "pass"
    rows = [e for e in history.read(change.project) if e["type"] == "gates"]
    assert next(r for r in rows[-1]["results"] if r["id"] == "R1")["reused"] is True  # 记录里写明是复用的
    assert all("seconds" in r for r in rows[-1]["results"])


def test_a_new_commit_an_uncommitted_change_or_a_new_config_runs_again(counting):
    ws = counting
    change = Project(ws.root).change(CHG)
    gates.run(change, "deploy")
    (ws.work / "notes.txt").write_text("没提交的改动", encoding="utf-8")       # 工作区不干净：不复用
    gates.run(change, "deploy")
    assert counted(ws, "test") == 2
    ws.commit_all("新的提交")                                                 # 新的提交：不复用
    gates.run(change, "deploy")
    assert counted(ws, "test") == 3
    set_config(ws, "  env: []\n  # 复用", '  env: ["SOMETHING"]\n  # 复用')     # 环境配置变了：不复用
    gates.run(change, "deploy")
    assert counted(ws, "test") == 4
    set_config(ws, "  reuse: true", "  reuse: false")                         # 关掉：每次都运行
    gates.run(change, "deploy")
    gates.run(change, "deploy")
    assert counted(ws, "test") == 6


def test_fresh_and_forget_always_run_for_real(counting):
    ws = counting
    change = Project(ws.root).change(CHG)
    gates.run(change, "deploy")
    with checks.fresh():  # 发布之前的重新判定（release.ready 里按策略的那一步用它）
        gates.run(change, "deploy")
    assert counted(ws, "test") == 2
    checks.forget()       # agent 会话运行过之后
    gates.run(change, "deploy")
    assert counted(ws, "test") == 3


def test_reruns_and_must_fail_checks_are_never_reused(started, monkeypatch):
    """重跑区分偶发、V7 改动之前的“必须失败”，每次都真的运行：在同一个进程里把 develop 闸门跑两遍，次数照样翻倍。"""
    ws = started
    set_config(ws, 'test_report: ""', f"test_report: {json.dumps(COUNT.format(name='report') + REPORT)}")
    set_config(ws, "  skip: true", "  skip: false")
    finish(ws, monkeypatch, "test_ts01_redirect src/onboarding/impl.txt\n")
    assert ws.run("develop", "merge")[0] == 0
    checks.forget()
    change = Project(ws.root).change(CHG)
    gates.run(change, "develop")
    once = counted(ws, "report")
    gates.run(change, "develop")
    twice = counted(ws, "report")
    times = evidence.times(change)
    # 第一遍：当前代码 1 次 + 改动之前 times 次；第二遍：当前代码复用，改动之前照样 times 次
    assert once == 1 + times and twice == once + times
    checks.forget()


def test_flaky_reruns_run_for_real_even_when_the_first_run_is_reused(counting):
    ws = counting
    flag = ws.root / ".aipm" / "fail-once"
    command = COUNT.format(name="test") + f'if [ -f {flag} ]; then rm {flag}; exit 1; fi; ' + TEST_COMMAND
    set_config(ws, f"test: {json.dumps(COUNT.format(name='test') + TEST_COMMAND)}", f"test: {json.dumps(command)}")
    change = Project(ws.root).change(CHG)
    flag.write_text("1")
    results = {r.id: r for r in gates.run(change, "deploy")}
    assert counted(ws, "test") == 2  # 失败了一次，重跑一次（真的运行）
    assert "运行了 2 次" in "".join(results["R1"].messages)
    # 记着的是最新的真实结果（重跑通过的那次）：下一次闸门运行复用它，不会把同一次偶发再判一遍
    again = {r.id: r for r in gates.run(change, "deploy")}
    assert counted(ws, "test") == 2 and again["R1"].reused and again["R1"].status == "pass"
    assert "偶发" not in "".join(again["R1"].messages) and "运行了" not in "".join(again["R1"].messages)


def test_reused_results_live_only_in_this_process(counting):
    """复用的结果只在这个进程的内存里：本机的耗时文件被改、被删都不影响判定，引擎从不读它。"""
    ws = counting
    change = Project(ws.root).change(CHG)
    gates.run(change, "deploy")
    timings = ws.root / ".aipm" / "timings.jsonl"
    assert timings.is_file()
    timings.write_text('{"kind": "check", "check": "test", "code": 0, "reused": false}\n' * 3)
    checks.forget()
    gates.run(change, "deploy")
    assert counted(ws, "test") == 2
    assert not list((ws.root / ".aipm").glob("**/*memo*"))


def test_release_commands_do_not_get_the_claude_token(started, monkeypatch):
    """发布类命令用完整的环境，但给 AI 会话用的 Claude 登录令牌（工作台的启动脚本放进调度器环境）去掉。"""
    from aipm import repo

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-example-token")
    monkeypatch.setenv("DEPLOY_KEY", "abc")
    env = repo.command_env(Project(started.root))
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and env["DEPLOY_KEY"] == "abc"
