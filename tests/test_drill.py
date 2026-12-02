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
    assert ignore.count(".aipm") == 1  # 已经以 /.aipm 的写法忽略了：不重复加
    out = subprocess.run([sys.executable, "-m", "aipm", "init"], cwd=repo_dir, capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": str(REPO / "src")}).stdout
    assert "base_branch" not in out  # 已有的 aipm.yaml 不改
    from aipm.cli import _ignored_engine_paths
    warned = _ignored_engine_paths(repo_dir)
    assert warned and "changes/CHG-0001/intent.md" in warned[0] and ".gitignore" in warned[0]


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
