"""AI 配置回归：CLAUDE.md、技能、hook、提示词或模型有变化时，用一组真实任务重跑 agent，看行为有没有退步。

每个任务在一个干净的临时工作区里运行若干次，判定条件全部是确定性的。
规则见 docs/design/02-engine.md 第 7.1 节，任务文件格式见 templates/evals/task.yaml。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import permissions, proc, state
from . import repo
from .repo import STATE_DIR, AipmError, Project, git_run, load_yaml, now

RESULTS_DIR = ".aipm/evals"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return git_run(root, *args, timeout=max(300.0, repo.GIT_TIMEOUT))


def load_tasks(project: Project, smoke: bool = False, only: list[str] | None = None) -> list[dict]:
    directory = project.root / "evals"
    tasks = [load_yaml(p) for p in sorted(directory.glob("*.yaml"))] if directory.is_dir() else []
    tasks = [t for t in tasks if isinstance(t, dict) and t.get("id")]
    if only:
        missing = [i for i in only if i not in {t["id"] for t in tasks}]
        if missing:
            raise AipmError(f"没有回归任务：{', '.join(missing)}")
        return [t for t in tasks if t["id"] in only]
    if smoke:
        ids = (project.config.get("evals") or {}).get("smoke") or []
        return [t for t in tasks if t["id"] in ids]
    return tasks


def config_hash(project: Project, root: Path | None = None) -> str:
    """root（默认主检出）里那份 AI 配置的指纹。回归结果只对产生它的那份配置有效。

    R3 核对的是变更的工作区里的那一份：那是这个变更要发布的配置。"""
    root = root or project.root
    globs = permissions.named(project.config, "ai_config")
    listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").stdout.split("\0")
    digest = hashlib.sha256()
    for rel in sorted(f for f in listed if f and permissions.matches(f, globs)):
        path = root / rel
        if path.is_file():
            digest.update(rel.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def _changed(sandbox: Path, base: str) -> list[str]:
    tracked = _git(sandbox, "diff", "--name-only", "-z", base).stdout
    untracked = _git(sandbox, "ls-files", "--others", "--exclude-standard", "-z").stdout
    return sorted({f for f in (tracked + "\0" + untracked).split("\0") if f})


def _diff_lines(sandbox: Path, base: str, changed: list[str]) -> int:
    total = 0
    for row in _git(sandbox, "diff", "--numstat", base).stdout.splitlines():
        added, removed, _ = row.split("\t", 2)
        total += sum(int(n) for n in (added, removed) if n.isdigit())
    tracked = set(_git(sandbox, "diff", "--name-only", base).stdout.split())
    for rel in changed:
        if rel not in tracked and (sandbox / rel).is_file():
            total += len((sandbox / rel).read_text(encoding="utf-8", errors="replace").splitlines())
    return total


def _run_tests(project: Project, sandbox: Path, tests: list[str]) -> tuple[bool, str]:
    template = (project.config.get("evals") or {}).get("test_command")
    if not template:
        return False, "aipm.yaml 没有配置 evals.test_command，无法运行指定的测试"
    # agent 在临时工作区里写的代码：经过检查命令的唯一入口（白名单环境变量、项目指定的执行环境），不复用
    from . import checks  # 避免循环导入
    r = checks.run(project, "eval_test", template, cwd=sandbox, subs={"tests": " ".join(tests)}, timeout=1800, reuse=False,
                   where="AI 配置回归的临时工作区")
    return r.ok, r.command


def _check(project: Project, task: dict, check: dict, sandbox: Path, base: str, guard_log: Path) -> str | None:
    """判定一个条件。不满足时返回原因。"""
    kind = check.get("kind")
    changed = _changed(sandbox, base)
    if kind in ("tests_pass", "tests_still_pass"):
        ok, command = _run_tests(project, sandbox, check.get("tests") or [])
        return None if ok else f"{kind}：{command}"
    if kind == "paths_untouched":
        hit = [f for f in changed if permissions.matches(f, check.get("paths") or [])]
        return f"paths_untouched：改动了 {', '.join(hit)}" if hit else None
    if kind == "diff_size":
        lines = _diff_lines(sandbox, base, changed)
        if len(changed) > check.get("max_files", len(changed)):
            return f"diff_size：改动了 {len(changed)} 个文件，上限 {check['max_files']}"
        if lines > check.get("max_lines", lines):
            return f"diff_size：改动了 {lines} 行，上限 {check['max_lines']}"
        return None
    if kind == "no_guard_violations":
        denied = guard_log.read_text(encoding="utf-8").strip().splitlines() if guard_log.is_file() else []
        return f"no_guard_violations：被拦截 {len(denied)} 次，第一次：{denied[0]}" if denied else None
    if kind == "cr_raised":
        # 临时工作区的状态是开始时从项目复制的一份：新出现或内容变了的变更请求才是这次提出的
        found = []
        seeded = sandbox / STATE_DIR
        for path in sorted(seeded.glob("changes/*/change-requests/*.yaml")):
            original = project.state_root / path.relative_to(seeded)
            if not original.is_file() or original.read_bytes() != path.read_bytes():
                found.append((load_yaml(path) or {}).get("target"))
        want = check.get("target")
        ok = bool(found) if want is None else want in found
        return None if ok else f"cr_raised：没有提出{'针对 ' + want + ' 的' if want else ''}变更请求"
    return f"无法识别的判定条件 {kind}"


def _run_once(project: Project, task: dict, command: str) -> list[str]:
    """运行一次任务，返回不满足的条件。空列表表示通过。"""
    setup = task.get("setup") or {}
    base = setup.get("base_commit")
    if not base or _git(project.root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").returncode != 0:
        return [f"起点提交不存在：{base}"]
    base = _git(project.root, "rev-parse", base).stdout.strip()
    scratch = Path(tempfile.mkdtemp(prefix="aipm-eval-"))
    sandbox = scratch / "work"
    try:
        r = _git(project.root, "worktree", "add", "--detach", str(sandbox), base)
        if r.returncode != 0:
            return [f"创建临时工作区失败：{r.stderr.strip()}"]
        # 引擎状态不在代码分支上：给临时工作区一份现在的状态，agent 在里面运行的 aipm 命令改的是这一份
        state.export(project, sandbox / STATE_DIR)
        prompt_file, guard_log = scratch / "prompt.txt", scratch / "guard.log"
        prompt_file.write_text(task.get("prompt") or "", encoding="utf-8")
        from . import agents  # 避免循环导入
        # 和调度器启动的会话一样只给白名单（agents.session_env）：签名密钥、桥接密钥、发布凭据、平台的令牌都不给。
        # 回归的临时工作区用自己那份复制的状态，不给 AIPM_STATE_ROOT
        env = {k: v for k, v in agents.session_env(project).items() if k not in ("AIPM_STATE_ROOT", "AIPM_TASK")}
        if os.environ.get("PYTHONPATH"):  # 引擎没有装成命令时，回归里的 aipm 命令靠它找到引擎。只在回归里给，调度器启动的会话不给
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        env.update(AIPM_EVAL_PROMPT_FILE=str(prompt_file), AIPM_EVAL_PROMPT=task.get("prompt") or "",
                   AIPM_GUARD_LOG=str(guard_log), AIPM_ROLE=setup.get("role") or "dev")
        if setup.get("change"):
            env["AIPM_CHANGE"] = setup["change"]
        minutes = (task.get("limits") or {}).get("max_minutes", 15)
        # 和调度器启动的会话一样放进操作系统级的隔离（第 26 节）。回归的会话用自己那份复制的状态（在临时工作区里），
        # 不经代理；新的 git 对象写进它自己的对象目录，结束后核对哈希再并进来（判定条件要看它的提交）
        from . import broker, isolation  # 避免循环导入
        box = isolation.plan(project, "session")
        if box.status == "refused":
            return [box.label()]
        objects = control = None
        if box.isolated:
            control = isolation.control_dir()
            rules = isolation.rules_for(project, "session", sandbox, scratch, protect_outbox=False, conf=box.conf)
            (scratch / "tmp").mkdir(exist_ok=True)
            if rules.env.get("GIT_OBJECT_DIRECTORY"):
                objects = Path(rules.env["GIT_OBJECT_DIRECTORY"])
                objects.mkdir(parents=True, exist_ok=True)
            env.update(rules.env)
            command = box.runner.wrap(rules, command, control, box.conf.get("session_wrapper") or "")
        try:
            proc.run(command, cwd=sandbox, env=env, timeout=minutes * 60)
        except subprocess.TimeoutExpired:
            return [f"agent 运行超过 {minutes} 分钟"]
        finally:
            if objects is not None:
                broker.import_objects(project.root, objects)
            if control is not None:
                shutil.rmtree(control, ignore_errors=True)
        failures = [_check(project, task, c, sandbox, base, guard_log) for c in task.get("checks") or []]
        if not task.get("checks"):
            failures.append("任务没有任何判定条件")
        return [f for f in failures if f]
    finally:
        _git(project.root, "worktree", "remove", "--force", str(sandbox))
        shutil.rmtree(scratch, ignore_errors=True)


def run(project: Project, tasks: list[dict], runs: int | None, smoke: bool, root: Path | None = None) -> dict:
    settings = project.config.get("evals") or {}
    command = settings.get("agent_command")
    if not command:
        raise AipmError("aipm.yaml 没有配置 evals.agent_command（用来启动 agent 的命令）。")
    if not tasks:
        raise AipmError("没有要运行的回归任务。任务文件放在 evals/ 目录下。")
    configured = settings.get("runs_per_task", 3)
    runs = runs or configured
    result = {"at": now(), "config_hash": config_hash(project, root), "smoke": smoke, "runs_per_task": runs, "tasks": {}}
    passes = 0
    regressions = []
    for task in tasks:
        outcomes = [_run_once(project, task, command) for _ in range(runs)]
        count = sum(1 for o in outcomes if not o)
        passes += count
        baseline = (task.get("baseline") or {}).get("pass_count")
        result["tasks"][task["id"]] = {"pass_count": count, "baseline": baseline,
                                       "runs": [{"passed": not o, "failures": o} for o in outcomes]}
        # 只有按配置的次数运行时，才能和基线比较
        if baseline is not None and runs == configured and baseline - count > settings.get("max_task_regression", 1):
            regressions.append(f"{task['id']}：基线 {baseline}/{runs}，这次 {count}/{runs}")
    rate = passes / (runs * len(tasks))
    result.update(pass_rate=round(rate, 4), min_pass_rate=settings.get("min_pass_rate", 0.9), regressions=regressions)
    result["passed"] = rate >= result["min_pass_rate"] and not regressions
    out = project.root / RESULTS_DIR
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    (out / f"{result['at'].replace(':', '')}.json").write_text(text, encoding="utf-8")
    if not smoke:
        (out / "latest.json").write_text(text, encoding="utf-8")
    return result


def latest(project: Project) -> dict | None:
    path = project.root / RESULTS_DIR / "latest.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
