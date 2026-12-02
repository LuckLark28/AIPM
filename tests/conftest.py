"""测试夹具：在临时目录里建一个项目，并提供把各阶段文档填好的辅助函数。"""
from __future__ import annotations

import atexit
import copy
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

from aipm import cli, md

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

_key_dir = Path(tempfile.mkdtemp(prefix="aipm-test-key-"))
atexit.register(lambda: shutil.rmtree(_key_dir, ignore_errors=True))


def signing_key(name: str = "key") -> tuple[Path, str]:
    """（私钥文件，公钥）。每个测试进程生成一次。"""
    key = _key_dir / name
    if not key.is_file():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"aipm-test-{name}", "-f", str(key)], check=True)
    return key, Path(f"{key}.pub").read_text(encoding="utf-8").strip()


def register_approvers(config: Path, names=("alice", "bob"), key_name: str = "key", can=("all",)) -> None:
    """把测试密钥登记成审批人。aipm.yaml 里还是模板的空列表时才改。"""
    _, pub = signing_key(key_name)
    text = config.read_text(encoding="utf-8")
    entries = "".join(f'\n    - name: {n}\n      key: "{pub}"\n      can: [{", ".join(can)}]' for n in names)
    if "  approvers: []" in text:
        config.write_text(text.replace("  approvers: []", "  approvers:" + entries, 1), encoding="utf-8")


@pytest.fixture(autouse=True)
def _signing(monkeypatch):
    key, _ = signing_key()
    monkeypatch.setenv("AIPM_SIGNING_KEY", str(key))
    original = cli.cmd_init

    def init(args):
        code = original(args)
        if (Path.cwd() / "aipm.yaml").is_file():
            register_approvers(Path.cwd() / "aipm.yaml")
        return code

    monkeypatch.setattr(cli, "cmd_init", init)


# ---------- 仓库快照 ----------
# 很多测试需要“已经走到某个阶段”的仓库，从头建一次要上百次 git 调用。
# 每种状态只真正建一次，存成快照；之后的测试直接复制快照。

_snapshots: dict[str, Path] = {}


def _cleanup_snapshots() -> None:
    for path in _snapshots.values():
        shutil.rmtree(path, ignore_errors=True)


atexit.register(_cleanup_snapshots)


def cached_state(name: str, root: Path, build) -> None:
    """让 root 处于名为 name 的状态。build() 负责从 root 的当前状态走到那个状态，只在第一次被调用。"""
    snapshot = _snapshots.get(name)
    if snapshot is None:
        build()
        snapshot = Path(tempfile.mkdtemp(prefix=f"aipm-snap-{name}-"))
        shutil.copytree(root, snapshot, symlinks=True, dirs_exist_ok=True)
        _snapshots[name] = snapshot
        return
    for child in root.iterdir():
        shutil.rmtree(child) if child.is_dir() and not child.is_symlink() else child.unlink()
    shutil.copytree(snapshot, root, symlinks=True, dirs_exist_ok=True)
    # git 在 worktree 的元数据里记了绝对路径，复制到新位置后要修正。状态分支的工作区也是一个 worktree
    worktrees = [str(p) for p in (root / ".aipm" / "worktrees").glob("*/*") if p.is_dir()]
    worktrees += [str(root / ".aipm" / "state")] if (root / ".aipm" / "state" / ".git").is_file() else []
    if worktrees:
        subprocess.run(["git", "-C", str(root), "worktree", "repair", *worktrees], capture_output=True, check=True)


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
        """architect 提交审查，reviewer 审完、没有意见。"""
        for role, op in (("architect", "request"), ("reviewer", "done")):
            restore = self.as_role_env(role)
            try:
                code, out = self.run("review", op, "--change", self.change)
            finally:
                restore()
            assert code == 0, out

    def to_develop(self):
        self.to_architect_filled()
        code, out = self.run("submit")
        assert code == 0, out
        if self.status()["state"] == "awaiting_approval":  # 命中了条件审批
            assert self.run("approve", "--by", "alice")[0] == 0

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
