"""演练脚本（scripts/run_drill.py）不留东西，引擎里没有为演练写的特例（审查报告第 6 批的不变量 5、6）。

完整的演练要几分钟、要一个 waitress 的克隆，不在这里跑（最后单独跑一次，见 docs/design/drill.md）。这里核对的是机制：
- 线上服务进程被停掉、端口空出来：正常结束、准备项目时出错、被中断都一样；
- 准备项目时出错如实报错（不是 git 仓库、克隆失败），不改动原克隆，不往 AIPM 仓库写东西，临时密钥只在它自己的目录里；
- 引擎代码里不出现 waitress、pytest 专用的分支。
"""
from __future__ import annotations

import ast
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_develop import dev, started  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_dummy_server(live: Path, port: int) -> int:
    """和发布脚本一样的做法：后台进程、进程号记在 server.pid。"""
    live.mkdir(parents=True, exist_ok=True)
    p = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    (live / "server.pid").write_text(str(p.pid))
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    return p.pid


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # 已经结束、等着被收尸的不算
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:
        return True


def test_stop_live_stops_the_service_and_frees_the_port(tmp_path):
    import drill_waitress as play
    port = free_port()
    pid = start_dummy_server(tmp_path / "live", port)
    assert not play.port_free(port)
    notes = play.stop_live(tmp_path / "live", port)
    assert not alive(pid) and play.port_free(port), notes
    assert any("已空出" in n for n in notes)


def test_an_interrupted_drill_still_stops_the_service(tmp_path, monkeypatch):
    """准备好线上服务之后被中断（Ctrl-C、SIGTERM）：finally 里一样停掉它。"""
    import run_drill
    port = free_port()
    started = {}

    def setup(self):
        started["pid"] = start_dummy_server(self.live, self.port)
        raise KeyboardInterrupt

    monkeypatch.setattr(run_drill.Drill, "setup", setup)
    monkeypatch.setattr(sys, "argv", ["run_drill.py", "--dir", str(tmp_path / "d" / "waitress"), "--port", str(port),
                                      "--source", str(tmp_path / "none")])
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        code = run_drill.main()
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    assert code != 0
    import drill_waitress as play
    assert not alive(started["pid"]) and play.port_free(port)


def _snapshot_repo() -> str:
    """AIPM 仓库的状态，包括被忽略的文件（__pycache__ 也算）。"""
    return subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--ignored", "--untracked-files=all", "--", "scripts", "src"],
                          capture_output=True, text=True).stdout


@pytest.mark.parametrize("how", ["not-a-repo", "bad-url"])
def test_a_failed_setup_reports_honestly_and_leaves_nothing(tmp_path, how):
    port = free_port()
    before = _snapshot_repo()
    source = tmp_path / "plain-dir"
    source.mkdir()
    args = ["--source", str(source)] if how == "not-a-repo" else ["--repo-url", str(tmp_path / "no-such-repo.git")]
    r = subprocess.run([sys.executable, str(SCRIPTS / "run_drill.py"), "--dir", str(tmp_path / "d" / "waitress"), "--port", str(port), *args],
                       capture_output=True, text=True, timeout=120, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    out = r.stdout + r.stderr
    assert r.returncode != 0
    if how == "not-a-repo":
        assert "不是一个 git 仓库" in out, out
    else:
        assert "克隆" in out and "失败" in out, out
    assert f"端口 {port}：已空出" in out
    assert _snapshot_repo() == before  # 没往 AIPM 仓库里写任何东西（包括 __pycache__）
    keys = [p for p in tmp_path.rglob("approver-key*")]
    assert all(str(p).startswith(str(tmp_path / "d")) for p in keys)


def test_the_source_clone_is_left_untouched(tmp_path):
    """从本地克隆复制（--no-hardlinks），演练之后原克隆的 HEAD、引用、工作区状态和开始时一样。只走复制这一步。"""
    import run_drill
    source = tmp_path / "src-clone"
    subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
    (source / "x.txt").write_text("x")
    subprocess.run(["git", "-C", str(source), "add", "x.txt"], check=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x"], check=True)

    from types import SimpleNamespace
    args = SimpleNamespace(agents="fake", dir=str(tmp_path / "d" / "waitress"), port=free_port(), source=str(source), repo_url=None,
                           ref=None, base_branch="main", full_suite=False, no_reuse=False, approver="drill-approver", engine=None)
    drill = run_drill.Drill(args)
    drill.root.parent.mkdir(parents=True, exist_ok=True)
    commit = drill.obtain()
    drill.git("commit", "--allow-empty", "-q", "-m", "演练里的提交")
    assert drill.git("remote") == ""  # 远端去掉了：演练不往任何地方推送
    assert any("没有改动" in n for n in drill.cleanup())
    assert subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip() == commit


# ---------- 演练的隔离模式（--isolated）：配置保留隔离、如实数出隔离了没有 ----------

def _template() -> str:
    return (REPO / "templates" / "config" / "aipm.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("replace", [False, True])
def test_the_isolated_drill_keeps_isolation_required_and_the_engine_accepts_its_config(tmp_path, replace):
    """--isolated 不去掉 isolation 一节：mode 仍是 required，按策略发布仍要求隔离；运行测试的检查命令放开网络
    （waitress 的测试要在本机绑定端口）；代替 Claude Code 的命令沙箱只在人加了 --replace-claude-sandbox 时写。"""
    import yaml
    import run_drill
    from aipm import checks, isolation
    from aipm.repo import Project

    text = run_drill.isolated_config(_template(), replace)
    data = yaml.safe_load(text)
    assert data["isolation"]["mode"] == "required"
    assert data["auto_release"]["require_isolation"] is True
    assert data["isolation"]["network"] == list(run_drill.ISOLATED_NETWORK) and set(run_drill.ISOLATED_NETWORK) <= set(checks.KINDS)
    assert data["isolation"]["session"]["replace_claude_sandbox"] is replace
    (tmp_path / "aipm.yaml").write_text(text, encoding="utf-8")
    conf = isolation.settings(Project(tmp_path))  # 引擎读这份配置：没有写错的地方，读出来的和写的一样
    assert conf["configured"] and conf["mode"] == "required" and not conf["errors"], conf["errors"]
    assert conf["network"] == list(run_drill.ISOLATED_NETWORK) and conf["session_replace_sandbox"] is replace
    # 默认的演练（不开隔离）照旧去掉这一节
    import run_scenario
    assert "isolation" not in yaml.safe_load(run_scenario.without_isolation(_template()))


@pytest.mark.parametrize("isolated", [True, False])
def test_the_drill_writes_its_whole_project_config_with_and_without_isolation(tmp_path, isolated, capsys):
    """演练对 aipm init 写出的配置（就是模板）做的全部改写都对得上；--isolated 时隔离留着、说明换成隔离的说法，
    不加时和以前一样去掉。只走写配置这一步，不启动任何东西。"""
    import yaml
    import run_drill
    import run_scenario
    from types import SimpleNamespace
    from aipm import isolation
    from aipm.repo import Project

    args = SimpleNamespace(agents="real", dir=str(tmp_path / "d" / "waitress"), port=free_port(), source=str(tmp_path / "none"), repo_url=None,
                           ref=None, base_branch="main", full_suite=False, no_reuse=False, approver="drill-approver", engine=None,
                           claude="/opt/somewhere/claude", budget="2.00", minutes=20, max_cost="15", isolated=isolated,
                           replace_claude_sandbox=isolated)
    drill = run_drill.Drill(args)
    drill.root.mkdir(parents=True)
    (drill.root / "aipm.yaml").write_text(_template(), encoding="utf-8")  # aipm init 原样复制模板
    drill.configure("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDrillOnlyNotARealKey")
    data = yaml.safe_load((drill.root / "aipm.yaml").read_text(encoding="utf-8"))
    conf = isolation.settings(Project(drill.root))
    said = capsys.readouterr().out
    assert "/opt/somewhere/claude" in data["agents"]["command"] and data["approvals"]["approvers"][0]["name"] == "drill-approver"
    if isolated:
        assert conf["configured"] and conf["mode"] == "required" and not conf["errors"] and conf["session_replace_sandbox"] is True
        assert data["auto_release"]["require_isolation"] is True
        assert drill.isolation_note == run_drill.ISOLATED and run_drill.ISOLATED in said and run_scenario.UNISOLATED not in said
        assert drill.isolation_result.startswith("on")
    else:
        assert not conf["configured"] and data["auto_release"]["require_isolation"] is False
        assert drill.isolation_note == run_scenario.UNISOLATED and run_scenario.UNISOLATED in said
        assert drill.isolation_result.startswith("off") and drill.isolation_check() == {}

@pytest.mark.parametrize("token", [True, False])
def test_the_drill_passes_a_long_lived_model_login_to_sessions_only(tmp_path, monkeypatch, token):
    """终端里设了 CLAUDE_CODE_OAUTH_TOKEN（claude setup-token）时，演练把名字列进 agents.env：隔离里的会话不用去刷新钥匙串里的凭据。
    只列名字；检查命令的白名单不动。没设时配置和以前一样。"""
    import yaml
    import run_drill
    from types import SimpleNamespace

    for name in run_drill.MODEL_LOGIN_ENV:
        monkeypatch.delenv(name, raising=False)
    if token:
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "not-a-real-token")
    args = SimpleNamespace(agents="real", dir=str(tmp_path / "d" / "waitress"), port=free_port(), source=str(tmp_path / "none"), repo_url=None,
                           ref=None, base_branch="main", full_suite=False, no_reuse=False, approver="drill-approver", engine=None,
                           claude="/opt/somewhere/claude", budget="2.00", minutes=20, max_cost="15", isolated=True,
                           replace_claude_sandbox=True)
    drill = run_drill.Drill(args)
    drill.root.mkdir(parents=True)
    (drill.root / "aipm.yaml").write_text(_template(), encoding="utf-8")
    drill.configure("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDrillOnlyNotARealKey")
    text = (drill.root / "aipm.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert data["agents"]["env"] == (["CLAUDE_CODE_OAUTH_TOKEN"] if token else []) and data["checks"]["env"] == []
    assert "not-a-real-token" not in text
    with pytest.raises(SystemExit, match="agents.env"):
        run_drill.pass_login_env("agents:\n  env: []\n", ["CLAUDE_CODE_OAUTH_TOKEN"])


def test_the_isolated_drill_refuses_a_template_it_does_not_recognise():
    """模板变了、脚本认不出要改的那几行时停下，不悄悄写出一份没有隔离或没放开网络的配置。"""
    import run_drill
    for broken in (_template().replace("  mode: required\n", "  mode: warn\n", 1),
                   _template().replace("  network: []\n", "  network: [test]\n", 1),
                   _template().replace("  require_isolation: true\n", "  require_isolation: false\n", 1)):
        with pytest.raises(SystemExit):
            run_drill.isolated_config(broken, True)


@pytest.mark.parametrize("flags, said", [(["--isolated"], "--isolated 只用于 --agents real"),
                                         (["--agents", "real", "--replace-claude-sandbox", "--claude", sys.executable], "要和 --isolated 一起用")])
def test_isolation_flags_that_cannot_work_are_refused_before_anything_is_created(tmp_path, flags, said):
    r = subprocess.run([sys.executable, str(SCRIPTS / "run_drill.py"), "--dir", str(tmp_path / "d" / "waitress"), *flags],
                       capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert r.returncode == 2 and said in r.stderr, r.stdout + r.stderr
    assert not (tmp_path / "d").exists()


def test_the_isolated_drill_counts_what_was_really_isolated():
    """报告按引擎的记录数：有一个会话或一次检查没在隔离里、或修复按策略发布而记录里没有成立的 isolated 条件，就不算通过。"""
    import run_drill
    inside, outside = {"isolation": "isolated"}, {"isolation": "unisolated"}
    ok = [{"id": "engine_incident", "ok": True}, {"id": "isolated", "ok": True}]
    good = run_drill.isolation_summary([inside, inside], [inside], "policy", ok)
    assert good["problems"] == [] and good["policy_isolated"] is True and good["sessions"] == {"isolated": 2, "other": [], "total": 2}
    assert run_drill.isolation_summary([inside], [inside], "human", None)["problems"] == []  # 人确认的发布不看策略的条件
    assert run_drill.isolation_summary([inside], [inside], None, None)["problems"] == []    # 没有发布：由故障记分说明，不算隔离的问题
    for sessions, checks_, via, conds, said in (
            ([inside, outside], [inside], "policy", ok, "1 个会话没有记为在隔离里运行"),
            ([inside, {}], [inside], "policy", ok, "1 个会话没有记为在隔离里运行"),        # 旧记录没有这个字段：不当成隔离了
            ([inside], [inside, {"isolation": "legacy"}], "policy", ok, "1 次检查命令没有记为在隔离里运行"),
            ([], [inside], "policy", ok, "没有一个会话的记录"),
            ([inside], [inside], "policy", [{"id": "isolated", "ok": False}], "没有成立的 isolated 条件"),
            ([inside], [inside], "policy", [{"id": "engine_incident", "ok": True}], "没有成立的 isolated 条件"),
            ([inside], [inside], "policy", None, "没有成立的 isolated 条件")):
        problems = run_drill.isolation_summary(sessions, checks_, via, conds)["problems"]
        assert any(said in x for x in problems), (said, problems)


# ---------- 真实 agent 模式注入的问题：发布前的检查都测不到，线上的普通用户才碰到 ----------

def test_the_injected_outage_only_hits_what_the_health_probe_sends():
    """注入的问题只在“健康探测的 User-Agent、没带请求 ID”的请求上出现：发布后检查（带请求 ID）、别的客户端、
    测试用的假请求对象都走不到。2026-12-03 第一次真实运行时注入的是“真实的连接一律报错”，被项目自己的测试在批准发布时拦住了。"""
    import drill_waitress as play

    class WSGITask:
        def execute(self):
            return "served"

    scope = {"WSGITask": WSGITask}
    exec(play.LATENT, scope)  # 和演练一样：接在 task.py 的末尾
    task = lambda request: type("T", (scope["WSGITask"],), {"request": request})()
    request = lambda **headers: type("R", (), {"headers": headers})()
    with pytest.raises(RuntimeError):
        task(request(USER_AGENT=play.PROBE_AGENT, HOST="127.0.0.1")).execute()          # 健康探测：普通用户
    assert task(request(USER_AGENT=play.PROBE_AGENT, X_REQUEST_ID="drill-probe-1")).execute() == "served"  # 发布后检查
    assert task(request(USER_AGENT="Python-urllib/3.12")).execute() == "served"         # 别的客户端（测试里的请求）
    assert task(request()).execute() == "served"
    assert task(object()).execute() == "served"                                          # 测试用的假请求对象，没有 headers
    # 探测脚本发的就是这个 User-Agent；发布后检查带请求 ID，健康探测不带
    assert f'"User-Agent": "{play.PROBE_AGENT}"' in play.PROBE
    assert "--with-request-id" in play.VERIFY and "--with-request-id" not in play.HEALTH
    assert play.LIVE_CONFIG["request_id_header"].upper().replace("-", "_") == "X_REQUEST_ID"

# ---------- 不变量 6：不为演练写特例 ----------

def test_the_engine_has_no_waitress_or_pytest_branches():
    """引擎的代码（不算文档字符串）里不出现 waitress，也不出现 pytest：项目的差异都在项目的配置和脚本里。"""
    hits = []
    for path in sorted((REPO / "src" / "aipm").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
                if "waitress" in n.value.lower() or "pytest" in n.value.lower():
                    hits.append(f"{path.name}:{n.lineno} {n.value[:60]!r}")
            if isinstance(n, ast.Name) and ("waitress" in n.id.lower() or "pytest" in n.id.lower()):
                hits.append(f"{path.name}:{n.lineno} {n.id}")
    assert not hits, hits


# ---------- 真实仓库接进来时：主干的名字、忽略规则、提交钩子 ----------

def test_init_uses_the_checked_out_trunk_and_warns_about_ignored_engine_files(tmp_path, monkeypatch):
    from aipm import cli
    repo_dir = tmp_path / "proj"
    subprocess.run(["git", "init", "-q", "-b", "develop", str(repo_dir)], check=True)
    (repo_dir / ".gitignore").write_text("changes/\n/.aipm\n", encoding="utf-8")
    monkeypatch.chdir(repo_dir)
    assert cli.main(["init"]) == 0
    assert "base_branch: develop\n" in (repo_dir / "aipm.yaml").read_text(encoding="utf-8")
    ignore = (repo_dir / ".gitignore").read_text(encoding="utf-8")
    assert ignore == "changes/\n/.aipm\n"  # 项目自己的忽略规则不改
    out = subprocess.run([sys.executable, "-m", "aipm", "init"], cwd=repo_dir, capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": str(REPO / "src")}).stdout
    assert "base_branch" not in out  # 已有的 aipm.yaml 不改
    from aipm.cli import _ignored_engine_paths
    warned = _ignored_engine_paths(repo_dir)
    assert warned and "changes/CHG-0001/intent.md" in warned[0] and ".gitignore" in warned[0]


def test_init_leaves_no_uncommitted_change_in_the_projects_own_files(tmp_path, monkeypatch):
    """接入只新增文件：项目已有的文件一处不改，.aipm/ 也不出现在 git status 里，不会挡住要求没有未提交修改的发布脚本。"""
    from aipm import cli
    repo_dir = tmp_path / "proj"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo_dir)], check=True)
    (repo_dir / ".gitignore").write_text("dist/\n", encoding="utf-8")
    g = ["git", "-C", str(repo_dir), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*g, "add", "-A"], check=True)
    subprocess.run([*g, "commit", "-q", "-m", "x"], check=True)
    monkeypatch.chdir(repo_dir)
    assert cli.main(["init"]) == 0
    assert subprocess.run([*g, "diff", "--quiet", "HEAD"]).returncode == 0
    status = subprocess.run([*g, "status", "--porcelain", "-uall"], capture_output=True, text=True, check=True).stdout
    assert "aipm.yaml" in status and ".aipm/" not in status
    # 状态目录是单独的检出，照样能提交
    assert cli.main(["new", "--title", "x", "--by", "alice"]) == 0
    tracked = subprocess.run(["git", "-C", str(repo_dir / ".aipm" / "state"), "ls-files"], capture_output=True, text=True, check=True).stdout
    assert "changes/CHG-0001/status.yaml" in tracked


def test_engine_merges_ignore_project_hooks_and_signing(started, monkeypatch):
    """项目装了拒绝一切的 commit-msg、pre-merge-commit 钩子，要求签名（签名程序不可用）：引擎自己的合并照样做得了，作者是 aipm。"""
    ws = started
    ws.finish_all_work(monkeypatch)
    hooks = ws.root / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("commit-msg", "pre-merge-commit", "pre-commit"):
        (hooks / name).write_text("#!/bin/sh\necho 项目的钩子拒绝了 >&2\nexit 1\n", encoding="utf-8")
        (hooks / name).chmod(0o755)
    subprocess.run(["git", "-C", str(ws.root), "config", "commit.gpgsign", "true"], check=True)
    subprocess.run(["git", "-C", str(ws.root), "config", "gpg.program", "false"], check=True)
    code, out = ws.run("develop", "merge")
    assert code == 0, out
    author = subprocess.run(["git", "-C", str(ws.work), "log", "-1", "--format=%an"], capture_output=True, text=True).stdout.strip()
    assert author == "aipm"


# ---------- 会话里只放行快速检查 ----------

def test_the_drill_only_lets_sessions_run_the_quick_check(tmp_path):
    import drill_waitress as play
    """演练的配置不再给 dev、test 放行任意的 pytest 调用：只有项目的快速检查（ops/quick_test.py），由引擎的守卫要求写明目标；
    全部测试的命令（commands.test）不变，由引擎在合并之后运行。"""
    import yaml
    import run_drill
    from types import SimpleNamespace
    from aipm import guard
    from aipm.repo import Project

    args = SimpleNamespace(agents="real", dir=str(tmp_path / "d" / "waitress"), port=free_port(), source=str(tmp_path / "none"), repo_url=None,
                           ref=None, base_branch="main", full_suite=False, no_reuse=False, approver="drill-approver", engine=None,
                           claude="/opt/somewhere/claude", budget="2.00", minutes=20, max_cost="15", isolated=False,
                           replace_claude_sandbox=False)
    drill = run_drill.Drill(args)
    drill.root.mkdir(parents=True)
    (drill.root / "aipm.yaml").write_text(_template(), encoding="utf-8")
    drill.configure("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDrillOnlyNotARealKey")
    data = yaml.safe_load((drill.root / "aipm.yaml").read_text(encoding="utf-8"))
    assert data["agents"]["bash"]["dev"] == [] and data["agents"]["bash"]["test"] == []
    assert data["agents"]["quick_check"] == f"{sys.executable} ops/quick_test.py" == drill.commands["quick"]
    assert guard.quick_check(Project(drill.root), "dev") == data["agents"]["quick_check"]
    assert data["commands"]["test"].endswith(" tests") and "quick_test" not in data["commands"]["test"]
    assert "ops/quick_test.py" in play.ops_files() and "直接调用 pytest 会被拦截" in play.claude_md(drill.commands)
    assert f"{drill.commands['quick']} <测试文件或用例>" in play.claude_md(drill.commands)


def test_the_quick_check_runs_only_named_tests_and_refuses_the_ones_that_hang(tmp_path):
    import drill_waitress as play
    """快速检查脚本本身：不写目标不运行；起不了的 test_functional.py 直接拒绝（不等它卡到超时）；写明的测试带着项目的
    pytest 选项运行（-o pythonpath=src），从子目录里调用也一样；--full-suite 的演练不排除。"""
    root = tmp_path / "proj"
    for rel, body in {"ops/quick_test.py": play.quick_test_script(False), "src/pkg.py": "VALUE = 1\n",
                      "tests/test_a.py": "import pkg\n\ndef test_ok():\n    assert pkg.VALUE == 1\n\ndef test_bad():\n    assert pkg.VALUE == 2\n",
                      "tests/test_functional.py": "def test_never():\n    raise SystemExit('不该运行')\n"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body, encoding="utf-8")
    run = lambda *a, cwd=root: subprocess.run([sys.executable, str(root / "ops" / "quick_test.py"), *a], cwd=cwd, capture_output=True, text=True)
    for bare in ((), ("-q",), ("tests/missing.py",)):
        done = run(*bare)
        assert done.returncode != 0 and "只运行和这次改动相关的测试" in done.stderr and "passed" not in done.stdout
    done = run("tests/test_functional.py")
    assert done.returncode != 0 and "起不了" in done.stderr and "不该运行" not in done.stdout + done.stderr
    done = run("tests/test_a.py::test_ok")
    assert done.returncode == 0 and "1 passed" in done.stdout, done.stdout + done.stderr
    done = run("test_a.py", "-k", "test_ok", cwd=root / "tests")
    assert done.returncode == 0 and "1 passed" in done.stdout, done.stdout + done.stderr
    done = run("tests/test_a.py")
    assert done.returncode == 1 and "1 failed, 1 passed" in done.stdout
    assert "EXCLUDES = []" in play.quick_test_script(True) and "'--ignore=tests/test_functional.py'" in play.quick_test_script(False)
    compile(play.quick_test_script(True), "quick_test.py", "exec")
