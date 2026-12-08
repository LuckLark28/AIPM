"""测试夹具：在临时目录里建一个项目，并提供把各阶段文档填好的辅助函数。"""
from __future__ import annotations

import atexit
import contextlib
import copy
import fcntl
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

# 环境要求不写字节码（PYTHONDONTWRITEBYTECODE）时，pytest 改写过断言的测试模块和引擎的模块每次、每个并行进程都要重新编译。
# 改成写到源码目录之外的缓存目录：源码目录里照样不出现 __pycache__，编译过的不用再编译。
if sys.dont_write_bytecode and sys.pycache_prefix is None:
    sys.pycache_prefix = os.path.join(tempfile.gettempdir(), f"aipm-tests-pycache-{os.getuid()}")
    sys.dont_write_bytecode = False

from aipm import cli, md  # noqa: E402
from aipm.repo import spawn_fast

INTENT_BODY = """
# Intent：新手引导

## 1. 解决谁的问题

刚注册的用户不知道第一步该做什么，三成的人注册后没有任何操作就离开。

## 2. 核心价值

注册后一分钟内完成第一次有效操作。

## 3. 最小场景

1. 用户完成注册
2. 进入三步引导
3. 完成第一次创建

## 4. 成功标准

### SC-1 首周留存

- 表述：新用户首周留存提升
- 是否可度量：是
- 指标：d7_retention
- 目标：≥ 35%
- 观察窗口：30 天

## 5. 不做什么

- 不做老用户的功能引导

## 6. AI 做的假设

| # | 假设 | 如果不成立会影响什么 |
|---|---|---|
| 1 | 引导只在首次登录出现 | 需要增加重复触发的规则 |

## 7. 待定问题

- [x] 引导能否跳过？可以
"""

SPEC_BODY = """
# Spec：新手引导

## 1. 功能细节

### 1.1 引导流程

注册完成后跳转到引导页，共三步，可随时跳过。

## 2. 验收标准

### AC-1 注册后进入引导

- 对应成功标准：SC-1
- 前置条件：用户刚完成注册
- 操作：点击“完成注册”
- 预期结果：进入引导第一步

## 7. AI 做的假设

| # | 假设 | 如果不成立会影响什么 |
|---|---|---|
| 1 | 引导三步 | 页面数量变化 |

## 8. 待定问题

- [ ]
"""

PLAN_BODY = """
# Tech Plan：新手引导

## 1. 方案概述

新增引导页和跳转逻辑。

## 2. 契约改动

| 文件 | 改动摘要 | 是否向后兼容 |
|---|---|---|
| `contracts/ui-manifest.yaml` | 新增引导页 | 是 |

- 新增外部依赖或服务：无

## 3. 数据迁移与回滚

- 迁移步骤：
- 回滚步骤：
- 回滚后数据是否有损：

## 4. 任务

### T-01 引导页实现

- 执行角色：dev

### T-02 跳转逻辑单测

- 执行角色：test

## 5. 测试设计

### TS-01 注册后跳转

- 类型：unit

## 6. 监控

| 监控项 | 对应成功标准 | 指标来源 | 目标 | 事故阈值 |
|---|---|---|---|---|
| M-1 | SC-1 | analytics | >= 0.35 | < 0.20 |
"""

TRACE_SC = [{"id": "SC-1", "statement": "新用户首周留存提升", "measurable": True,
             "metric": {"name": "d7_retention", "target": ">= 0.35", "window_days": 30}}]
TRACE_AC = [{"id": "AC-1", "satisfies": ["SC-1"], "statement": "注册后进入引导"}]
TRACE_REST = {
    "tasks": [
        {"id": "T-01", "role": "dev", "covers": ["AC-1"], "scope": ["src/onboarding/**"], "depends_on": []},
        {"id": "T-02", "role": "test", "covers": ["AC-1"], "scope": ["tests/unit/onboarding/**"], "depends_on": []},
    ],
    "tests": [{"id": "TS-01", "kind": "unit", "verifies": ["AC-1"], "task": "T-02",
               "path": "tests/unit/onboarding/redirect.test.ts"}],
    "monitors": [{"id": "M-1", "measures": "SC-1", "source": "analytics", "query": "d7_retention",
                  "target": ">= 0.35", "slo_breach": "< 0.20"}],
}


# ---------- 审批签名 ----------
# 人的操作要用登记过的密钥签名。测试用一把临时生成的密钥，登记成 alice 和 bob（同一把密钥，--by 从中选）

# 一次测试运行里的全部进程（并行时的各个 worker）共用一个目录：密钥和仓库快照只建一次。
# 最先导入这个文件的进程（并行时是主进程，在启动 worker 之前）建目录并负责清理，worker 从环境变量拿到它。
if "TESTS_SHARED_DIR" not in os.environ:
    os.environ["TESTS_SHARED_DIR"] = tempfile.mkdtemp(prefix="aipm-test-shared-")
    atexit.register(shutil.rmtree, os.environ["TESTS_SHARED_DIR"], ignore_errors=True)
_shared = Path(os.environ["TESTS_SHARED_DIR"])


@contextlib.contextmanager
def _locked(name: str):
    """同一时间只有一个进程在建 name。别的进程等它建完，然后直接用。"""
    with open(_shared / f"{name}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def signing_key(name: str = "key") -> tuple[Path, str]:
    """（私钥文件，公钥）。一次测试运行生成一次：快照里登记的是它的公钥，所以各进程要用同一把。"""
    key = _shared / f"key-{name}"
    if not Path(f"{key}.pub").is_file():
        with _locked(f"key-{name}"):
            if not Path(f"{key}.pub").is_file():
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"aipm-test-{name}", "-f", str(key)], check=True)
    return key, Path(f"{key}.pub").read_text(encoding="utf-8").strip()


def register_approvers(config: Path, names=("alice", "bob"), key_name: str = "key", can=("all",)) -> None:
    """把测试密钥登记成审批人。aipm.yaml 里还是模板的空列表时才改。"""
    _, pub = signing_key(key_name)
    text = config.read_text(encoding="utf-8")
    entries = "".join(f'\n    - name: {n}\n      key: "{pub}"\n      can: [{", ".join(can)}]' for n in names)
    if "  approvers: []" in text:
        config.write_text(text.replace("  approvers: []", "  approvers:" + entries, 1), encoding="utf-8")


def unisolated(config: Path) -> None:
    """测试环境里套不了操作系统级的隔离（运行测试的进程本身就在一个系统沙箱里，里面不允许再套一层；也没有 bwrap）。
    模板默认的 isolation.mode: required 会让每条检查命令都不运行，所以 init 之后去掉 isolation 这一节（按没有这一节的旧项目处理，
    行为和以前一样），按策略发布不要求隔离（auto_release.require_isolation: false）。
    隔离本身（规则、关着门失败、自检、代理、第八个条件）在 tests/test_isolation.py 里用假的运行器专门测。"""
    text = config.read_text(encoding="utf-8")
    text = re.sub(r"^isolation:\n(?:[ ]+.*\n)*", "", text, count=1, flags=re.M)
    config.write_text(text.replace("  require_isolation: true", "  require_isolation: false", 1), encoding="utf-8")


@pytest.fixture(autouse=True)
def _signing(monkeypatch):
    key, _ = signing_key()
    monkeypatch.setenv("AIPM_SIGNING_KEY", str(key))
    original = cli.cmd_init

    def init(args):
        code = original(args)
        if (Path.cwd() / "aipm.yaml").is_file():
            register_approvers(Path.cwd() / "aipm.yaml")
            unisolated(Path.cwd() / "aipm.yaml")
        return code

    monkeypatch.setattr(cli, "cmd_init", init)


# ---------- 仓库快照 ----------
# 很多测试需要“已经走到某个阶段”的仓库，从头建一次要上百次 git 调用。
# 每种状态在一次测试运行里只真正建一次，存成快照；之后的测试（包括别的并行进程里的）直接复制快照。

def _clonefile():
    """macOS 的 clonefile(2)：APFS 上写时复制，一次调用复制整棵目录，不复制数据。别的系统上没有，返回 None。"""
    try:
        import ctypes
        fn = ctypes.CDLL(None, use_errno=True).clonefile
    except (OSError, AttributeError):
        return None
    fn.argtypes, fn.restype = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32], ctypes.c_int
    return fn


_CLONE = _clonefile()
_CLONE_NOFOLLOW = 0x0001  # 符号链接本身复制成符号链接


def _copy_tree(src: Path, dst: Path) -> None:
    """把 src 下的全部内容复制进 dst（dst 不存在就建）。能用 clonefile 就用（快几十倍），用不了（别的文件系统、跨卷）时逐个文件复制。"""
    dst.mkdir(parents=True, exist_ok=True)
    for child in src.iterdir():
        target = dst / child.name
        if _CLONE is not None and _CLONE(bytes(child), bytes(target), _CLONE_NOFOLLOW) == 0:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.copytree(child, target, symlinks=True)
        else:
            shutil.copy2(child, target, follow_symlinks=False)


def _clear(root: Path) -> None:
    """清空 root。旧的内容改名搬到旁边（测试的临时目录里），和每个测试留下的临时目录一样由 pytest 以后清理：改名不用逐个文件删除。"""
    children = list(root.iterdir())
    if not children:
        return
    aside = Path(tempfile.mkdtemp(prefix=f"{root.name}-replaced-", dir=root.parent))
    for child in children:
        child.rename(aside / child.name)


def cached_state(name: str, root: Path, build) -> None:
    """让 root 处于名为 name 的状态。build() 负责从 root 的当前状态走到那个状态，整次测试运行里只被调用一次
    （并行时别的进程等它建完，直接复制快照）。"""
    snapshot = _shared / f"snap-{name}"
    if not snapshot.is_dir():
        with _locked(f"snap-{name}"):
            if not snapshot.is_dir():
                build()
                partial = _shared / f"snap-{name}.partial"
                _copy_tree(root, partial)
                partial.rename(snapshot)  # 改名是原子的：别的进程看到的要么没有，要么是完整的
                return
    _clear(root)
    _copy_tree(snapshot, root)
    # git 在 worktree 的元数据里记了绝对路径，复制到新位置后要修正。状态分支的工作区也是一个 worktree
    worktrees = [str(p) for p in (root / ".aipm" / "worktrees").glob("*/*") if p.is_dir()]
    worktrees += [str(root / ".aipm" / "state")] if (root / ".aipm" / "state" / ".git").is_file() else []
    if worktrees:
        argv, fast = spawn_fast(["git", "-C", str(root), "worktree", "repair", *worktrees])
        subprocess.run(argv, capture_output=True, check=True, **fast)


class Workspace:
    def __init__(self, root: Path, capsys, change: str = "CHG-0001"):
        self.root = root                                               # 主检出：配置在这里，引擎不动它
        self.capsys = capsys
        self.change = change
        self.state = root / ".aipm" / "state"                          # 引擎状态，在状态分支上
        self.state_dir = self.state / "changes" / change

    @property
    def work(self) -> Path:
        """变更的工作区：变更分支的 worktree。不在 git 仓库里时就是项目目录。"""
        return self.root / ".aipm" / "worktrees" / self.change / "change" if (self.root / ".git").exists() else self.root

    @property
    def dir(self) -> Path:
        """文档目录，在变更的工作区里。"""
        return self.work / "changes" / self.change

    def run(self, *argv: str) -> tuple[int, str]:
        """运行一条 aipm 命令，返回 (退出码, 标准输出 + 标准错误)。"""
        self.capsys.readouterr()
        code = cli.main(list(argv))
        out = self.capsys.readouterr()
        return code, out.out + out.err

    def check(self, stage: str | None = None) -> dict[str, dict]:
        """返回 {检查 ID: 结果}。"""
        _, out = self.run("check", "--json", "--change", self.change, *(["--stage", stage] if stage else []))
        return {c["id"]: c for c in json.loads(out)["checks"]}

    def status(self) -> dict:
        return yaml.safe_load((self.state_dir / "status.yaml").read_text(encoding="utf-8"))

    def write_body(self, name: str, body: str) -> None:
        """保留引擎生成的 front matter，只替换正文。"""
        path = self.dir / name
        text = path.read_text(encoding="utf-8")
        front = text[: len(text) - len(md.split_front_matter(text)[1])]
        path.write_text(front + body, encoding="utf-8")

    def trace(self) -> dict:
        return yaml.safe_load((self.dir / "trace.yaml").read_text(encoding="utf-8"))

    def write_trace(self, **parts) -> None:
        data = self.trace()
        data.update(copy.deepcopy(parts))
        (self.dir / "trace.yaml").write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    # 把变更推进到指定阶段的开头
    def to_plan_filled(self):
        self.write_body("intent.md", INTENT_BODY)
        self.write_trace(success_criteria=TRACE_SC)

    def to_design(self):
        self.to_plan_filled()
        assert self.run("submit")[0] == 0
        assert self.run("approve", "--by", "alice")[0] == 0

    def to_design_filled(self):
        self.to_design()
        self.write_body("spec.md", SPEC_BODY)
        self.write_trace(acceptance_criteria=TRACE_AC)

    def to_architect(self):
        self.to_design_filled()
        self.review_pass("spec")  # design 出口的独立审查（spec 对照 intent，审查报告 C2）
        assert self.run("submit")[0] == 0
        assert self.run("approve", "--by", "alice")[0] == 0

    def to_architect_filled(self, reviewed: bool = True):
        """方案写好了。reviewed：并且 reviewer 审过、没有意见（审查结论是引擎状态，用 aipm review 命令记录）。"""
        self.to_architect()
        self.write_body("tech-plan.md", PLAN_BODY)
        self.write_trace(**TRACE_REST)
        if reviewed:
            self.review_clean()

    def as_role_env(self, role: str | None):
        """临时以某个角色运行命令（不经过 monkeypatch，用在辅助函数里）。返回恢复用的函数。"""
        before = os.environ.get("AIPM_ROLE")
        os.environ.pop("AIPM_ROLE", None) if role is None else os.environ.__setitem__("AIPM_ROLE", role)
        return lambda: os.environ.pop("AIPM_ROLE", None) if before is None else os.environ.__setitem__("AIPM_ROLE", before)

    def review_clean(self):
        """architect 提交审查，reviewer 逐条给出“满足”、没有意见。"""
        self.review_pass("plan")

    def run_as(self, role: str | None, *argv: str) -> tuple[int, str]:
        restore = self.as_role_env(role)
        try:
            return self.run(*argv)
        finally:
            restore()

    def review_pass(self, kind: str = "plan", evidence: str | None = None):
        """独立审查走一轮、每一条都满足（审查报告 C1、C2）。请求：技术方案由 architect、spec 由 designer、代码由引擎（测试里直接调用）。"""
        from aipm import review
        from aipm.repo import Project
        change = Project(self.root).change(self.change)
        if review.load(change, kind)["status"] != "待审查":
            if kind == "code":
                review.request(change, None, "engine", "code")
            else:
                code, out = self.run_as("architect" if kind == "plan" else "designer", "review", "request", "--kind", kind,
                                         "--change", self.change)
                assert code == 0, out
        ref = evidence or {"spec": "spec.md", "plan": "tech-plan.md", "code": "trace.yaml"}[kind]
        for item, _ in review.items(change, kind):
            code, out = self.run_as("reviewer", "review", "verdict", item, "pass", "--kind", kind, "--evidence", ref, "--change", self.change)
            assert code == 0, out
        code, out = self.run_as("reviewer", "review", "done", "--kind", kind, "--change", self.change)
        assert code == 0, out

    def to_develop(self):
        self.to_architect_filled()
        code, out = self.run("submit")
        assert code == 0, out
        if self.status()["state"] == "awaiting_approval":  # 命中了条件审批
            assert self.run("approve", "--by", "alice")[0] == 0

@pytest.fixture(autouse=True)
def _no_real_keychain(monkeypatch):
    """隔离的自检会向系统的钥匙串问模型的登录凭据在不在（macOS）。测试里换成一个什么都找不到的命令：不碰这台机器真的钥匙串，
    结果也不随这台机器登录没登录而变。要测这一项的测试自己换成假的钥匙串（test_isolation.fake_keychain）。"""
    monkeypatch.setenv("AIPM_KEYCHAIN_TOOL", shutil.which("false") or "/usr/bin/false")


@pytest.fixture(autouse=True)
def _no_background_git_gc(monkeypatch):
    """git 会在后台自动整理对象库，正好撞上复制快照时会让复制失败。测试里关掉它。"""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "gc.auto")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "0")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "maintenance.auto")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "false")


@pytest.fixture
def ws(tmp_path, monkeypatch, capsys) -> Workspace:
    monkeypatch.chdir(tmp_path)
    for var in ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_TASK", "AIPM_HOME", "AIPM_STATE_ROOT"):
        monkeypatch.delenv(var, raising=False)
    assert cli.main(["init"]) == 0
    assert cli.main(["new", "--title", "新手引导", "--by", "alice"]) == 0  # 不在 git 仓库里：文档就在项目目录
    return Workspace(tmp_path, capsys)


# ---------- agent 的身份：每个测试之后核对没有留在进程里 ----------
# 测试都在同一个进程里调用引擎，角色靠环境变量（AIPM_ROLE 等）。一个测试结束时把它留在了进程里，后面没有主动清它的测试里，
# 人的命令（approve 等）会被当成 agent 拒绝：失败的是后面的测试，而且只在两个测试正好排到同一个进程时才出现。
# 所以在每个测试的全部清理做完之后核对一次：留下了就恢复环境，并把这个测试记为出错，直接点出是谁。

AGENT_ENV = ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_TASK", "AIPM_UNIT", "AIPM_CANDIDATE", "AIPM_DRAFT", "AIPM_DISCUSSION", "AIPM_STATE_ROOT",
             "AIPM_WORK_ROOT")
_OUTER_ENV = {k: os.environ.get(k) for k in AGENT_ENV}  # 启动测试时就有的（在 agent 会话里跑测试）不算谁留下的


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    try:
        return (yield)
    finally:
        left = {k: os.environ.get(k) for k in AGENT_ENV if os.environ.get(k) != _OUTER_ENV[k]}
        for k in left:
            os.environ.pop(k, None) if _OUTER_ENV[k] is None else os.environ.__setitem__(k, _OUTER_ENV[k])
        if left:
            pytest.fail(f"{item.nodeid} 结束时把 agent 的身份留在了进程的环境变量里：{left}。已经恢复。"
                        "切换角色用 Workspace.run_as，或者把恢复放进 finally", pytrace=False)


# ---------- 测试的临时目录：通过的测试的目录在进程退出时交给后台删 ----------
# 每个测试的临时目录里是一个完整的仓库（几百个文件），全量一轮六十多万个文件。pytest 默认全部留下，到之后某一次 pytest
# 结束时才在一个进程里逐个删除三次之前那一轮的目录，要几分钟，落在哪一次运行上说不准（同一个用户的 pytest 共用这个目录）。
# 在测试进行中删又和测试抢系统资源。所以记下通过的测试的目录，进程退出时交给几个低优先级、不等它结束的 rm：
# 不占这一轮的时间，之后的 pytest 也不用再删它们。没通过的测试留着目录，方便查看。

_TMP = pytest.StashKey[Path]()
_FAILED = pytest.StashKey[bool]()
_passed_dirs: list[Path] = []


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.when == "setup" and isinstance((getattr(item, "funcargs", None) or {}).get("tmp_path"), Path):
        item.stash[_TMP] = item.funcargs["tmp_path"]
    if report.failed:
        item.stash[_FAILED] = True
    tmp = item.stash.get(_TMP, None)
    if report.when == "teardown" and tmp is not None and not item.stash.get(_FAILED, False):
        _passed_dirs.extend([tmp, *tmp.parent.glob(f"{tmp.name}-replaced-*")])  # 连同换快照时搬到旁边的旧内容（_clear）
    return report


def pytest_unconfigure(config):
    rm = [*(["nice", "-n", "19"] if shutil.which("nice") else []), "rm", "-rf", "--"]
    for i in range(0, len(_passed_dirs), 200):
        subprocess.Popen([*rm, *map(str, _passed_dirs[i:i + 200])], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    _passed_dirs.clear()


# ---------- 流转记录：每个测试之后核对 ----------

def pytest_configure(config):
    config.addinivalue_line("markers", "tampers_state: 测试直接改了状态文件（模拟绕过引擎的改动），测试之后不核对流转记录")
    config.addinivalue_line("markers", "legacy_record: 测试模拟引入流转记录之前的项目：核对时允许变更没有建立的记录")


def record_problems(root: Path, strict: bool = True) -> list[str]:
    """一个项目的流转记录：每个变更从记录重放出来的通道、阶段、状态等于 status.yaml 里的；新格式的每一行符合 schema。"""
    from aipm import history
    from aipm.repo import Project
    project = Project(root)
    problems = history.replay_problems(project, strict=strict)
    for n, e in enumerate(history.read(project), 1):
        if e.get("v"):
            key = json.dumps(e, sort_keys=True, ensure_ascii=False)
            if key in _valid_events:  # 从快照复制来的记录，在别的测试里已经核对过同一行
                continue
            errors = [f"第 {n} 行（{e.get('type')}）不符合格式：{err.message}" for err in _event_validator().iter_errors(e)]
            problems += errors
            if not errors:
                _valid_events.add(key)
    return problems


_valid_events: set[str] = set()


@functools.cache
def _event_validator():
    from jsonschema import Draft202012Validator

    from aipm.repo import resource_root
    return Draft202012Validator(json.loads((resource_root() / "schemas" / "event.schema.json").read_text(encoding="utf-8")))


@pytest.fixture(autouse=True)
def _record_matches_state(request):
    """保存状态的地方产生流转记录（history.py）。每个测试结束时，对这个测试写过记录的每个项目的每个变更核对一次：
    从记录重放的流转等于 status.yaml。全部测试走过的代码路径都在核对之内，哪条路径漏记或多记，这里就会失败。"""
    from aipm import history
    history.touched.clear()
    tmp = Path(request.getfixturevalue("tmp_path")) if "tmp_path" in request.fixturenames else None
    yield
    if request.node.get_closest_marker("tampers_state"):
        return
    strict = not request.node.get_closest_marker("legacy_record")
    roots = {Path(r).resolve() for r in history.touched}
    if tmp is not None and tmp.is_dir():  # 也包括只从快照复制、之后没在这个进程里写过记录的项目
        roots |= {p.resolve() for p in [tmp, *(c for c in tmp.iterdir() if c.is_dir())] if (p / "aipm.yaml").is_file()}
    problems = []
    for root in sorted(roots):
        if (root / "aipm.yaml").is_file() and (root / ".aipm" / "state").is_dir():
            problems += [f"{root}：{p}" for p in record_problems(root, strict)]
    assert not problems, "流转记录和状态对不上：\n" + "\n".join(problems[:20])
