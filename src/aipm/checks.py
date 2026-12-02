"""项目的检查命令的唯一执行入口（审查报告 G4、G5；规则见 docs/design/02-engine.md 第 20 节）。

检查命令 = 引擎为了下结论而运行的项目命令，执行的是 agent 写的代码：
  test（V2、R1）、test_report（V7、V8、V9）、mutation（V7 的变异检查）、export_openapi 和 check_schema（R2）、
  发布方案的回滚演练（R5）、AI 配置回归的 evals.test_command、quality_gates 里配置的检查（Q 加数字的闸门）、
  契约种类的兼容性和一致性核对（contracts.kinds 的 compat、conform，G2、A5、R2）、把会话的输出转换成用量的 agents.usage.command
  （它处理的是 agent 的输出，审查报告 G8）。
它们都经过 run()，引擎的别处不直接运行它们（tests/test_checks.py 扫描源码核对）：

- 在哪里执行：aipm.yaml 的 checks.wrapper（容器、远程执行、换一个解释器），默认本机直接运行。引擎只收结果：
  退出码、输出、逐个用例的结果文件。
- 环境变量用白名单：运行必需的几个、引擎给的 AIPM_PROJECT_ROOT / AIPM_WORKSPACE / AIPM_CHANGE / AIPM_BASE_BRANCH /
  AIPM_TEST_REPORT，加上 checks.env 里列出的。不带审批的签名密钥，不带调度器环境里的其余变量（发布凭据就在那里）。
- 复用：只在同一个进程里、同一个提交、工作区没有未提交的改动、同一条命令、同样的环境配置时复用（checks.reuse）。
  重跑区分偶发、“必须失败”的核对、发布之前的重新判定（fresh()）每次都真的运行。agent 会话运行过之后忘掉（forget()）。
  结果只在这个进程的内存里，agent 改不了。
- 每次运行（含复用的）记一行耗时到 .aipm/timings.jsonl：本机的诊断数据，不是状态，引擎不读它做任何判断。

发布类命令（发布、发布后检查、回滚、健康探测、取数、on_incident、on_urgent）不经过这里：它们要发布凭据，用完整的环境
（repo.command_env）。agent 会话由 agents.launch 启动（自己的白名单，agents.session_env）。
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import proc
from .repo import Change, GitFailure, Project, git, git_run, now

KINDS = ("test", "test_report", "export_openapi", "check_schema", "rehearsal", "eval_test", "mutation", "quality",
         "contract_compat", "contract_conform", "usage")
# 运行所必需的几个；LC_* 也传。和 agent 会话的白名单（agents.SESSION_ENV）同一个思路，但不带任何 AIPM_*（下面单独给）
BASE_ENV = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LANGUAGE", "TERM", "TZ", "__CF_USER_TEXT_ENCODING")
TIMINGS = ".aipm/timings.jsonl"


@dataclass
class Ran:
    """一次检查命令的结果。timed_out 时 returncode 是 None。report 是逐个用例的结果文件（JUnit XML）的内容，没写时是 None。"""
    kind: str
    command: str
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    report: str | None = None
    seconds: float = 0.0
    reused: bool = False
    timed_out: bool = False
    where: str = ""
    isolation: str = ""  # isolated、unisolated（mode: warn，隔离用不上）、legacy（没有 isolation 这一节）

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def tail(self, lines: int = 15) -> str:
        return "\n".join((self.stdout + self.stderr).strip().splitlines()[-lines:])


@dataclass
class _Memo:
    results: dict = field(default_factory=dict)
    log: list = field(default_factory=list)  # 这个进程里每次运行（含复用的）：给闸门标明“结果是复用的”、给演练统计
    fresh: int = 0


_memo = _Memo()
_lock = threading.Lock()


def settings(project: Project) -> dict:
    conf = project.config.get("checks") or {}
    return {"wrapper": str(conf.get("wrapper") or "").strip(), "env": [str(x) for x in conf.get("env") or []],
            "reuse": conf.get("reuse", True) is not False}


def env(project: Project, change: Change | None = None, **extra: str) -> dict:
    """检查命令的环境变量（白名单）。审批的签名密钥、发布凭据、调度器环境里的其余变量都不在里面。"""
    from . import forge  # 避免循环导入

    listed = settings(project)["env"]
    secret = forge.secret_env(project)  # 代码托管平台的令牌：checks.env 里列了也不给（第 21 节）

    def wanted(name: str) -> bool:
        if name.startswith("AIPM_") or name in secret:
            return False  # 引擎的变量只给下面这几个，AIPM_SIGNING_KEY、AIPM_BRIDGE_KEY、AIPM_ROLE、AIPM_STATE_ROOT 都不给
        if name in BASE_ENV or name.startswith("LC_"):
            return True
        return any(name == x or (x.endswith("*") and name.startswith(x[:-1])) for x in listed)

    out = {k: v for k, v in os.environ.items() if wanted(k)}
    out.update(AIPM_PROJECT_ROOT=str(project.root), AIPM_BASE_BRANCH=project.base)
    if change is not None:
        out.update(AIPM_CHANGE=change.id, AIPM_WORKSPACE=str(change.workspace))
    out.update(extra)
    return out


@contextmanager
def fresh():
    """这段时间里的检查一律真的运行，不用更早的结果：发布之前的重新判定（文档里写着“当场重新运行”的地方）。"""
    with _lock:
        _memo.fresh += 1
    try:
        yield
    finally:
        with _lock:
            _memo.fresh -= 1


def forget() -> None:
    """忘掉这个进程里的结果。agent 会话运行过之后调用：会话可能改了被 git 忽略的文件（构建产物），提交和干净与否看不出来。"""
    with _lock:
        _memo.results.clear()


def runs() -> list[dict]:
    """这个进程里每次运行的记录（含复用的），按时间顺序。"""
    return list(_memo.log)


def _state_of(cwd: Path) -> str | None:
    """cwd 现在的提交，工作区有未提交的改动（含未跟踪的文件）或不在 git 里时返回 None：这时不复用。"""
    try:
        head = git(cwd, "rev-parse", "--verify", "--quiet", "HEAD")
        if not head or not (cwd / ".git").exists():
            return None
        dirty = git(cwd, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
        return head if dirty == "" else None
    except GitFailure:
        return None  # 判定不了干不干净：真的运行


def run(project: Project, kind: str, template: str, *, cwd: Path, change: Change | None = None, subs: dict | None = None,
        report: bool = False, timeout: float = 1800, reuse: bool = True, where: str = "") -> Ran:
    """运行一条检查命令。template 里的 {tests} 等按 subs 替换，{report} 换成结果文件的路径（也在 AIPM_TEST_REPORT 里）。

    reuse=False：一定真的运行（重跑区分偶发、“必须失败”的核对）。fresh() 里同样。"""
    assert kind in KINDS, kind
    from . import isolation  # 避免循环导入
    conf = settings(project)
    # 操作系统级的隔离（第 26 节）：mode: required 而隔离用不上、自检不过时不运行，闸门失败、归人（不退回成不隔离地运行）
    plan = isolation.plan(project, "check")
    if plan.status == "refused":
        raise isolation.NotIsolated(plan.label())
    scratch = Path(tempfile.mkdtemp(prefix="aipm-check-"))
    control = isolation.control_dir() if plan.isolated else None
    try:
        report_path = scratch / "report.xml"
        command = template
        for key, value in (subs or {}).items():
            command = command.replace("{" + key + "}", value)
        shown = command  # 复用的键：{report} 还没替换，每次的临时路径不同
        extra = {"AIPM_TEST_REPORT": str(report_path)} if report else {}
        if report:
            command = command.replace("{report}", shlex.quote(str(report_path)))
        variables = env(project, change, **extra)
        # 键在开着复用时总要算：真的运行的结果（包括重跑、fresh() 里的）也记下来，最新的结果为准。
        # 否则重跑通过之后记着的还是第一次的失败，下一次闸门运行复用它，同一次偶发会被判两次
        key = None
        if conf["reuse"]:
            head = _state_of(Path(cwd))
            if head:
                stable = {k: v for k, v in variables.items() if k != "AIPM_TEST_REPORT"}
                # 环境配置：包装命令、checks.env 的名单（列了却没设置的变量也算配置变了）、实际传下去的变量
                key = (str(Path(cwd).resolve()), head, kind, shown, conf["wrapper"], tuple(conf["env"]), tuple(sorted(stable.items())),
                       plan.status, plan.runner.name if plan.runner else "")
        with _lock:
            hit = _memo.results.get(key) if key and reuse and not _memo.fresh else None
        if hit is not None:
            ran = Ran(**{**hit, "reused": True, "seconds": 0.0, "where": where})
            if report and ran.report is not None:
                report_path.write_text(ran.report, encoding="utf-8")
            _note(project, change, ran)
            return ran
        actual = command
        rules = None
        if plan.isolated:
            # 命令参数里引擎给的文件（{lines}、契约的 {old}/{new}、用量的 {output}）要读得到
            given = [t for v in (subs or {}).values() for t in _words(v) if os.path.isabs(t) and os.path.exists(t)]
            rules = isolation.rules_for(project, "check", Path(cwd), scratch, change=change, kind=kind, readable=given, conf=plan.conf)
            (scratch / "tmp").mkdir(exist_ok=True)
            variables.update(rules.env)
        if conf["wrapper"] or (plan.isolated and plan.runner.name == "wrapper"):
            env_file = scratch / "env"
            env_file.write_text("".join(f"{k}={v}\n" for k, v in variables.items() if "\n" not in v), encoding="utf-8")
            spec = scratch / "rules.json"
            if rules is not None:
                spec.write_text(json.dumps(rules.to_json(), ensure_ascii=False), encoding="utf-8")
            actual = (conf["wrapper"].replace("{command}", shlex.quote(command)).replace("{cwd}", shlex.quote(str(cwd)))
                      .replace("{scratch}", shlex.quote(str(scratch))).replace("{env_file}", shlex.quote(str(env_file)))
                      .replace("{rules}", shlex.quote(str(spec))))
        if plan.isolated and plan.runner.name != "wrapper":
            actual = plan.runner.wrap(rules, actual, control)
        clock = time.monotonic()
        try:
            r = proc.run(actual, cwd=cwd, env=variables, timeout=timeout)
            ran = Ran(kind, command, r.returncode, r.stdout, r.stderr, where=where, isolation=plan.status)
        except subprocess.TimeoutExpired as e:
            out = e.output.decode(errors="replace") if isinstance(e.output, bytes) else (e.output or "")
            ran = Ran(kind, command, None, out, "", timed_out=True, where=where, isolation=plan.status)
        ran.seconds = round(time.monotonic() - clock, 3)
        if report and report_path.is_file():
            ran.report = report_path.read_text(encoding="utf-8", errors="replace")
        if key and not ran.timed_out:  # 超时不算一个结果，不复用
            with _lock:
                _memo.results[key] = {k: v for k, v in ran.__dict__.items() if k not in ("reused", "seconds", "where")}
        _note(project, change, ran)
        return ran
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if control is not None:
            shutil.rmtree(control, ignore_errors=True)


def _words(value: str) -> list[str]:
    try:
        return shlex.split(value)
    except ValueError:
        return []


def _note(project: Project, change: Change | None, ran: Ran) -> None:
    row = {"at": now(), "kind": "check", "check": ran.kind, "change": change.id if change else None, "seconds": ran.seconds,
           "reused": ran.reused, "code": ran.returncode, "timed_out": ran.timed_out, "where": ran.where, "isolation": ran.isolation}
    with _lock:
        _memo.log.append(row)
    timing(project, row)


def timing(project: Project, row: dict) -> None:
    """记一行耗时（本机的诊断文件，不是状态；写不了就算了，不影响命令）。"""
    try:
        path = project.root / TIMINGS
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------- 摆出某个提交的内容（V7 的“改动之前的代码”、V9 的“出问题的提交”） ----------

def export(project: Project, root: Path, rev: str, dest: Path, paths: list[str] | None = None, change: Change | None = None,
           purpose: str = "") -> bool:
    """把 rev 的内容摆到 dest（paths 给了只摆这些文件）。和检出一样：按 .gitattributes 做换行、过滤（例如 LFS），
    不按 export-ignore、export-subst 改动内容（git archive 会，项目的测试文件常常就标着 export-ignore）。
    用一个临时的索引文件，不碰仓库的索引和任何工作区。超时、出错抛 GitFailure；rev 不存在返回 False。"""
    clock = time.monotonic()
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aipm-index-") as tmp:
        index = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if git_run(root, "read-tree", rev, env=index).returncode != 0:
            return False
        prefix = f"--prefix={dest}{os.sep}"
        if paths is None:
            r = git_run(root, "checkout-index", "-a", "-f", prefix, env=index, timeout=max(600.0, _timeout()))
        elif paths:
            r = git_run(root, "checkout-index", "-f", "-z", "--stdin", prefix, input="\0".join(paths), env=index,
                        timeout=max(600.0, _timeout()))
        else:
            r = None
    if r is not None and r.returncode != 0:
        raise GitFailure(("checkout-index", rev), "error", r.stderr)
    timing(project, {"at": now(), "kind": "export", "change": change.id if change else None, "rev": rev[:12],
                     "files": "all" if paths is None else len(paths), "seconds": round(time.monotonic() - clock, 3),
                     "purpose": purpose})
    return True


def _timeout() -> float:
    from . import repo
    return repo.GIT_TIMEOUT
