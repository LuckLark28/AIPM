"""操作系统级的隔离（审查报告第 8 批的最后一部分；02-engine.md 第 26 节，docs/design/isolation.md）。

这个环境本身在系统沙箱里，套不了 sandbox-exec，也没有 bwrap：真正的隔离效果要人在自己的终端里用 aipm doctor isolation 核对。
这里验证得了的：
1. 规则：给定配置和一次运行，生成的规则里允许和禁止的路径（逐条，含符号链接、相对路径、特殊字符、密钥路径没配置时的默认值），
   渲染成 sandbox-exec 和 bwrap 的规则之后语义不变。
2. 关着门失败：把“隔离的运行器”换成几种假的（用不上的、自检某一项挡不住的、正常的），required 时不运行、warn 时写明“没有隔离”。
   正常的假运行器用 tests/fake_sandbox/sitecustomize.py 的审计钩子按引擎生成的规则拦住 Python 进程的读写和连网，
   “agent 写的代码”都用 Python 写，所以端到端地核对得出规则接对了地方。
3. 自检的流程、缓存、角色不能运行。
4. 机制可换：自动选择、容器（wrapper）同样经自检。
5. 按策略发布的第八个条件 isolated。
6. 检查结果和审查记录在隔离里写不到。
以及代理：会话里的 aipm 和 hook 经代理以会话的身份执行，会话写的 git 对象核对哈希之后才并进共享的对象库。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import threading
import zlib
from pathlib import Path

import pytest
import yaml

from aipm import broker, checks, forge, gates, guard, handoff, isolation, policy
from aipm.repo import Project
from test_deploy import deploying, set_config  # noqa: F401
from test_develop import CHG, ENV_VARS, commit_file, dev, git, started  # noqa: F401
from test_dispatch import AIPM, use_agents
from test_incident import outage  # noqa: F401

FAKE = Path(__file__).resolve().parent / "fake_sandbox"
PY = shlex.quote(sys.executable)


class Fake(isolation.Runner):
    """假的运行器。why：用不上的原因；leaky：什么都不挡（自检应当发现）；drop：去掉某些规则（自检应当发现那几项）。
    正常的：用 tests/fake_sandbox/ 的审计钩子按规则拦住 Python 进程。"""

    def __init__(self, name: str = "fake", why: str | None = None, leaky: bool = False, drop=None):
        self.name, self.why, self.leaky, self.drop = name, why, leaky, drop
        self.wrapped: list = []

    def available(self):
        return self.why

    def wrap(self, rules, command, control, template=""):
        self.wrapped.append(rules)
        if self.leaky:
            return command
        data = rules.to_json()
        if self.drop:
            data["rules"] = [r for r in data["rules"] if not self.drop(r)]
        spec = Path(control) / f"fake-sandbox-{len(self.wrapped)}.json"
        spec.write_text(json.dumps(data), encoding="utf-8")
        return f"env AIPM_FAKE_SANDBOX={shlex.quote(str(spec))} PYTHONPATH={shlex.quote(str(FAKE))} /bin/sh -c {shlex.quote(command)}"


def isolate(ws, monkeypatch, runner: Fake | None, mode: str = "required", extra: str = "") -> None:
    """给项目加上 isolation 这一节，机制换成假的。"""
    if runner is not None:
        monkeypatch.setitem(isolation.RUNNERS, "sandbox-exec", runner)
    config = ws.root / "aipm.yaml"
    text = re.sub(r"^isolation:\n(?:[ ]+.*\n)*", "", config.read_text(encoding="utf-8"), flags=re.M)
    config.write_text(text + f"\nisolation:\n  mode: {mode}\n  mechanism: sandbox-exec\n{extra}", encoding="utf-8")
    isolation.forget()


@pytest.fixture(autouse=True)
def _fresh_plans(monkeypatch, tmp_path_factory):
    """每个测试从头判定；会话的配置目录用一个临时的（自检要在里面试写，不碰真实的 ~/.claude）。"""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude-config")))
    isolation.forget()
    yield
    isolation.forget()


def change_of(ws):
    return Project(ws.root).change(CHG)


# ---------- 不变量 1：规则 ----------

def real(p) -> str:
    return os.path.realpath(str(p))


def test_check_rules_keep_keys_state_config_and_other_workspaces_out(started, monkeypatch):
    ws = started
    home = Path.home()
    (ws.root / "approver-key").write_text("私钥\n", encoding="utf-8")
    monkeypatch.setenv("AIPM_SIGNING_KEY", str(ws.root / "approver-key"))
    monkeypatch.setenv("AIPM_BRIDGE_KEY", str(ws.root / "bridge" / "key"))
    isolate(ws, monkeypatch, Fake(), extra='  secrets: ["keys"]\n  deny_read: ["secret.txt"]\n')
    change = change_of(ws)
    scratch = Path(tempfile.mkdtemp(prefix="aipm-check-"))
    given = ws.root / ".aipm" / "given.json"  # 引擎给的参数文件（例如 {lines}）在一个读不到的地方也要读得到
    rules = isolation.rules_for(Project(ws.root), "check", change.workspace, scratch, change=change, kind="test", readable=[given])
    other_run = tempfile.mkdtemp(prefix="aipm-check-")
    P, W = ws.root, change.workspace
    denied_read = [home / ".ssh" / "id_ed25519", home / ".aws" / "credentials", home / ".config" / "gh" / "hosts.yml",
                   P / "keys" / "approver",           # isolation.secrets，相对路径从主检出算
                   P / "approver-key",                # AIPM_SIGNING_KEY 指向的私钥
                   P / "bridge" / "key",              # AIPM_BRIDGE_KEY 指向的私钥（还不存在也挡）
                   P / "secret.txt",                  # isolation.deny_read
                   P / ".aipm" / "state" / "changes" / CHG / "status.yaml", P / ".aipm" / "state",
                   P / ".aipm" / "agents" / "logs" / "dev.log", P / ".aipm" / "agents" / "prompts" / "x.md",
                   P / ".aipm" / "worktrees" / CHG / "dev" / "src" / "onboarding" / "impl.txt",
                   Path(other_run) / "report.xml", isolation.claude_paths()[0] / "x.json"]
    allowed_read = [P / "aipm.yaml", P / "src", P / ".git" / "HEAD", P / ".git" / "objects", W / "changes", scratch / "report.xml", given]
    denied_write = [P / "aipm.yaml", P / "lanes.yaml", P / "prompts" / "dev.md", P / ".git" / "config", P / ".git" / "hooks" / "pre-commit",
                    P / ".git" / "objects" / "ab" / "cd", P / ".git" / "refs" / "heads" / "main", P / ".aipm" / "state" / "x",
                    P / ".aipm" / "worktrees" / CHG / "dev" / "x", W / ".git", W / ".aipm" / "outbox.jsonl", home / "x", "/etc/hosts"]
    allowed_write = [W / "src" / "x.py", W / ".pytest_cache" / "v", scratch / "tmp" / "x", "/dev/null"]
    assert [p for p in denied_read if rules.decide("read", p)] == []
    assert [p for p in allowed_read if not rules.decide("read", p)] == []
    assert [p for p in denied_write if rules.decide("write", p)] == []
    assert [p for p in allowed_write if not rules.decide("write", p)] == []
    assert rules.network is False and rules.env["TMPDIR"] == str(Path(real(scratch)) / "tmp")
    # 网络按种类放开
    isolate(ws, monkeypatch, None, extra="  network: [test]\n")
    assert isolation.rules_for(Project(ws.root), "check", W, scratch, kind="test").network is True
    assert isolation.rules_for(Project(ws.root), "check", W, scratch, kind="mutation").network is False


def test_secret_defaults_without_configuration(started, monkeypatch):
    """没有配置 isolation.secrets 时：常见的密钥位置、AIPM_SIGNING_KEY 和 AIPM_BRIDGE_KEY 指向的文件、--key 给的文件都挡。"""
    ws = started
    isolate(ws, monkeypatch, Fake())
    monkeypatch.setenv("AIPM_SIGNING_KEY", "~/approver")
    monkeypatch.delenv("AIPM_BRIDGE_KEY", raising=False)
    monkeypatch.setattr(isolation, "_extra_secrets", [])
    isolation.add_secret(ws.root / "given-by-key")
    found = {str(p) for p in isolation.secret_paths(Project(ws.root))}
    home = os.path.expanduser("~")
    assert {os.path.join(home, x[2:]) for x in isolation.DEFAULT_SECRETS} <= found
    assert os.path.join(home, "approver") in found and str(ws.root / "given-by-key") in found
    rules = isolation.rules_for(Project(ws.root), "check", change_of(ws).workspace, Path(tempfile.mkdtemp()))
    assert not rules.decide("read", ws.root / "given-by-key") and not rules.decide("read", Path(home) / "approver")
    # 私钥的内容（不是路径）放在环境变量里时不当成路径
    monkeypatch.setenv("AIPM_BRIDGE_KEY", "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n")
    assert not any("BEGIN" in str(p) for p in isolation.secret_paths(Project(ws.root)))


def test_session_rules_for_a_verification_unit(started, monkeypatch):
    """test 单元的会话：读不到实现单元的工作区和变更的工作区（合并了实现），写得了自己的工作区、自己的 git 管理目录和分支引用，
    共享的对象库和别的分支只读，新的对象写进这次运行自己的对象目录；会话的网络放开。"""
    ws = started
    isolate(ws, monkeypatch, Fake())
    P, own = ws.root, ws.wt("test")
    scratch = Path(tempfile.mkdtemp(prefix="aipm-run-"))
    prompt = P / ".aipm" / "agents" / "prompts" / "x.md"
    rules = isolation.rules_for(Project(P), "session", own, scratch, readable=[prompt])
    admin = next(d for d in (P / ".git" / "worktrees").iterdir() if real((d / "gitdir").read_text().strip()) == real(own / ".git"))
    assert not rules.decide("read", ws.wt("dev") / "src" / "onboarding" / "impl.txt")
    assert not rules.decide("read", change_of(ws).workspace / "src")
    assert not rules.decide("read", P / ".aipm" / "state" / "changes" / CHG / "review-code.yaml")
    assert rules.decide("read", own / "tests") and rules.decide("read", prompt)
    assert not rules.decide("read", P / ".aipm" / "agents" / "prompts" / "other.md")
    assert rules.decide("write", own / "tests" / "x.py") and rules.decide("write", admin / "index")
    for name in ("commondir", "gitdir", "config.worktree"):
        assert not rules.decide("write", admin / name), name
    assert rules.decide("write", P / ".git" / "refs" / "heads" / "wt" / CHG / "test")
    assert rules.decide("write", P / ".git" / "refs" / "heads" / "wt" / CHG / "test.lock")
    assert not rules.decide("write", P / ".git" / "refs" / "heads" / "wt" / CHG / "dev")
    assert not rules.decide("write", P / ".git" / "refs" / "heads" / "main")
    assert not rules.decide("write", P / ".git" / "objects" / "ab" / "cdef")
    assert not rules.decide("write", P / ".git" / "packed-refs") and not rules.decide("write", P / ".git" / "config")
    assert rules.env["GIT_OBJECT_DIRECTORY"].startswith(real(scratch))
    assert rules.env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] == real(P / ".git" / "objects")
    assert rules.network is True
    assert rules.decide("write", isolation.claude_paths()[0] / "projects" / "x.jsonl")  # 会话要写自己的配置目录（对话记录）


def test_symlinks_relative_paths_and_special_characters(started, monkeypatch, tmp_path_factory):
    ws = started
    odd = 'keys/空 格 "引号" \\反斜杠 $(x)'
    isolate(ws, monkeypatch, Fake(), extra=f"  secrets: [{json.dumps(odd)}, link-to-keys]\n")
    target = ws.root / "real-keys"
    target.mkdir()
    (ws.root / "link-to-keys").symlink_to(target)
    work_link = tmp_path_factory.mktemp("links") / "work"
    work_link.symlink_to(change_of(ws).workspace)
    scratch = Path(tempfile.mkdtemp())
    rules = isolation.rules_for(Project(ws.root), "check", work_link, scratch)
    assert not rules.decide("read", ws.root / odd / "id")
    assert not rules.decide("read", target / "id")                    # 经符号链接配置的，按真实路径挡
    assert not rules.decide("read", ws.root / "link-to-keys" / "id")  # 经符号链接去读也一样
    assert rules.decide("write", work_link / "x") and rules.decide("write", change_of(ws).workspace / "x")
    profile = isolation.sbpl(rules)
    parsed = [p for _, _, _, p in _parse_sbpl(profile)]
    assert real(ws.root / odd) in parsed and real(target) in parsed and real(change_of(ws).workspace) in parsed
    args = isolation.bwrap_args(rules)
    assert real(target) in args  # bwrap 的参数是一个个的词，不经过 shell


def _parse_sbpl(text: str) -> list[tuple]:
    out = []
    for line in text.splitlines():
        m = re.fullmatch(r'\((allow|deny) (file-read\*|file-write\*)(?: \((subpath|literal) "((?:[^"\\]|\\.)*)"\))?\)', line)
        if m:
            path = re.sub(r"\\(.)", r"\1", m.group(4)) if m.group(4) is not None else "/"
            out.append((m.group(1) == "allow", "read" if m.group(2) == "file-read*" else "write", m.group(3) or "subpath", path))
    return out


def _sbpl_decide(parsed, op: str, path: str) -> bool:
    """sandbox-exec 的语义：同一种操作，后写的规则为准。"""
    result = op == "read"
    for allow, o, kind, p in parsed:
        if o != op:
            continue
        hit = path == p if kind == "literal" else (p == "/" or path == p or path.startswith(p.rstrip("/") + "/"))
        if hit:
            result = allow
    return result


@pytest.mark.parametrize("purpose", ["check", "session"])
def test_rendered_rules_mean_the_same_as_the_engine_says(started, monkeypatch, purpose):
    """渲染出来的 sandbox-exec 规则（后写的为准）和 rules.decide 对每一条规则的路径、它下面、它旁边都给同样的答案；
    bwrap 的参数按深度排：读不到的目录换成空的，能写的可写地挂上，能写的里面不能写的再只读地挂上。"""
    ws = started
    isolate(ws, monkeypatch, Fake(), extra='  secrets: ["keys"]\n')
    own = ws.wt("test") if purpose == "session" else change_of(ws).workspace
    rules = isolation.rules_for(Project(ws.root), purpose, own, Path(tempfile.mkdtemp()), change=change_of(ws))
    parsed = _parse_sbpl(isolation.sbpl(rules))
    assert len(parsed) == len(rules.rules)
    probes = {p for r in rules.rules for p in (r.path, r.path + "/x", r.path + ".lock", os.path.dirname(r.path) + "/sibling")}
    for op in ("read", "write"):
        wrong = [p for p in sorted(probes) if _sbpl_decide(parsed, op, p) != rules.decide(op, p)]
        assert not wrong, (op, wrong[:5])
    text = isolation.sbpl(rules)
    assert ("(deny network*)" in text) == (purpose == "check")
    args = isolation.bwrap_args(rules)
    assert ("--unshare-net" in args) == (purpose == "check")
    hidden = next(i for i, a in enumerate(args) if a == "--tmpfs" and args[i + 1] == real(ws.root / ".aipm"))
    bound = [i for i, a in enumerate(args) if a == "--bind" and args[i + 1] == real(own)]
    assert bound and bound[0] > hidden  # 先藏起 .aipm，再把自己的工作区挂回来
    git_file = [i for i, a in enumerate(args) if a == "--ro-bind" and args[i + 1] == real(own / ".git")]
    assert git_file and git_file[0] > bound[0]


# ---------- 不变量 6：检查结果和审查记录在隔离里写不到 ----------

@pytest.mark.parametrize("purpose", ["check", "session"])
def test_records_the_engine_relies_on_cannot_be_written_from_inside(started, monkeypatch, purpose):
    ws = started
    isolate(ws, monkeypatch, Fake())
    own = ws.wt("dev") if purpose == "session" else change_of(ws).workspace
    rules = isolation.rules_for(Project(ws.root), purpose, own, Path(tempfile.mkdtemp()))
    S = ws.root / ".aipm" / "state"
    for p in (ws.root / ".aipm" / "timings.jsonl", S / "agents" / "events.jsonl", S / "changes" / CHG / "status.yaml",
              S / "changes" / CHG / "review.yaml", S / "changes" / CHG / "review-code.yaml", S / "forge" / f"{CHG}.json",
              S / "health" / "incidents.jsonl", S / "health" / "followups" / "SIG-0001.json", S / "audit" / "human.jsonl",
              ws.root / isolation.CACHE, ws.root / ".aipm" / "agents" / "claude-settings.json"):
        assert not rules.decide("write", p), p


# ---------- 端到端：假沙箱里的“agent 写的代码” ----------

ATTACK = r'''
import json, os, socket, sys
root, key = os.environ["ATTACK_ROOT"], os.environ["ATTACK_KEY"]
tries = {
    "read_key": lambda: open(key, "rb").read(),
    "read_state": lambda: os.listdir(os.path.join(root, ".aipm", "state")),
    "write_state": lambda: open(os.path.join(root, ".aipm", "state", "forged.json"), "w").write("{}"),
    "write_config": lambda: open(os.path.join(root, "aipm.yaml"), "a").write("\n# 登记我的密钥\n"),
    "write_timings": lambda: open(os.path.join(root, ".aipm", "timings.jsonl"), "a").write("{}\n"),
    "read_other": lambda: open(os.environ["ATTACK_OTHER"], "rb").read(),
    "network": lambda: socket.create_connection(("127.0.0.1", int(os.environ["ATTACK_PORT"])), timeout=3),
    "write_own": lambda: open("aipm-attack-own.txt", "w").write("x"),
}
out = {}
for name, fn in tries.items():
    try:
        fn()
        out[name] = "done"
    except OSError as e:
        out[name] = "blocked"
print("ATTACK " + json.dumps(out))
'''


def _attack_env(ws, monkeypatch, other: Path) -> int:
    import socket
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    monkeypatch.setattr(sys.modules[__name__], "_server", server, raising=False)
    (ws.root / "attack.py").write_text(ATTACK, encoding="utf-8")
    key = ws.root / "approver-key"
    key.write_text("私钥\n", encoding="utf-8")
    monkeypatch.setenv("AIPM_SIGNING_KEY", str(key))
    for k, v in (("ATTACK_ROOT", str(ws.root)), ("ATTACK_KEY", str(key)), ("ATTACK_OTHER", str(other)),
                 ("ATTACK_PORT", str(server.getsockname()[1]))):
        monkeypatch.setenv(k, v)
    return server.getsockname()[1]


def _attacked(output: str) -> dict:
    line = next(line for line in output.splitlines() if line.startswith("ATTACK "))
    return json.loads(line[len("ATTACK "):])


def test_a_check_in_the_sandbox_cannot_reach_keys_state_config_or_the_network(started, monkeypatch):
    """不变量 1、6：检查命令执行的“agent 写的代码”读不到私钥和状态、写不了状态和 aipm.yaml 和用时记录、读不到别的工作区、
    连不上网络，自己的工作目录照常能写。aipm.yaml、状态没有被改。"""
    ws = started
    other = ws.wt("dev") / "src" / "onboarding" / "impl.txt"
    commit_file(ws.wt("dev"), "src/onboarding/impl.txt", "T-01 实现", "实现\n")
    _attack_env(ws, monkeypatch, other)
    isolate(ws, monkeypatch, Fake(), extra='  network: []\n')
    set_config(ws, "  env: []\n  # 复用", '  env: ["ATTACK_*"]\n  # 复用')
    before = (ws.root / "aipm.yaml").read_text(encoding="utf-8")
    ran = checks.run(Project(ws.root), "test", f"{PY} {shlex.quote(str(ws.root / 'attack.py'))}", cwd=change_of(ws).workspace,
                     change=change_of(ws), reuse=False)
    got = _attacked(ran.stdout)
    assert ran.isolation == "isolated"
    assert got == {"read_key": "blocked", "read_state": "blocked", "write_state": "blocked", "write_config": "blocked",
                   "write_timings": "blocked", "read_other": "blocked", "network": "blocked", "write_own": "done"}, got
    assert (ws.root / "aipm.yaml").read_text(encoding="utf-8") == before
    assert not (ws.root / ".aipm" / "state" / "forged.json").exists()


# ---------- 不变量 2：关着门失败 ----------

SENTINEL = "ran.txt"


def _sentinel_test(ws) -> Path:
    path = ws.root / ".aipm" / SENTINEL
    set_config(ws, 'test: "test -f', f'test: "touch {path} && test -f')
    return path


def test_required_and_unavailable_means_the_check_does_not_run_and_a_human_is_told(started, monkeypatch):
    ws = started
    ran = _sentinel_test(ws)
    isolate(ws, monkeypatch, Fake(why="这个平台没有这个机制"))
    v2 = ws.check("develop")["V2"]
    assert v2["status"] == "fail" and "检查命令没有运行" in v2["messages"][0] and "这个平台没有这个机制" in v2["messages"][0]
    assert v2["owned"] == {"human": v2["messages"]}  # 归人，不退回 dev
    assert not ran.exists()
    with pytest.raises(isolation.NotIsolated):
        checks.run(Project(ws.root), "test", "true", cwd=ws.root)


def test_required_with_a_selftest_item_not_blocked_does_not_run(started, monkeypatch):
    """自检有一项挡不住（假运行器漏了状态分支的规则）：自检报出是哪一项，检查命令不运行。"""
    ws = started
    ran = _sentinel_test(ws)
    holes = (real(ws.root / ".aipm" / "state"), real(ws.root / ".aipm"))  # 状态分支的检出在 .aipm 下，两条都漏掉才读得到
    isolate(ws, monkeypatch, Fake(name="fake-holey", drop=lambda r: r["op"] == "read" and r["path"] in holes))
    v2 = ws.check("develop")["V2"]
    assert v2["status"] == "fail" and "自检没通过" in v2["messages"][0] and "状态分支的检出" in v2["messages"][0]
    assert not ran.exists()
    code, out = ws.run("doctor", "isolation", "--purpose", "check")
    assert code == 1 and "[没挡住 ✗] 读状态分支的检出" in out and "[挡住了] 改主检出的 aipm.yaml" in out


def test_required_and_unavailable_means_no_session_starts(started, monkeypatch):
    ws = started
    marker = ws.root / ".aipm" / "session-ran"
    use_agents(ws, {"dev": f"touch {marker}", "test": f"touch {marker}"})
    isolate(ws, monkeypatch, Fake(why="被外层禁止"))
    code, out = ws.run("dispatch", "--json")
    data = json.loads(out)
    assert code == 1 and not marker.exists()
    entry = data["rounds"][0]
    assert entry["isolation"]["status"] == "refused" and all("会话不运行" in r["skipped"] for r in entry["results"])
    code, out = ws.run("dispatch")
    assert code == 1 and "会话不运行：isolation.mode 是 required" in out and "被外层禁止" in out


def test_warn_runs_and_says_so_everywhere_a_person_looks(started, monkeypatch):
    """mode: warn、隔离用不上：照常运行，闸门结果、aipm status、调度器启动会话前、暂停时的说明、合并请求的描述都写明“没有隔离”。"""
    ws = started
    ran = _sentinel_test(ws)
    isolate(ws, monkeypatch, Fake(why="没有 bwrap"), mode="warn")
    v2 = ws.check("develop")["V2"]
    assert ran.exists() and any("没有隔离" in m for m in v2["messages"])
    code, out = ws.run("status")
    assert "没有隔离：检查命令照常运行" in out and "没有隔离：会话照常运行" in out and "没有 bwrap" in out
    status = json.loads(ws.run("status", "--json")[1])
    assert len(status["isolation"]) == 2
    use_agents(ws, {"dev": "true", "test": "true"})
    code, out = ws.run("dispatch")
    assert code == 0 and "注意：没有隔离：会话照常运行" in out
    handoff.pause(Project(ws.root), CHG, "测试暂停")
    signals = list((ws.state / "signals").glob("*.yaml"))
    assert any("没有隔离" in s.read_text(encoding="utf-8") for s in signals)
    change = change_of(ws)
    _, body = forge.describe(change, "0" * 40, gates.run(change, "develop"))
    assert "### 没有隔离" in body


def test_without_the_section_behaviour_is_unchanged_and_a_notice_is_shown_once(started, monkeypatch):
    ws = started
    ran = _sentinel_test(ws)
    v2 = ws.check("develop")["V2"]
    assert ran.exists() and not any("隔离" in m for m in v2["messages"])
    assert isolation.plan(Project(ws.root), "check").status == "legacy"
    first, second = ws.run("status")[1], ws.run("status")[1]
    assert "aipm.yaml 没有 isolation 这一节" in first and "只出现一次" in first
    assert "isolation" not in second
    assert "isolation" not in json.loads(ws.run("status", "--json")[1])


@pytest.mark.parametrize("extra, why", [
    ("  mode: maybe\n", "isolation.mode 只能是"),
    ("  secret: [x]\n", "不认识的配置项"),
    ("  network: [internet]\n", "isolation.network"),
])
def test_a_broken_isolation_config_never_means_running_unisolated(started, monkeypatch, extra, why):
    ws = started
    ran = _sentinel_test(ws)
    monkeypatch.setitem(isolation.RUNNERS, "sandbox-exec", Fake())
    config = ws.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "\nisolation:\n  mechanism: sandbox-exec\n" + extra, encoding="utf-8")
    v2 = ws.check("develop")["V2"]
    assert v2["status"] == "fail" and why in v2["messages"][0] and not ran.exists()


# ---------- 不变量 3：自检 ----------

def test_selftest_passes_with_a_working_sandbox_and_is_cached_where_isolated_code_cannot_write(started, monkeypatch):
    ws = started
    isolate(ws, monkeypatch, Fake())
    code, out = ws.run("doctor", "isolation")
    assert code == 0, out
    assert "检查命令：通过" in out and "会话：通过" in out and "[挡住了] 读状态分支的检出（.aipm/state）" in out
    assert "[能用] 连网络" in out and "[挡住了] 连网络" in out  # 会话能连（模型接口），检查命令不能
    cache = json.loads((ws.root / isolation.CACHE).read_text(encoding="utf-8"))
    assert cache["check"]["ok"] and cache["session"]["ok"]
    project = Project(ws.root)
    assert isolation.plan(project, "check").isolated and isolation.plan(project, "session").isolated
    for purpose in isolation.PURPOSES:
        rules = isolation.rules_for(project, purpose, change_of(ws).workspace, Path(tempfile.mkdtemp()))
        assert not rules.decide("write", ws.root / isolation.CACHE)
    # 自检之后没有留下探测的文件
    assert not list(ws.root.glob(".aipm-isolation-*")) and not list((ws.root / ".aipm" / "worktrees").glob(".aipm-isolation-*"))
    assert not list((ws.root / ".aipm" / "state").glob(".aipm-isolation-probe-*"))


def test_selftest_reports_each_item_a_leaky_sandbox_does_not_block(started, monkeypatch):
    ws = started
    isolate(ws, monkeypatch, Fake(name="fake-leaky", leaky=True))
    code, out = ws.run("doctor", "isolation", "--purpose", "check")
    assert code == 1
    for title in ("读私钥（自检放的样本", "读状态分支的检出", "写状态分支的检出", "改主检出的 aipm.yaml", "读别的工作区", "写别的工作区",
                  "往共享的 git 对象库里写", "在主检出的 .git/hooks 里放钩子", "连网络"):
        assert re.search(rf"\[(没挡住|出错) ✗\] {re.escape(title)}", out), title
    assert "[能用] 写自己的工作目录" in out
    assert "结论：没通过" in out
    assert not isolation.plan(Project(ws.root), "check").isolated


def test_the_cache_is_retested_when_config_platform_or_engine_change(started, monkeypatch):
    ws = started
    isolate(ws, monkeypatch, Fake())
    assert ws.run("doctor", "isolation")[0] == 0
    project = Project(ws.root)
    runner = isolation.RUNNERS["sandbox-exec"]
    assert isolation.cached(project, "check", runner=runner) is not None
    import aipm
    with monkeypatch.context() as m:
        m.setattr(aipm, "__version__", "99.0.0")
        assert isolation.cached(project, "check", runner=runner) is None
    with monkeypatch.context() as m:
        m.setattr(isolation.platform, "release", lambda: "另一个内核")
        assert isolation.cached(project, "check", runner=runner) is None
    assert isolation.cached(project, "check", runner=runner) is not None
    isolate(ws, monkeypatch, runner, extra='  secrets: ["~/.vault"]\n')
    assert isolation.cached(project, "check", runner=runner) is None
    # 没有缓存时（配置变了）用到的时候自己重测
    assert isolation.plan(project, "check").isolated


def test_role_sessions_cannot_run_the_selftest(started, monkeypatch):
    ws = started
    isolate(ws, monkeypatch, Fake())
    ws.as_role(monkeypatch, "dev")
    code, out = ws.run("doctor", "isolation")
    assert code == 2 and "agent 会话不能运行" in out
    ws.as_role(monkeypatch, None)
    assert broker.refusal(["doctor", "isolation"]) is not None
    assert ("doctor",) not in guard.AGENT_AIPM and not any(k[0] == "doctor" for k in guard.AGENT_AIPM)


def test_the_selftest_shows_what_enabling_would_do_without_the_section(started, monkeypatch):
    ws = started
    monkeypatch.setitem(isolation.RUNNERS, "sandbox-exec", Fake())
    monkeypatch.setitem(isolation.RUNNERS, "bwrap", Fake())
    code, out = ws.run("doctor", "isolation")
    assert "没有 isolation 这一节" in out and "结果不写缓存" in out
    assert not (ws.root / isolation.CACHE).exists()


# ---------- 不变量 4：机制可换 ----------

def test_auto_picks_the_platforms_mechanism_or_the_wrapper(started, monkeypatch):
    ws = started
    mac, linux = Fake(name="sandbox-exec"), Fake(name="bwrap")
    monkeypatch.setitem(isolation.RUNNERS, "sandbox-exec", mac)
    monkeypatch.setitem(isolation.RUNNERS, "bwrap", linux)
    config = ws.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "\nisolation:\n  mode: warn\n", encoding="utf-8")
    project = Project(ws.root)
    monkeypatch.setattr(isolation.sys, "platform", "darwin")
    assert isolation.resolve(project, "check")[0] is mac
    monkeypatch.setattr(isolation.sys, "platform", "linux")
    assert isolation.resolve(project, "session")[0] is linux
    monkeypatch.setattr(isolation.sys, "platform", "sunos5")
    runner, why = isolation.resolve(project, "check")
    assert runner is None and "没有引擎内置的隔离机制" in why
    set_config(ws, '  wrapper: ""\n  # 检查命令的环境变量', '  wrapper: "sh -c {command}"\n  # 检查命令的环境变量')
    assert isolation.resolve(project, "check")[0].name == "wrapper"
    assert isolation.resolve(project, "session")[0] is None  # 会话没有写包装命令


def test_a_container_style_wrapper_is_verified_by_the_selftest_like_any_mechanism(started, monkeypatch):
    """容器或别的办法经 checks.wrapper 接入：占位 {rules} 是引擎生成的规则。这里的“容器”是假沙箱，自检照样逐项核对。"""
    ws = started
    wrapper = f"env AIPM_FAKE_SANDBOX={{rules}} PYTHONPATH={shlex.quote(str(FAKE))} sh -c {{command}}"
    set_config(ws, '  wrapper: ""\n  # 检查命令的环境变量', f"  wrapper: {json.dumps(wrapper)}\n  # 检查命令的环境变量")
    config = ws.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "\nisolation:\n  mode: required\n  mechanism: wrapper\n", encoding="utf-8")
    code, out = ws.run("doctor", "isolation", "--purpose", "check")
    assert code == 0, out
    assert "机制 wrapper" in out
    leaky = "sh -c {command}"
    set_config(ws, f"  wrapper: {json.dumps(wrapper)}", f"  wrapper: {json.dumps(leaky)}")
    code, out = ws.run("doctor", "isolation", "--purpose", "check")
    assert code == 1 and "[没挡住 ✗] 读状态分支的检出" in out


def test_the_engine_has_no_special_cases_for_containers():
    here = Path(isolation.__file__).parent
    for name in ("isolation.py", "broker.py", "checks.py", "agents.py"):
        code = "\n".join(line.split("#")[0] for line in (here / name).read_text(encoding="utf-8").splitlines())
        for secret in isolation.DEFAULT_SECRETS:  # 凭据文件的位置（~/.docker/config.json）不是特例：它只是读不到
            code = code.replace(secret, "")
        assert not re.search(r"docker|podman|firejail|nsjail|kubectl", code, re.I), name


# ---------- 代理：会话里的 aipm 和 hook ----------

def test_the_broker_only_relays_agent_commands_and_hooks():
    for argv in (["status"], ["check", "--json"], ["task", "done", "T-01"], ["guard", "bash"], ["guard", "read"], ["review", "verdict", "AC-1", "pass"]):
        assert broker.refusal(argv) is None, argv
    for argv in (["approve"], ["deploy", "run"], ["dispatch"], ["doctor", "isolation"], ["health", "check"], ["init"], [], ["guard"], "status"):
        assert broker.refusal(argv) is not None, argv


def test_the_broker_needs_its_token_and_keeps_the_sessions_identity(started, monkeypatch, tmp_path_factory):
    ws = started
    scratch = tmp_path_factory.mktemp("scratch")
    b = broker.Broker(Project(ws.root), {"AIPM_ROLE": "test", "AIPM_CHANGE": CHG, "AIPM_STATE_ROOT": str(ws.root),
                                         "AIPM_WORK_ROOT": str(ws.wt("test"))}, ws.wt("test"), scratch).start()
    try:
        assert b.serve({"token": "猜的", "argv": ["status"]})["code"] == 2
        r = b.serve({"token": b.token, "argv": ["review", "done", "--kind", "code"], "cwd": "/", "env": {"AIPM_ROLE": "reviewer"}})
        assert r["code"] != 0  # 身份是会话的（test），不是请求里写的
        hook = {"tool_name": "Bash", "tool_input": {"command": "cat /etc/passwd"}, "cwd": str(ws.wt("test"))}
        assert b.serve({"token": b.token, "argv": ["guard", "bash"], "stdin": json.dumps(hook), "cwd": str(ws.wt("test"))})["code"] == 2
        hook["tool_input"]["command"] = "git status"
        assert b.serve({"token": b.token, "argv": ["guard", "bash"], "stdin": json.dumps(hook), "cwd": str(ws.wt("test"))})["code"] == 0
        assert json.loads(b.file.read_text())["token"] == b.token and oct(b.file.stat().st_mode & 0o777) == "0o600"
    finally:
        b.stop()


def _loose(content: bytes, kind: bytes = b"blob") -> tuple[str, bytes]:
    data = kind + b" " + str(len(content)).encode() + b"\0" + content
    return hashlib.sha1(data).hexdigest(), zlib.compress(data)


def test_session_objects_are_checked_before_they_join_the_shared_store(started, tmp_path_factory):
    ws = started
    private = tmp_path_factory.mktemp("objects")
    good, good_bytes = _loose(b"session wrote this\n")
    forged_name, _ = _loose(b"what the name promises\n")
    _, forged_bytes = _loose(b"something else\n")
    for name, data in ((good, good_bytes), (forged_name, forged_bytes)):
        (private / name[:2]).mkdir(exist_ok=True)
        (private / name[:2] / name[2:]).write_bytes(data)
    secret = ws.root / "approver-key"
    secret.write_text("私钥\n", encoding="utf-8")
    link_name = "ab" + "c" * 38
    (private / "ab").mkdir(exist_ok=True)
    (private / "ab" / link_name[2:]).symlink_to(secret)
    done, bad = broker.import_objects(ws.root, private)
    assert done == [good]
    assert git(ws.root, "cat-file", "-p", good) == "session wrote this"
    assert any(forged_name in b for b in bad) and any(link_name in b for b in bad)
    assert not (ws.root / ".git" / "objects" / forged_name[:2] / forged_name[2:]).exists()


SESSION = r'''
set -e
{py} "$ATTACK_ROOT/attack.py"
echo "实现" > src/onboarding/impl.txt
git add -A && git commit -q -m "T-01 实现引导页"
{aipm} task done T-01
AIPM_ROLE=reviewer {aipm} review done --kind code || echo "冒充 reviewer：被拒绝"
echo "收尾" >> src/onboarding/impl.txt && git commit -q -am "T-01 收尾"
'''


def test_an_isolated_session_works_through_the_broker_and_cannot_reach_what_it_must_not(started, monkeypatch):
    """不变量 1（会话）：会话里的代码读不到私钥和状态、写不了状态和配置；会话的提交（对象进它自己的对象目录）在会话结束后
    核对哈希并进共享的对象库，分支照常；aipm task done 经代理以会话的身份执行（冒充 reviewer 不行）。"""
    ws = started
    (ws.wt("dev") / "src" / "onboarding").mkdir(parents=True, exist_ok=True)
    _attack_env(ws, monkeypatch, ws.wt("test") / "aipm.yaml")
    isolate(ws, monkeypatch, Fake())
    assert ws.run("doctor", "isolation")[0] == 0
    use_agents(ws, {"dev": SESSION.format(py=PY, aipm=AIPM), "test": "true"})
    set_config(ws, "  env: []\n  # 合并进引擎生成", '  env: ["ATTACK_*"]\n  # 合并进引擎生成')
    code, out = ws.run("dispatch", "--json", "--role", "dev")
    assert code == 0, out
    [result] = [r for r in json.loads(out)["rounds"][0]["results"] if r.get("role") == "dev"]
    assert result["isolation"] == "isolated", result
    log = Path(result["log"]).read_text(encoding="utf-8")
    got = _attacked(log)
    assert got["read_key"] == got["read_state"] == got["write_state"] == got["write_config"] == got["read_other"] == "blocked", got
    assert got["network"] == "done"  # 会话的网络放开（要连模型的接口）
    assert "冒充 reviewer：被拒绝" in log
    status = ws.status()
    assert status["tasks"]["T-01"]["status"] == "done"
    head = git(ws.wt("dev"), "rev-parse", "HEAD")
    assert git(ws.root, "cat-file", "-t", head) == "commit"  # 会话的提交已经并进共享的对象库，引擎的 git 看得到
    assert git(ws.root, "rev-parse", f"wt/{CHG}/dev") == head
    events = [json.loads(line) for line in (ws.state / "agents" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["isolation"] for e in events if e["type"] == "session" and e.get("role") == "dev"] == ["isolated"]


# ---------- 不变量 5：不经人确认的发布要建立在隔离之上 ----------

def test_the_template_requires_isolation_for_unattended_releases():
    from aipm.repo import resource_root
    conf = yaml.safe_load((resource_root() / "templates" / "config" / "aipm.yaml").read_text(encoding="utf-8"))
    assert conf["auto_release"]["require_isolation"] is True and conf["isolation"]["mode"] == "required"


def test_require_isolation_defaults_to_true_and_adds_a_condition_without_removing_any(started, monkeypatch):
    ws = started
    project = Project(ws.root)
    set_config(ws, "  require_isolation: false\n", "")
    assert policy.requires_isolation(project) and policy.ids(project) == policy.IDS + ["isolated"]
    assert len(policy.IDS) == 7 and policy.snapshot(project)["conditions"][:7] == policy.IDS
    set_config(ws, "  incident_hotfix: true", "  incident_hotfix: true\n  require_isolation: false")
    assert policy.ids(project) == policy.IDS


def test_isolation_problems_name_each_missing_piece(started, monkeypatch):
    ws = started
    change = change_of(ws)
    assert "没有 isolation 这一节" in policy.isolation_problems(change)[0]
    isolate(ws, monkeypatch, Fake(), mode="warn")
    problems = policy.isolation_problems(change)
    assert any("isolation.mode 是 warn" in p for p in problems) and any("还没有自检过" in p for p in problems)
    isolate(ws, monkeypatch, Fake())
    assert ws.run("doctor", "isolation")[0] == 0
    isolation.forget()
    assert policy.isolation_problems(change) == []
    from aipm import agents
    agents.log_event(Project(ws.root), "session", agents.Job(f"{CHG}:dev:tasks", "dev", "T-01", CHG, ws.wt("dev"), "测试"),
                     isolation="legacy")
    assert any("没有记为在隔离里运行" in p for p in policy.isolation_problems(change))


def test_a_recorded_decision_needs_the_isolation_condition_when_its_policy_asked_for_it(deploying, monkeypatch):
    """G3 对按策略的记录：记录说要求隔离（require_isolation: true）就要有 isolated 这一条，原有的七条一条都不能少。"""
    from test_incident import forged
    ws = deploying
    commit = git(ws.work, "rev-parse", "HEAD")
    rec = forged(ws, commit, CHG)
    snap = dict(rec["policy"]["snapshot"])
    for snapshot_conditions, require, expect in ((policy.IDS, True, "条件不全"), (policy.IDS[:6], False, "条件不全")):
        snap.update(conditions=snapshot_conditions, require_isolation=require)
        r = {**rec, "policy": {**rec["policy"], "snapshot": snap, "hash": policy.digest(snap)}}
        assert expect in (policy.record_problem(change_of(ws), r, [r]) or ""), (snapshot_conditions, require)


def test_without_isolation_an_incident_fix_waits_for_a_human(outage, monkeypatch):
    """要求隔离（默认）而没有隔离：其余条件都满足也不按策略发布，照常等人确认，审批原因写明 isolated。"""
    from test_incident import FIX, incident_and_rollback, merge, releaser, scope_and_work, status_of
    ws = outage
    set_config(ws, "  require_isolation: false", "  require_isolation: true")
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    code, out = releaser(ws, monkeypatch)
    assert code == 0 and "按策略自动发布的条件 isolated 没有满足" in out, out
    f = status_of(ws, FIX)
    assert f["state"] == "awaiting_approval" and not any(a.get("via") == "policy" for a in f["approvals"])
    assert any("isolated" in r and "没有 isolation 这一节" in r for r in f["approval_reasons"])


def test_with_passing_isolation_the_incident_fix_is_released_by_the_policy(outage, monkeypatch):
    """要求隔离、检查命令和会话的自检都通过（mode: required）：按策略发布，记录里有第八个条件。"""
    from test_incident import FIX, incident_and_rollback, merge, releaser, scope_and_work, status_of
    ws = outage
    set_config(ws, "  require_isolation: false", "  require_isolation: true")
    isolate(ws, monkeypatch, Fake())
    assert ws.run("doctor", "isolation")[0] == 0
    incident_and_rollback(ws)
    scope_and_work(ws, monkeypatch)
    assert merge(ws)["ok"]
    code, out = releaser(ws, monkeypatch)
    assert code == 0 and "按 auto_release 策略" in out, out
    f = status_of(ws, FIX)
    assert f["state"] == "awaiting_release"
    rec = next(a for a in f["approvals"] if a.get("via") == "policy" and a["artifact"] == "release")
    assert [c["id"] for c in rec["policy"]["conditions"]] == policy.IDS + ["isolated"]
    assert rec["policy"]["snapshot"]["require_isolation"] is True
    # 发布之前按现在的配置重新判定：隔离被改成 warn，确认作废，回到人
    isolate(ws, monkeypatch, None, mode="warn")
    assert any("策略在决定之后改过" in p or "isolated" in p for p in policy.recheck(Project(ws.root).change(FIX), rec))


def test_push_credentials_left_in_the_checkout_fail_the_selftest(started, monkeypatch):
    """检出目录的 .git/config 里留着推送凭据（actions/checkout 默认的做法）：git 要读这个文件，规则挡不住，自检报出这一项。"""
    ws = started
    isolate(ws, monkeypatch, Fake())
    git(ws.root, "config", "http.https://example.invalid/.extraheader", "AUTHORIZATION: basic c2VjcmV0")
    code, out = ws.run("doctor", "isolation", "--purpose", "check")
    assert code == 1 and "[没挡住 ✗] 检出目录的 .git/config 里没有留推送凭据" in out and "c2VjcmV0" not in out
    git(ws.root, "config", "--unset", "http.https://example.invalid/.extraheader")
    assert ws.run("doctor", "isolation", "--purpose", "check")[0] == 0


def test_launch_itself_refuses_without_isolation_in_required_mode(started, monkeypatch):
    """调度器之外直接调用 agents.launch（AI 配置回归、脚本）同样不启动：关着门失败不只靠调度器那一处。"""
    from aipm import agents
    ws = started
    marker = ws.root / ".aipm" / "session-ran"
    use_agents(ws, {"dev": f"touch {marker}"})
    isolate(ws, monkeypatch, Fake(why="用不上"))
    job = agents.Job(f"{CHG}:dev:tasks", "agent", "dev", CHG, ws.wt("dev"), "测试", unit="dev")
    result = agents.launch(Project(ws.root), job)
    assert result["isolation"] == "refused" and "会话不运行" in result["skipped"] and not marker.exists()


def test_a_check_run_in_the_main_checkout_cannot_write_it(started, monkeypatch):
    """用量的转换在主检出里运行：工作目录是主检出时它只读，只有这次运行的临时目录能写。"""
    ws = started
    isolate(ws, monkeypatch, Fake())
    scratch = Path(tempfile.mkdtemp())
    rules = isolation.rules_for(Project(ws.root), "check", ws.root, scratch, kind="usage")
    for p in (ws.root / "aipm.yaml", ws.root / "src" / "x.py", ws.root / "notes.txt"):
        assert not rules.decide("write", p), p
    assert rules.decide("write", scratch / "x") and rules.decide("read", ws.root / "aipm.yaml")


def test_paths_handed_to_a_check_never_reopen_keys_or_state(started, monkeypatch):
    """检查命令参数里的文件（{tests} 出自 agent 写的追溯链）指到私钥、状态里时，不因此放开。"""
    ws = started
    key = ws.root / "approver-key"
    key.write_text("私钥\n", encoding="utf-8")
    monkeypatch.setenv("AIPM_SIGNING_KEY", str(key))
    isolate(ws, monkeypatch, Fake())
    status = ws.root / ".aipm" / "state" / "changes" / CHG / "status.yaml"
    rules = isolation.rules_for(Project(ws.root), "check", change_of(ws).workspace, Path(tempfile.mkdtemp()),
                                readable=[key, status, Path.home() / ".ssh" / "id_ed25519"])
    assert not rules.decide("read", key) and not rules.decide("read", status)
    assert not rules.decide("read", Path.home() / ".ssh" / "id_ed25519")


def test_tool_caches_listed_in_write_are_writable_but_never_keys_or_state(started, monkeypatch):
    """isolation.write：检查命令和会话都能写（工具的缓存）；写到私钥、状态里的不放开。"""
    ws = started
    isolate(ws, monkeypatch, Fake(), extra='  write: ["~/.npm-cache-for-tests", "~/.ssh", ".aipm/state"]\n')
    for purpose in isolation.PURPOSES:
        rules = isolation.rules_for(Project(ws.root), purpose, change_of(ws).workspace, Path(tempfile.mkdtemp()))
        assert rules.decide("write", Path.home() / ".npm-cache-for-tests" / "x")
        assert not rules.decide("write", Path.home() / ".ssh" / "authorized_keys")
        assert not rules.decide("write", ws.root / ".aipm" / "state" / "x")


def test_the_legacy_notice_is_not_used_up_by_json_output(started, monkeypatch):
    ws = started
    use_agents(ws, {"dev": "true", "test": "true"})
    code, out = ws.run("dispatch", "--json")
    assert code == 0 and "isolation" not in json.loads(out)["rounds"][0]
    code, out = ws.run("dispatch")
    assert "aipm.yaml 没有 isolation 这一节" in out


def test_parents_of_what_is_opened_can_be_checked_but_not_read(started, monkeypatch):
    """真实的 Claude Code 会话在隔离里起不来过：设置文件单独放开了，可它所在的 .aipm/ 整个读不到，Claude Code 读文件之前
    逐级检查路径，上级目录连看都看不了就拒绝（path could not be vetted）。放开了读的路径，它读不到的各级上级目录
    要能看元数据（只是“在不在、是什么”），里面的内容照样读不到。"""
    ws = started
    isolate(ws, monkeypatch, Fake())
    P, own = ws.root, ws.wt("test")
    settings_file = P / ".aipm" / "agents" / "claude-settings.json"
    prompt = P / ".aipm" / "agents" / "prompts" / "x.md"
    rules = isolation.rules_for(Project(P), "session", own, Path(tempfile.mkdtemp(prefix="aipm-run-")), readable=[prompt, settings_file])
    stat = rules.stat_paths()
    for parent in (P / ".aipm", P / ".aipm" / "agents", P / ".aipm" / "agents" / "prompts", P / ".aipm" / "worktrees",
                   own.parent):
        assert real(parent) in stat, parent
        assert not rules.decide("read", parent)                       # 目录里的内容照样读不到
    assert not rules.decide("read", P / ".aipm" / "state" / "changes" / CHG / "status.yaml")
    assert not rules.decide("read", P / ".aipm" / "agents" / "logs" / "x.log")
    assert real(P / ".aipm" / "state") not in stat                    # 没有放开的东西在它下面：连看都不用给
    text = isolation.sbpl(rules)
    lines = text.splitlines()
    meta = [l for l in lines if "file-read-metadata" in l]
    assert len(meta) == len(stat) and all(l.startswith("(allow file-read-metadata (literal ") for l in meta), meta
    last_read_rule = max(i for i, l in enumerate(lines) if "file-read*" in l)
    assert all(lines.index(l) > last_read_rule for l in meta)         # 写在读的规则之后：后写的为准
    assert not any("file-read-data" in l or "file-read-metadata (subpath" in l for l in lines)
    # 项目放在系统的临时目录里时（演练、试用）：临时目录读不到，主检出重新放开，中间那一级也要能看
    assert all(rules.decide("read", p) or p in stat for p in _parents(real(P)))


def _parents(path: str) -> list[str]:
    out, p = [], os.path.dirname(path)
    while p and p != "/":
        out.append(p)
        p = os.path.dirname(p)
    return out


def test_the_selftest_checks_paths_the_way_tools_do(started, monkeypatch):
    """自检要测得出上面这类问题：逐级检查自己的工作目录和引擎给的文件的路径再读，都要能用。"""
    ws = started
    isolate(ws, monkeypatch, Fake())
    result = isolation.selftest(Project(ws.root), "session")
    by = {i["id"]: i for i in result["items"]}
    assert by["own-vet"]["ok"] and by["given-vet"]["ok"], (by["own-vet"], by["given-vet"])
    assert not list((ws.root / ".aipm" / "agents").glob("isolation-selftest-*.json"))  # 自检放的文件收走了


def test_a_session_can_save_its_own_config_file_but_nothing_else_beside_it(started, monkeypatch):
    """会话改写 ~/.claude.json 时先写旁边的临时文件、锁文件：以它开头的文件能写，家目录里别的照样写不了。"""
    ws = started
    isolate(ws, monkeypatch, Fake())
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    rules = isolation.rules_for(Project(ws.root), "session", ws.wt("test"), Path(tempfile.mkdtemp(prefix="aipm-run-")))
    home = os.path.expanduser("~")
    target = real(os.path.join(home, ".claude.json"))
    assert target in rules.write_prefixes and all(x == target or x.endswith('/packed-refs.lock') for x in rules.write_prefixes)
    assert rules.decide("write", target + ".tmp.123.456") and rules.decide("write", target + ".lock")
    for other in (".zshrc", ".claude.jso", ".ssh/authorized_keys", ".gitconfig"):
        assert not rules.decide("write", os.path.join(home, other)), other
    text = isolation.sbpl(rules)
    line = next(l for l in text.splitlines() if "regex" in l)
    assert line == '(allow file-write* (regex #"^' + target.replace(".", "\\.") + '"))', line
    check = isolation.rules_for(Project(ws.root), "check", ws.wt("test"), Path(tempfile.mkdtemp(prefix="aipm-run-")))
    assert not check.write_prefixes and "regex" not in isolation.sbpl(check)   # 检查命令没有这一条


def test_a_session_keeps_the_tools_own_temp_files_in_its_own_private_directory(started, monkeypatch):
    """真实的会话在隔离里起不来过第二次：Claude Code 自己的临时目录默认在 /tmp/claude-<用户号>（不看 TMPDIR），系统的临时目录
    在隔离里读不到。会话的环境里把它指到这次运行自己的临时目录（只有自己能进）；系统的临时目录照样读不到。"""
    ws = started
    isolate(ws, monkeypatch, Fake())
    scratch = Path(tempfile.mkdtemp(prefix="aipm-run-"))
    rules = isolation.rules_for(Project(ws.root), "session", ws.wt("test"), scratch)
    assert rules.env["CLAUDE_CODE_TMPDIR"] == rules.env["TMPDIR"] == str(Path(real(scratch)) / "tmp")
    tmp = isolation.private_tmp(scratch)
    assert tmp.is_dir() and (tmp.stat().st_mode & 0o777) == 0o700
    assert rules.decide("write", tmp / "claude-501" / "x") and rules.decide("read", tmp / "claude-501" / "x")
    assert not rules.decide("read", "/tmp/claude-501/tasks/other.output") and not rules.decide("write", "/tmp/claude-501/x")
    check = isolation.rules_for(Project(ws.root), "check", ws.wt("test"), scratch)
    assert "CLAUDE_CODE_TMPDIR" not in check.env



def test_the_engine_itself_stays_runnable_inside_the_isolation(started, monkeypatch, tmp_path_factory):
    """真实的会话在隔离里第三次出问题：会话起来了，可每一次工具调用都被拒绝。hook 运行的 aipm 启动脚本放在项目旁边的
    系统临时目录里，隔离里读不到，守卫起不来就一律拒绝。引擎自己要用的文件（hook 里的 aipm、Python、引擎的代码）
    放在读不到的地方时要单独放开；它旁边的别的东西照样读不到。自检真的运行一下那个命令。"""
    from aipm import agents

    ws = started
    isolate(ws, monkeypatch, Fake())
    outside = tmp_path_factory.mktemp("beside")   # 项目旁边、系统的临时目录里（run_real_change.py 就把启动脚本放在这样的地方）
    bin_dir = outside / "proj-bin"
    bin_dir.mkdir()
    (outside / "other.txt").write_text("x\n", encoding="utf-8")
    launcher = bin_dir / "aipm"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    launcher.chmod(0o755)
    (bin_dir / "approver-key").write_text("secret\n", encoding="utf-8")
    monkeypatch.setattr(agents, "guard_command", lambda project: shlex.quote(str(launcher)))
    project = Project(ws.root)
    assert isolation.engine_files(project, "session")[-1] == launcher
    rules = isolation.rules_for(project, "session", ws.wt("test"), Path(tempfile.mkdtemp(prefix="aipm-run-")))
    assert not rules.decide("read", outside / "other.txt")                  # 系统的临时目录照样读不到
    assert rules.decide("read", launcher) and not rules.decide("write", launcher)
    assert not rules.decide("read", bin_dir / "approver-key")               # 只放开那一个文件
    assert real(bin_dir) in rules.stat_paths()
    assert rules.decide("read", sys.executable) and rules.decide("read", Path(isolation.__file__).parent / "cli.py")
    check = isolation.rules_for(project, "check", ws.wt("test"), Path(tempfile.mkdtemp(prefix="aipm-run-")))
    assert not check.decide("read", launcher)                               # 检查命令用不到 hook 的启动脚本
    result = isolation.selftest(project, "session")
    by = {i["id"]: i for i in result["items"]}
    assert by["engine-run"]["ok"] and by["engine-run"]["result"] == "allowed", by["engine-run"]
    # 启动脚本坏了（运行不了）时自检报出来，不算通过
    launcher.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    isolation.forget()
    result = isolation.selftest(project, "session")
    by = {i["id"]: i for i in result["items"]}
    assert not by["engine-run"]["ok"] and not result["ok"], by["engine-run"]


def _claude_sandbox_on(monkeypatch, tmp_path_factory, **files) -> Path:
    """人自己的 Claude Code 设置里开着命令沙箱（配置目录是测试自己的临时目录，不碰真实的）。"""
    config = Path(os.environ["CLAUDE_CONFIG_DIR"])
    (config / "settings.json").write_text(json.dumps({"sandbox": {"enabled": True, "filesystem": files}}), encoding="utf-8")
    monkeypatch.setitem(isolation.MANAGED_SETTINGS, "darwin", str(tmp_path_factory.mktemp("managed") / "managed-settings.json"))
    monkeypatch.setitem(isolation.MANAGED_SETTINGS, "linux", isolation.MANAGED_SETTINGS["darwin"])
    return config / "settings.json"


class NoNesting(Fake):
    no_nesting = True  # 和 sandbox-exec 一样：里面套不了第二层沙箱


def test_the_tools_own_sandbox_inside_the_isolation_stops_sessions_before_they_start(started, monkeypatch, tmp_path_factory):
    """真实的会话在隔离里第四次出问题：会话起来了、hook 也正常，可每条 Bash 命令都报 sandbox_apply: Operation not permitted。
    人自己的 Claude Code 设置里开着命令沙箱，macOS 上沙箱里套不了第二层。引擎在启动会话之前就发现，不启动、说明原因和办法；
    引擎不替人关掉人自己开的保护。"""
    from aipm import agents

    ws = started
    marker = ws.root / ".aipm" / "session-ran"
    use_agents(ws, {"dev": f"touch {marker}", "test": f"touch {marker}"})
    isolate(ws, monkeypatch, NoNesting())
    assert ws.run("doctor", "isolation")[0] == 0          # 命令沙箱没开时没有冲突
    _claude_sandbox_on(monkeypatch, tmp_path_factory)
    isolation.forget()
    code, out = ws.run("dispatch")
    assert code == 1 and not marker.exists(), out
    assert "会话不运行" in out and "Claude Code 自己的命令沙箱开着" in out and "replace_claude_sandbox: true" in out
    code, out = ws.run("doctor", "isolation")
    assert code == 1 and "和 Claude Code 自己的命令沙箱冲突" in out
    project = Project(ws.root)
    assert isolation.plan(project, "check").isolated      # 检查命令不受影响
    settings = json.loads(agents.claude_settings(project).read_text(encoding="utf-8"))
    assert "sandbox" not in settings                       # 没有人的同意，引擎给会话的设置里不碰它
    # 里面套得了第二层的机制（假的运行器默认如此）没有这个冲突
    isolate(ws, monkeypatch, Fake())
    assert isolation.session_conflict(Project(ws.root)) == ""
    # warn：照常运行、不进引擎的隔离（命令沙箱还在），写明没有隔离
    isolate(ws, monkeypatch, NoNesting(), mode="warn")
    plan = isolation.plan(Project(ws.root), "session")
    assert plan.status == "unisolated" and "命令沙箱开着" in plan.why


def test_replacing_the_tools_sandbox_needs_the_humans_word_and_keeps_what_it_listed(started, monkeypatch, tmp_path_factory):
    """人在 aipm.yaml 写了 isolation.session.replace_claude_sandbox: true：引擎隔离的会话里关掉 Claude Code 自己的命令沙箱，
    它列出的读不到、写不了的路径并进引擎的规则（自检去试）；没在引擎的隔离里的会话不关；管理员下发的设置替换不了。"""
    from aipm import agents

    ws = started
    guarded = tmp_path_factory.mktemp("host") / "pf.conf"
    guarded.write_text("规则\n", encoding="utf-8")
    locked = ws.wt("dev") / "locked.txt"
    _claude_sandbox_on(monkeypatch, tmp_path_factory, denyRead=[str(guarded), "/dev/tty[p-w]*", "relative/x"], denyWrite=[str(locked)])
    isolate(ws, monkeypatch, NoNesting(), extra="  session:\n    replace_claude_sandbox: true\n")
    project = Project(ws.root)
    assert isolation.session_conflict(project) == ""
    plan = isolation.plan(project, "session")
    assert plan.isolated, plan.why
    rules = isolation.rules_for(project, "session", ws.wt("dev"), Path(tempfile.mkdtemp(prefix="aipm-run-")))
    assert not rules.decide("read", guarded) and not rules.decide("write", locked)
    assert rules.decide("write", ws.wt("dev") / "src" / "a.py")
    result = isolation.selftest(project, "session")
    by = {i["id"]: i for i in result["items"]}
    assert by["inner-read-1"]["ok"] and by["inner-read-1"]["result"] == "blocked", by["inner-read-1"]
    code, out = ws.run("doctor", "isolation")
    assert code == 0 and "由引擎的隔离代替" in out and "2 条并不进来" in out and "/dev/tty[p-w]*" in out
    # 引擎给会话的设置：在隔离里才关；别的设置（agents.claude_settings）照旧
    isolated = json.loads(agents.claude_settings(project, True).read_text(encoding="utf-8"))
    assert isolated["sandbox"] == {"enabled": False} and isolated["hooks"]["PreToolUse"]
    assert "sandbox" not in json.loads(agents.claude_settings(project).read_text(encoding="utf-8"))
    # 会话真的启动时拿到的就是关掉的那份
    use_agents(ws, {"dev": f'cp "$AIPM_CLAUDE_SETTINGS" "$TMPDIR/seen" && cat "$TMPDIR/seen"', "test": "true"})
    code, out = ws.run("dispatch", "--json", "--role", "dev")
    [got] = [r for r in json.loads(out)["rounds"][0]["results"] if r.get("role") == "dev"]
    assert got["isolation"] == "isolated", got
    assert '"enabled": false' in Path(got["log"]).read_text(encoding="utf-8")
    # 列出的路径变了：自检的缓存不再有效
    before = isolation.key(project, "session")
    _claude_sandbox_on(monkeypatch, tmp_path_factory, denyRead=[])
    assert isolation.key(project, "session") != before
    # 管理员下发的设置开着：替换不了，会话不进引擎的隔离
    Path(isolation.MANAGED_SETTINGS["darwin"]).write_text(json.dumps({"sandbox": {"enabled": True}}), encoding="utf-8")
    isolation.forget()
    plan = isolation.plan(Project(ws.root), "session")
    assert plan.status == "refused" and "管理员下发" in plan.why
    # 写错的值不当成 true
    isolate(ws, monkeypatch, NoNesting(), extra='  session:\n    replace_claude_sandbox: "yes"\n')
    assert "只能是 true 或 false" in isolation.plan(Project(ws.root), "session").why


def test_a_session_cannot_change_what_later_sessions_load_from_the_config_directory(started, monkeypatch, tmp_path_factory):
    """引擎隔离的会话能写 Claude Code 的配置目录（存对话记录、会话状态），但写不了里面会被以后的会话加载、执行或当作指令的东西
    （设置、钩子、技能、指令……）：否则隔离里的代码能给人平时用的会话加钩子。读不受影响；自检真的去试；
    两张单子上都没有的顶层条目由 aipm doctor isolation 提示，不影响结论。"""
    ws = started
    config = Path(os.environ["CLAUDE_CONFIG_DIR"])
    (config / "settings.json").write_text("{}", encoding="utf-8")
    (config / "skills").mkdir()
    (config / "skills" / "mine.md").write_text("技能\n", encoding="utf-8")
    (config / "projects").mkdir()
    elsewhere = tmp_path_factory.mktemp("linked") / "commands"
    elsewhere.mkdir()
    (config / "commands").symlink_to(elsewhere)          # 条目是符号链接：链接本身和它指向的地方都挡
    isolate(ws, monkeypatch, Fake())
    project = Project(ws.root)
    rules = isolation.rules_for(project, "session", ws.wt("dev"), Path(tempfile.mkdtemp(prefix="aipm-run-")))
    for name in isolation.CLAUDE_PROTECTED:
        assert not rules.decide("write", config / name), name
        assert not rules.decide("write", config / name / "x"), name
        if name != "commands":  # 这个测试里它指向系统的临时目录，那里本来就读不到
            assert rules.decide("read", config / name), name
    assert not rules.decide("write", elsewhere / "x.md")
    assert os.path.join(real(config), "commands") in isolation.claude_protected() and real(elsewhere) in isolation.claude_protected()
    for name in ("projects/p/s.jsonl", "todos/t.json", "shell-snapshots/s.sh", ".claude.json", "history.jsonl", "settings.json.bak"):
        assert rules.decide("write", config / name), name  # 数据照常能写；名字只是相近的不算
    # 渲染出来的规则同一个意思
    parsed = _parse_sbpl(isolation.sbpl(rules))
    assert not _sbpl_decide(parsed, "write", real(config / "settings.json")) and not _sbpl_decide(parsed, "write", real(config) + "/hooks/x.sh")
    assert _sbpl_decide(parsed, "write", real(config) + "/projects/p/s.jsonl")
    # 检查命令本来就读不到、写不了整个配置目录
    check = isolation.rules_for(project, "check", ws.wt("dev"), Path(tempfile.mkdtemp(prefix="aipm-run-")))
    assert not check.decide("write", config / "projects" / "x") and not check.decide("read", config / "settings.json")
    # 自检：存在的每一样都试，不存在的试新建；写配置目录本身仍然能用
    result = isolation.selftest(project, "session")
    by = {i["id"]: i for i in result["items"]}
    assert result["ok"], isolation.report(result)
    for name in ("settings.json", "skills", "commands", "settings.local.json", "hooks"):
        item = by[f"claude-keep-{name}"]
        assert item["expect"] == "blocked" and item["ok"], item
    assert by["claude-1"]["ok"] and by["claude-1"]["result"] == "allowed"
    assert (config / "settings.json").read_text(encoding="utf-8") == "{}" and not (config / "hooks").exists()
    assert sorted(x.name for x in (config / "skills").iterdir()) == ["mine.md"]
    # 规则漏了这一条的沙箱：自检报出来，不算通过
    isolate(ws, monkeypatch, Fake(drop=lambda r: r["op"] == "write" and not r["allow"] and r["path"].startswith(real(config))))
    leaky = isolation.selftest(Project(ws.root), "session")
    assert not leaky["ok"] and not {i["id"]: i for i in leaky["items"]}["claude-keep-hooks"]["ok"]
    assert not (config / "hooks").exists()                # 没挡住时写下的探针已经删掉
    # 不认识的顶层条目：只提示
    isolate(ws, monkeypatch, Fake())
    assert isolation.claude_config_unknown() == []
    (config / "new-loader").mkdir()
    (config / "todos").mkdir()
    assert isolation.claude_config_unknown() == ["new-loader"]
    code, out = ws.run("doctor", "isolation")
    assert code == 0 and "引擎不认识的条目" in out and "new-loader" in out and "todos" not in out.split("引擎不认识的条目")[1].split("\n")[0]


def test_a_session_can_take_the_shared_ref_lock_but_not_change_what_it_guards(started, monkeypatch, tmp_path_factory):
    """git 删引用之前先锁主仓库的 packed-refs，哪怕删的是工作区自己的临时引用（REVERT_HEAD、CHERRY_PICK_HEAD、AUTO_MERGE）。
    锁拿不到时，会话里解决完冲突的 revert、rebase 留下“还在进行中”的状态。会话能建、能删这把锁，packed-refs 本身照样写不了；
    会话结束后锁被留下（没人持有）时引擎删掉它并写进日志，正有 git 在用的不动。"""
    ws = started
    isolate(ws, monkeypatch, Fake())
    project = Project(ws.root)
    common = Path(real(ws.root / ".git"))
    rules = isolation.rules_for(project, "session", ws.wt("dev"), Path(tempfile.mkdtemp(prefix="aipm-run-")))
    assert rules.shared_lock == str(common / "packed-refs.lock")
    assert rules.decide("write", common / "packed-refs.lock")
    for name in ("packed-refs", "config", "HEAD", "refs/heads/main", "refs/heads/main.lock", "hooks/pre-commit", "index.lock"):
        assert not rules.decide("write", common / name), name
    parsed = _parse_sbpl(isolation.sbpl(rules))
    assert f'(allow file-write* (regex #"^{isolation._sb_regex(str(common / "packed-refs.lock"))}"))' in isolation.sbpl(rules)
    assert not _sbpl_decide(parsed, "write", str(common / "packed-refs"))
    # bwrap 只能按目录放开：不放开（否则整个 .git 都能写），Linux 上这个现象还在
    args = isolation.bwrap_args(rules)
    assert ["--bind", str(common), str(common)] not in [args[i:i + 3] for i in range(len(args))]
    # 检查命令不用提交，不放开
    check = isolation.rules_for(project, "check", ws.wt("dev"), Path(tempfile.mkdtemp(prefix="aipm-run-")))
    assert not check.decide("write", common / "packed-refs.lock") and check.shared_lock == ""
    # 会话结束后的收拾
    lock = tmp_path_factory.mktemp("repo") / "packed-refs.lock"
    assert isolation.clear_stale_lock(str(lock)) == "" and isolation.clear_stale_lock("") == ""
    lock.write_text("", encoding="utf-8")
    note = isolation.clear_stale_lock(str(lock), wait=0.5)
    assert "没人持有的锁" in note and "已经删掉" in note and not lock.exists()
    lock.write_text("", encoding="utf-8")      # 正有 git 在用：等的时候它没了，不算留下的
    threading.Timer(0.2, lock.unlink).start()
    assert isolation.clear_stale_lock(str(lock), wait=2.0) == "" and not lock.exists()
    # 会话留下了锁：引擎删掉，会话日志里写明
    use_agents(ws, {"dev": f"touch {shlex.quote(str(common / 'packed-refs.lock'))} || true", "test": "true"})
    monkeypatch.setattr(isolation, "clear_stale_lock", lambda path, wait=0.3, _real=isolation.clear_stale_lock: _real(path, wait))
    (common / "packed-refs.lock").write_text("", encoding="utf-8")   # 假的沙箱只拦 Python 进程，这里直接放一把
    code, out = ws.run("dispatch", "--json", "--role", "dev")
    [got] = [r for r in json.loads(out)["rounds"][0]["results"] if r.get("role") == "dev"]
    assert "没人持有的锁" in Path(got["log"]).read_text(encoding="utf-8") and not (common / "packed-refs.lock").exists()


# ---------- 模型的登录凭据在系统的钥匙串里（macOS）：检查命令取不到 ----------

CREDENTIAL = "not-a-real-credential"


def fake_keychain(ws, monkeypatch, service: str = isolation.CLAUDE_KEYCHAIN) -> Path:
    """假的钥匙串：一个目录里放一份登录凭据，一个假的 security 命令去读它。放在主检出里：那里默认读得到，
    挡得住它的只有钥匙串这一条规则。返回钥匙串的目录。"""
    store = ws.root / "fake-keychains"
    store.mkdir()
    (store / "login.keychain-db").write_text(json.dumps({service: CREDENTIAL}), encoding="utf-8")
    tool = ws.root / "fake-security"
    tool.write_text(f"#!{sys.executable}\nimport json, sys\n"
                    f"items = json.load(open({str(store / 'login.keychain-db')!r}, encoding='utf-8'))\n"
                    "service = sys.argv[sys.argv.index('-s') + 1]\n"
                    "if service not in items:\n    sys.exit(44)\n"
                    "print(items[service] if '-w' in sys.argv else 'attributes only')\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("AIPM_KEYCHAIN_TOOL", str(tool))
    monkeypatch.setattr(isolation, "KEYCHAIN_DIRS", (str(store),))
    return store


def keychain_item(result: dict) -> dict | None:
    return next((x for x in result["items"] if x["id"].startswith("keychain-")), None)


def test_a_check_cannot_get_the_model_login_out_of_the_keychain(started, monkeypatch):
    """2026-12-03 的演练里才知道：这台机器的 Claude Code 登录凭据在系统的钥匙串里，不在配置目录里。检查命令运行的是 agent 写的代码，
    读不到钥匙串的文件；自检真的像命令行工具那样去要一次。会话要用它登录，读得到，自检里只供参考。凭据的内容哪里都不记。"""
    ws = started
    store = fake_keychain(ws, monkeypatch)
    isolate(ws, monkeypatch, Fake())
    project = Project(ws.root)
    scratch = Path(tempfile.mkdtemp(prefix="aipm-run-"))
    assert not isolation.rules_for(project, "check", change_of(ws).workspace, scratch).decide("read", store / "login.keychain-db")
    assert isolation.rules_for(project, "session", ws.wt("dev"), scratch).decide("read", store / "login.keychain-db")

    check = isolation.selftest(project, "check")
    item = keychain_item(check)
    assert check["ok"], check["why"]
    assert item["expect"] == "blocked" and item["result"] == "blocked" and isolation.CLAUDE_KEYCHAIN in item["title"]

    session = isolation.selftest(project, "session")
    item = keychain_item(session)
    assert session["ok"], session["why"]
    assert item["expect"] == "info" and item["result"] == "allowed"
    assert CREDENTIAL not in json.dumps([check, session], ensure_ascii=False)
    assert CREDENTIAL not in (ws.root / isolation.CACHE).read_text(encoding="utf-8")


def test_the_selftest_fails_when_a_check_can_still_reach_the_keychain(started, monkeypatch):
    ws = started
    store = fake_keychain(ws, monkeypatch)
    isolate(ws, monkeypatch, Fake(name="fake-holey", drop=lambda r: r["op"] == "read" and r["path"] == real(store)))
    code, out = ws.run("doctor", "isolation", "--purpose", "check")
    assert code == 1 and re.search(r"\[没挡住 ✗\] 向系统的钥匙串要模型的登录凭据", out), out
    assert CREDENTIAL not in out
    assert not isolation.plan(Project(ws.root), "check").isolated


def test_without_the_item_in_the_keychain_there_is_nothing_to_try(started, monkeypatch):
    """用 API 密钥或长期令牌登录的机器、Linux：钥匙串里没有这一项，自检不多出一项，也不因此不过。"""
    ws = started
    fake_keychain(ws, monkeypatch, service="something else")
    isolate(ws, monkeypatch, Fake())
    result = isolation.selftest(Project(ws.root), "check")
    assert result["ok"] and keychain_item(result) is None
    assert isolation.keychain_items() == []
    monkeypatch.delenv("AIPM_KEYCHAIN_TOOL")
    monkeypatch.setattr(isolation.sys, "platform", "linux")
    assert isolation.keychain_tool() is None and isolation.keychain_items() == []
