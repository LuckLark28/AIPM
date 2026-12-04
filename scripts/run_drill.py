#!/usr/bin/env python3
"""在一个真实的在线服务的代码仓（Pylons/waitress）上跑一次完整的循环：需求 → 方案 → 代码 → 测试 → 发布 →
线上事故 → 回滚 → 修复 → 重新上线，出一份带真实用时的报告（审查报告 G4、G5、G6、E6）。

机制和 run_scenario.py 是同一套（Scenario 类：扮演人审批、扮演定时任务、故障记分、报告；假 agent：照抄剧本里的产出），
换的只是剧本：scripts/drill_waitress.py（项目、需求、假 agent 的产出、项目级的发布脚本）。

    # 假 agent：各角色照抄预先写好的产出（真实的代码改动和真实的测试），几分钟跑完，不花钱
    .venv/bin/python scripts/run_drill.py --agents fake --dir "$TMPDIR/aipm-drill-1/waitress"

    # 带着远端和代码托管平台：远端是演练目录里的一个裸仓库，平台是 scripts/fake_forge.py（请求和评审存成 JSON）。
    # 人的批准全部在平台上做、经 aipm forge sync 回流（桥接密钥签名）；变更分支、状态分支、发布后的主干都推到远端
    .venv/bin/python scripts/run_drill.py --agents fake --remote --dir "$TMPDIR/aipm-drill-2/waitress"

    # 真实 agent：只给需求文字，各角色由真实的 Claude Code 会话完成。在普通终端里运行（不要在沙箱里）；
    # claude 不在 PATH 上时写它的完整路径
    .venv/bin/python scripts/run_drill.py --agents real --claude /path/to/claude --dir "$TMPDIR/aipm-drill-real/waitress"

    # 真实 agent，在操作系统级的隔离里（--isolated）：保留模板的 isolation.mode: required，按策略发布照样要求隔离。
    # 你的 Claude Code 设置里开着命令沙箱时再加 --replace-claude-sandbox（引擎隔离的会话里由引擎的隔离代替它）
    .venv/bin/python scripts/run_drill.py --agents real --isolated --replace-claude-sandbox --claude /path/to/claude \
        --dir "$TMPDIR/aipm-drill-isolated/waitress"

项目从 --source 指定的本地克隆复制（默认 $TMPDIR/practice/waitress，不改动它），或用 --repo-url 和 --ref 自己克隆。
“线上”是 127.0.0.1:--port 上的一个 waitress 进程，脚本结束时（成功、失败、被中断）一定停掉它。
假 agent 模式下脚本自己的进程用一个临时的 HOME（在演练目录里），不碰真正的 ~；真实 agent 模式下 claude 要用你的 HOME。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True  # 不往 AIPM 仓库里写 __pycache__（假 agent 也是这个脚本）
REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "src"), str(REPO / "scripts")]
import yaml  # noqa: E402
import drill_waitress as play  # noqa: E402
import fake_forge  # noqa: E402
import run_scenario  # noqa: E402
from run_scenario import BASE_TAG, Halt, Scenario, say  # noqa: E402
from run_real_change import agent_command  # noqa: E402

DEFAULT_SOURCE = Path(os.environ.get("TMPDIR", tempfile.gettempdir())) / "practice" / "waitress"
STATES = ["plan", "design", "architect", "develop", "deploy", "maintain"]


# --isolated：检查命令默认没有网络（本机回环也不行）。waitress 的测试要在 127.0.0.1 上绑定端口、自己连自己，
# 真实 agent 写的复现测试也可能起一个真实的连接，所以运行测试的三种检查命令放开网络。隔离不分本机和外面：
# 放开之后这三种命令里 agent 写的测试代码也能连外面（私钥、状态、别的工作区照样读不到）
ISOLATED_NETWORK = ("test", "test_report", "mutation")
ISOLATED = ("这次运行在操作系统级的隔离里（--isolated）：aipm.yaml 保留模板的 isolation.mode: required，检查命令和会话用不上隔离就不运行；"
            "按策略不经人确认发布照样要求隔离（auto_release.require_isolation: true）。"
            f"运行测试的检查命令（{'、'.join(ISOLATED_NETWORK)}）放开了网络：waitress 的测试要在本机绑定端口")


# 不靠钥匙串登录模型的环境变量（claude setup-token 的长期令牌、API 密钥）。演练所在的终端里设了哪个，就把它的名字列进
# agents.env 传给会话：macOS 上隔离里的会话刷新不了钥匙串里的登录凭据（docs/design/isolation.md“会话在隔离里起不来时”）
MODEL_LOGIN_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


def pass_login_env(text: str, names: list[str]) -> str:
    """aipm.yaml 的文本：把这些环境变量的名字列进 agents.env（不是 checks.env：检查命令运行的是 agent 写的代码，不给模型凭据）。"""
    out, count = re.subn(r"(列出 CLAUDE_CODE_OAUTH_TOKEN[^\n]*\n  env: )\[\]", lambda m: m.group(1) + json.dumps(names), text)
    if count != 1:
        raise SystemExit("aipm.yaml 里找不到预期的内容：agents.env 和它上面的说明。脚本需要更新。")
    return out


def isolated_config(text: str, replace_claude_sandbox: bool) -> str:
    """aipm.yaml 的文本：保留 isolation 一节（mode: required）和 auto_release.require_isolation: true，
    给运行测试的检查命令放开网络；人明确同意时（--replace-claude-sandbox）由引擎的隔离代替 Claude Code 的命令沙箱。"""
    pairs = [("  network: []\n", f"  network: [{', '.join(ISOLATED_NETWORK)}]   # 演练：waitress 的测试要在本机绑定端口\n")]
    if replace_claude_sandbox:
        pairs.append(("    replace_claude_sandbox: false\n", "    replace_claude_sandbox: true\n"))
    for kept in ("isolation:\n", "  mode: required\n", "  require_isolation: true\n", *[old for old, _ in pairs]):
        if text.count(kept) != 1:
            raise SystemExit(f"aipm.yaml 里找不到预期的内容：{kept!r}。脚本需要更新。")
    for old, new in pairs:
        text = text.replace(old, new)
    return text


def isolation_summary(sessions: list[dict], checks: list[dict], fix_via: str | None, fix_conditions: list[dict] | None) -> dict:
    """--isolated 的运行实际上隔离了没有：按引擎自己的记录数，不按配置推断。
    sessions：流转记录里的会话；checks：真的运行过的检查命令（.aipm/timings.jsonl）；fix_via：修复怎么确认发布的；
    fix_conditions：按策略确认时记下的条件。problems 不为空时演练不算通过。"""
    count = lambda rows: {"isolated": sum(1 for r in rows if r.get("isolation") == "isolated"),
                          "other": sorted({str(r.get("isolation")) for r in rows if r.get("isolation") != "isolated"}),
                          "total": len(rows)}
    s, c = count(sessions), count(checks)
    cond = next((x for x in fix_conditions or [] if x.get("id") == "isolated"), None)
    problems = []
    if s["total"] != s["isolated"]:
        problems.append(f"{s['total'] - s['isolated']} 个会话没有记为在隔离里运行（{'、'.join(s['other'])}）")
    if c["total"] != c["isolated"]:
        problems.append(f"{c['total'] - c['isolated']} 次检查命令没有记为在隔离里运行（{'、'.join(c['other'])}）")
    if not s["total"]:
        problems.append("没有一个会话的记录")
    if fix_via == "policy" and not (cond and cond.get("ok")):
        problems.append("修复是按策略确认发布的，但决定的记录里没有成立的 isolated 条件")
    return {"sessions": s, "checks": c, "fix_release_via": fix_via,
            "policy_isolated": None if cond is None else bool(cond.get("ok")), "problems": problems}


class Drill(Scenario):
    def __init__(self, args) -> None:
        super().__init__(args, play)
        self.live = self.root.parent / f"{self.root.name}-live"
        self.port = args.port
        self.env.update(DRILL_LIVE=str(self.live), DRILL_PORT=str(self.port), DRILL_PYTHON=sys.executable, PYTHONDONTWRITEBYTECODE="1")
        if self.fake:  # 脚本和它启动的一切都用演练目录里的 HOME，不碰真正的 ~（真实 agent 要用你的 HOME 登录）
            self.home = self.root.parent / "home"
            self.home.mkdir(parents=True, exist_ok=True)
            self.env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config"), XDG_CACHE_HOME=str(self.home / ".cache"))
        self.commands = play.test_commands(sys.executable, args.full_suite)
        self.source_state: dict | None = None
        self.setup_seconds: dict[str, float] = {}
        self.isolated = bool(getattr(args, "isolated", False))
        self.selftest: dict | None = None
        if self.isolated:
            self.isolation_note, self.isolation_result = ISOLATED, "on（isolation.mode: required，auto_release.require_isolation: true）"
        self.remote = bool(getattr(args, "remote", False))
        if self.remote:  # 远端是演练目录里的裸仓库，平台是假的（scripts/fake_forge.py）；都在演练目录里，结束后随它删
            self.bare = self.root.parent / f"{self.root.name}-remote.git"
            self.forge_dir = self.root.parent / f"{self.root.name}-forge"
            self.env.update(FAKE_FORGE_DIR=str(self.forge_dir), FAKE_FORGE_REMOTE=str(self.bare), FORGE_TOKEN="drill-forge-token")
            self.forge_account = f"{self.by}-gh"
            self.forge_approvals = 0

    # ---------- 准备项目：复制一个真实的仓库，接上 aipm ----------

    def obtain(self) -> str:
        """把项目放到 self.root：从本地克隆复制（不改动它），或从远端克隆。返回项目的提交。"""
        clock = time.time()
        if self.args.repo_url:
            r = subprocess.run(["git", "clone", "-q", "--no-tags", self.args.repo_url, str(self.root)], env=self.env,
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise Halt(f"克隆 {self.args.repo_url} 失败：{(r.stderr or r.stdout).strip()[-400:]}")
            ref = self.args.ref or "HEAD"
            if self.args.ref and self.sh("git", "cat-file", "-e", f"{ref}^{{commit}}", check=False).returncode != 0:
                r = self.sh("git", "fetch", "-q", "origin", ref, check=False)
                if r.returncode != 0:
                    raise Halt(f"取不到提交 {ref}：{(r.stderr or r.stdout).strip()[-300:]}")
                ref = "FETCH_HEAD"
        else:
            source = Path(self.args.source).resolve()
            if not (source / ".git").exists():
                raise Halt(f"{source} 不是一个 git 仓库。用 --source 指定本地克隆，或用 --repo-url 自己克隆")
            self.source_state = self.snapshot(source)
            # --no-hardlinks：对象文件也复制，演练里的任何操作都碰不到原克隆
            r = subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(source), str(self.root)], env=self.env,
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise Halt(f"从 {source} 复制失败：{(r.stderr or r.stdout).strip()[-400:]}")
            ref = self.args.ref or "HEAD"
        commit = self.git("rev-parse", f"{ref}^{{commit}}")
        base = self.args.base_branch
        self.git("checkout", "-q", "-B", base, commit)
        self.git("remote", "remove", "origin")  # 演练不往任何真实的远端推送：连原来的远端都不留
        if self.remote:  # 演练自己的远端：一个裸仓库。从项目克隆（项目可能是浅克隆，往一个空的裸仓库推会被拒绝）
            r = subprocess.run(["git", "clone", "-q", "--bare", "--no-hardlinks", str(self.root), str(self.bare)], env=self.env,
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise Halt(f"建立演练用的远端失败：{(r.stderr or r.stdout).strip()[-300:]}")
            subprocess.run(["git", "-C", str(self.bare), "remote", "remove", "origin"], env=self.env, capture_output=True)
            self.git("remote", "add", "origin", str(self.bare))
        self.setup_seconds["复制或克隆仓库"] = round(time.time() - clock, 2)
        return commit

    def snapshot(self, source: Path) -> dict:
        """原克隆的状态：之后核对演练没有改动它。"""
        run = lambda *a: subprocess.run(["git", "-C", str(source), *a], capture_output=True, text=True).stdout
        return {"head": run("rev-parse", "HEAD").strip(), "status": run("status", "--porcelain", "--ignored"),
                "refs": run("for-each-ref", "--format=%(refname) %(objectname)")}

    def setup(self) -> None:
        if self.root.exists() and any(self.root.iterdir()):
            raise SystemExit(f"{self.root} 不是空目录。换一个 --dir，或删掉它。")
        self.root.parent.mkdir(parents=True, exist_ok=True)
        if not play.port_free(self.port):
            raise SystemExit(f"端口 {self.port} 已被占用。换一个 --port")
        self.bin.mkdir(parents=True, exist_ok=True)
        wrapper = self.bin / "aipm"
        engine = Path(self.args.engine).resolve() if self.args.engine else REPO  # --engine：用另一份引擎（例如改动之前的）对比
        wrapper.write_text(f'#!/bin/sh\nPYTHONPATH="{engine / "src"}" exec "{sys.executable}" -B -m aipm "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        commit = self.obtain()
        # 人的操作要签名：临时生成一把密钥，登记成审批人，只放在演练目录里（agent 会话拿不到：环境变量不传，路径读不到）
        key = self.bin / "approver-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "drill-approver", "-f", str(key)], check=True,
                       env=self.env)
        self.env["AIPM_SIGNING_KEY"] = str(key)
        approver = " ".join(Path(f"{key}.pub").read_text(encoding="utf-8").split()[:2])
        self.git("config", "user.name", "aipm-drill")
        self.git("config", "user.email", "aipm-drill@example.invalid")
        clock = time.time()
        init = self.aipm("init")
        self.setup_seconds["aipm init（含建立状态分支）"] = round(time.time() - clock, 2)
        self.note(f"aipm init：{init.stdout.strip()}")
        self.configure(approver)
        for rel, body in {**play.ops_files(self.args.full_suite), "CLAUDE.md": play.claude_md(self.commands)}.items():
            path = self.root / rel
            if path.exists() and rel == "CLAUDE.md":
                raise Halt("仓库里已经有 CLAUDE.md：剧本要和它合并，不能覆盖")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "接入 aipm：流程配置、项目级的发布脚本和线上服务的配置")
        self.git("tag", BASE_TAG)
        if self.remote:  # 人把接入的提交推到远端（之后的推送都由引擎做）
            self.git("push", "-q", "origin", self.base)
        self.test_command = self.commands["plain"]
        if self.isolated:
            self.doctor()
        # 线上先跑着接入时的版本（还没有这个功能）：人在接入之前就在运行的服务
        start = self.sh("sh", "-c", f'. ./{play.RELEASE_DIR}/common.sh && start_server "$(git rev-parse HEAD)"', check=False)
        if start.returncode != 0:
            raise Halt(f"线上服务起不来：{(start.stdout + start.stderr).strip()[-400:]}")
        ok, detail = play.probe(self.port)
        self.note(f"项目已建好：waitress {commit[:10]}（来源 {self.args.repo_url or self.args.source}），线上 127.0.0.1:{self.port} {detail}")
        if not ok:
            raise Halt(f"线上服务起来了但不可用：{detail}")

    def doctor(self) -> None:
        """--isolated：扮演人运行一次 aipm doctor isolation（它总是重新测）。没通过就停在这里，不白白启动会话。"""
        clock = time.time()
        r = self.aipm("doctor", "isolation", "--json", check=False)
        self.setup_seconds["aipm doctor isolation（隔离的自检）"] = round(time.time() - clock, 2)
        try:
            data = json.loads(r.stdout)
        except ValueError:
            raise Halt(f"aipm doctor isolation 没有给出结果：{(r.stdout + r.stderr).strip()[-600:]}")
        from aipm import isolation  # 只用它把结果排成给人看的样子
        shown = "\n".join([isolation.report(x) for x in data.get("results") or []] + list(data.get("claude_sandbox") or []))
        self.selftest = {"ok": bool(data.get("ok")),
                         "items": sum(len(x.get("items") or []) for x in data.get("results") or []),
                         "failed": [i["title"] for x in data.get("results") or [] for i in x.get("items") or [] if not i.get("ok")],
                         "mechanisms": sorted({str(x.get("mechanism")) for x in data.get("results") or []})}
        if not data.get("ok"):
            hint = "" if getattr(self.args, "replace_claude_sandbox", False) else \
                "\n如果原因是你的 Claude Code 设置里开着命令沙箱：加 --replace-claude-sandbox 再运行（由你决定）。"
            raise Halt(f"隔离的自检没通过，演练不启动任何会话：\n{shown}{hint}")
        self.note(f"隔离的自检通过：{self.selftest['items']} 项，机制 {'、'.join(self.selftest['mechanisms'])}")

    def configure(self, approver: str) -> None:
        """项目自己的配置：测试命令、各角色能写的路径、发布和回滚、健康探测、审批人。差异都在这里，不在引擎里。"""
        command = f"{sys.executable} {Path(run_scenario.__file__).with_name('run_drill.py')} --fake-agent"
        if not self.fake:
            command = agent_command(self.args.claude, self.args.budget)
        config = self.root / "aipm.yaml"
        text = config.read_text(encoding="utf-8")
        reasons = ("  # 这台机器不能绑定 unix 域套接字：tests/test_functional.py 会卡住，test_server.py 的 TestUnixWSGIServer 报 PermissionError。\n"
                   "  # 这是运行环境的限制，不是项目的问题，所以 test 排除了它们（--ignore、--deselect）；能绑定的机器上去掉排除。\n"
                   "  # pyproject.toml 的 addopts 带 --cov（没装 pytest-cov），用 -o addopts= 盖掉；导入路径用 -o pythonpath=src\n")
        checks = play.check_config(sys.executable)  # 项目级的变异检查（C3）和可配置的检查（C7），脚本在 ops/ 下
        pairs = [
            ('  test: ""', reasons + f"  test: {json.dumps(self.commands['test'])}"),
            ('  mutation: ""', f"  mutation: {json.dumps(checks['mutation'])}"),
            ("quality_gates: []", "quality_gates:\n" + "".join(f"  - {json.dumps(g, ensure_ascii=False)}\n" for g in checks["quality_gates"])),
            ('  test_report: ""', f"  test_report: {json.dumps(self.commands['test_report'])}"),
            ('command: ""\n  max_minutes: 30', f"command: {json.dumps(command)}\n  max_minutes: {self.args.minutes}"),
            ('  unit_tests: ["tests/unit/**", "tests/integration/**"]', '  unit_tests: ["tests/**"]'),
            ('  e2e_tests: ["tests/e2e/**"]', '  e2e_tests: []'),
            ('  release_scripts: ["scripts/release/**"]   # 发布、检查、回滚脚本', '  release_scripts: ["ops/**"]   # 发布、检查、回滚脚本和线上服务的配置'),
            ("  skip: []                       # 可选 api、schema、ui", "  skip: [api, schema, ui]       # waitress 没有接口契约、数据库和页面清单"),
            ("  max_cost_usd_per_change: 20", f"  max_cost_usd_per_change: {self.args.max_cost}"),
            ('    command: ""                  # 退出码 0 表示可用', f'    command: "sh {play.RELEASE_DIR}/health.sh"   # 退出码 0 表示可用'),
            ('    write: ["changes/*/deploy-plan.yaml", "@release_scripts"]', '    write: ["changes/*/deploy-plan.yaml"]'),
            ('  - "@ai_config"\n', '  - "@ai_config"\n  - "@release_scripts"\n'),
            ("  approvers: []", f'  approvers:\n    - name: {self.by}\n      key: "{approver}"\n      can: [all]'),
            # 会话里运行测试只放行项目的快速检查（ops/quick_test.py），不放行任意的 pytest 调用：全部测试由引擎在合并之后运行
            ('  quick_check: ""', f"  quick_check: {json.dumps(self.commands['quick'])}"),
        ]
        if self.args.no_reuse:
            pairs.append(("  reuse: true", "  reuse: false"))
        if self.remote:
            bridge = self.bin / "bridge-key"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "drill-bridge", "-f", str(bridge)], check=True, env=self.env)
            self.env["AIPM_BRIDGE_KEY"] = str(bridge)
            bridge_pub = " ".join(Path(f"{bridge}.pub").read_text(encoding="utf-8").split()[:2])
            forge = f"{sys.executable} {REPO / 'scripts' / 'fake_forge.py'}"
            pairs = [(a, b) for a, b in pairs if a != "  approvers: []"] + [
                ('  remote: ""', "  remote: origin"),
                ('remote:\n  name: ""', "remote:\n  name: origin"),
                ('  open: ""', f"  open: {json.dumps(forge + ' open')}"),
                ('  update: ""', f"  update: {json.dumps(forge + ' update')}"),
                ('  reviews: ""', f"  reviews: {json.dumps(forge + ' reviews')}"),
                ("  secret_env: []", "  secret_env: [FORGE_TOKEN]"),
                ("  approvers: []", f'  approvers:\n    - name: {self.by}\n      key: "{approver}"\n      can: [all]\n'
                                    f'      forge: {self.forge_account}\n    - name: drill-bridge\n      key: "{bridge_pub}"\n      can: [bridge]'),
            ]
        for old, new in pairs:
            if old not in text:
                raise SystemExit(f"aipm.yaml 里找不到预期的内容：{old!r}。脚本需要更新。")
            text = text.replace(old, new)
        login = [] if self.fake else [n for n in MODEL_LOGIN_ENV if self.env.get(n)]
        if login:  # 只写名字，值留在环境里
            text = pass_login_env(text, login)
            self.note(f"会话用环境变量 {'、'.join(login)} 登录模型（名字已列进 agents.env；检查命令拿不到它）")
        if self.isolated:  # 保留模板的隔离配置，按策略发布照样要求隔离
            text = isolated_config(text, bool(getattr(self.args, "replace_claude_sandbox", False)))
        else:  # 不在隔离里运行，明确写明（run_scenario.UNISOLATED）
            text = run_scenario.without_isolation(text)
        config.write_text(text, encoding="utf-8")
        run_scenario.say(f"注意：{self.isolation_note}")

    # ---------- 带着远端和平台：人在平台上批准 ----------

    def sign_off(self, cid: str, stage: str) -> None:
        """--remote：人不在本机签名，在平台上批准请求；aipm forge sync（扮演 CI 的桥接作业）读到评审、核对、用桥接密钥记下。"""
        if not self.remote:
            return super().sign_off(cid, stage)
        r = self.aipm("forge", "sync", "--change", cid, "--json", check=False)  # 为这个阶段开或更新请求
        record = json.loads((self.root / ".aipm" / "state" / "forge" / f"{cid}.json").read_text(encoding="utf-8")) \
            if (self.root / ".aipm" / "state" / "forge" / f"{cid}.json").is_file() else {}
        if not record.get("request") or (record.get("asked") or {}).get("stage") != stage:
            raise Halt(f"{cid} 的 {stage} 阶段没有开出请求：{(r.stdout + r.stderr).strip()[-400:]}")
        head = self.git("rev-parse", "HEAD", cwd=self.work(cid))
        review = fake_forge.review(self.forge_dir, record["request"]["id"], self.forge_account, "approved", commit=head)
        r = self.aipm("forge", "sync", "--change", cid, "--json", check=False)
        st = self.status(cid)
        if (st["stage"], st["state"]) == (stage, "awaiting_approval"):
            raise Halt(f"{cid} 在平台上的批准（评审 {review}）没有被记下：{(r.stdout + r.stderr).strip()[-500:]}")
        self.forge_approvals += 1
        self.human("approval", f"在平台上批准 {cid} 的 {stage} 阶段（请求 {record['request']['id']}，评审 {review}，经 aipm forge sync 回流）")

    def remote_result(self) -> dict:
        """带着远端时：人的批准都是从平台回流的吗；远端的主干、状态分支和本地一致吗。"""
        if not self.remote:
            return {}
        human, forged = [], []
        for path in sorted((self.root / ".aipm" / "state" / "changes").glob("CHG-*/status.yaml")):
            for a in yaml.safe_load(path.read_text(encoding="utf-8")).get("approvals") or []:
                if a["decision"] == "approved" and a.get("via") not in ("policy", "engine", "cr"):
                    (forged if a.get("via") == "forge" else human).append(f"{path.parent.name} {a['stage']} {a['artifact']}")
        bare = lambda ref: subprocess.run(["git", "-C", str(self.bare), "rev-parse", "--verify", "--quiet", ref], capture_output=True,
                                          text=True).stdout.strip()
        local_trunk = self.git("rev-parse", self.base)
        local_state = self.git("rev-parse", "HEAD", cwd=self.root / ".aipm" / "state")
        branches = subprocess.run(["git", "-C", str(self.bare), "for-each-ref", "--format=%(refname:short)", "refs/heads/chg/"],
                                  capture_output=True, text=True).stdout.split()
        return {"approvals_via_forge": len(forged), "approvals_signed_locally": human, "forge_rounds": self.forge_approvals,
                "trunk_pushed": bare(f"refs/heads/{self.base}") == local_trunk, "state_pushed": bare("refs/heads/aipm-state") == local_state,
                "change_branches_on_remote": branches, "requests": len(fake_forge.requests(self.forge_dir))}

    # ---------- --isolated：实际上隔离了没有 ----------

    def isolation_check(self) -> dict:
        """按引擎自己的记录数：每个会话、每次真的运行的检查命令是不是在隔离里；修复按策略发布时 isolated 条件成立没有。"""
        if not self.isolated:
            return {}
        path = self.root / ".aipm" / "state" / "agents" / "events.jsonl"
        events = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()] if path.is_file() else []
        sessions = [e for e in events if e.get("type") == "session"]
        checks = [r for r in self.timings() if r["kind"] == "check" and not r["reused"]]
        via, conditions = (self.drill or {}).get("fix_release_via"), None
        fix = (self.drill or {}).get("fix")
        if fix:
            for a in self.status(fix).get("approvals") or []:
                if a.get("via") == "policy":
                    conditions = (a.get("policy") or {}).get("conditions")
        return {**isolation_summary(sessions, checks, via, conditions), "selftest": self.selftest}

    # ---------- 报告：真实的用时 ----------

    def timings(self) -> list[dict]:
        path = self.root / ".aipm" / "timings.jsonl"
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()] if path.is_file() else []

    def stage_times(self) -> list[tuple[str, str, float]]:
        """每个变更在每个阶段待了多久（流转记录里的 transition），按进入的顺序。"""
        events = [json.loads(l) for l in (self.root / ".aipm" / "state" / "agents" / "events.jsonl").read_text(encoding="utf-8").splitlines()
                  if l.strip()]
        when = lambda e: datetime.strptime(e["at"], "%Y-%m-%dT%H:%M:%SZ").timestamp()
        out, entered = [], {}
        for e in events:
            if e.get("type") == "created" and e.get("change"):
                entered[e["change"]] = (e["to"]["stage"], when(e))
            elif e.get("type") == "transition" and e.get("change") and e["from"]["stage"] != e["to"]["stage"]:
                stage, since = entered.get(e["change"], (e["from"]["stage"], when(e)))
                out.append((e["change"], stage, when(e) - since))
                entered[e["change"]] = (e["to"]["stage"], when(e))
        return out

    def extra_report(self) -> list[str]:
        rows = self.timings()
        gates = [r for r in rows if r["kind"] == "gate"]
        checks = [r for r in rows if r["kind"] == "check"]
        exports = [r for r in rows if r["kind"] == "export"]
        secs = lambda v: f"{v:.1f} 秒"
        lines = ["", "## 用时（真实时间）", "", f"- 复用检查结果：{'关（--no-reuse）' if self.args.no_reuse else '开（checks.reuse）'}；"
                 f"测试命令：{'完整（--full-suite）' if self.args.full_suite else '排除了这台机器上起不来的 unix 套接字测试'}",
                 *[f"- 接入：{k} {secs(v)}" for k, v in self.setup_seconds.items()]]
        if self.drill:
            d = self.drill
            lines += [f"- 从判定事故到回滚完成：{d.get('seconds_to_roll_back')} 秒；到确认恢复：{d.get('seconds_to_recover')} 秒；"
                      f"从判定事故到修复上线：{d.get('seconds_to_fix')} 秒"]
        lines += ["", "### 每个阶段", "", "| 变更 | 阶段 | 用时 |", "|---|---|---|"]
        lines += [f"| {c} | {s} | {secs(t)} |" for c, s, t in self.stage_times()]
        lines += ["", "### 闸门（每个闸门所有运行的汇总；逐次的明细在 .aipm/drill-timings.json）", "",
                  "| 闸门 | 运行次数 | 其中结果复用的 | 总用时 | 最长一次 | 失败次数 |", "|---|---|---|---|---|---|"]
        by = defaultdict(list)
        for g in gates:
            by[g["gate"]].append(g)
        order = ["G0", "G1", "G3", "G2", "P1", "P2", "P3", "D1", "D2", "D3", "D4", "A1", "A2", "A3", "A4", "A5", "A6",
                 "V1", "V3", "V4", "V5", "V6", "V2", "V7", "V8", "V9", "Q1", "Q2", "V10", "R5", "R2", "R3", "R4", "R1"]
        for gid in sorted(by, key=lambda x: order.index(x) if x in order else 99):
            items = by[gid]
            lines.append(f"| {gid} | {len(items)} | {sum(1 for x in items if x['reused'])} | {secs(sum(x['seconds'] for x in items))} | "
                         f"{secs(max(x['seconds'] for x in items))} | {sum(1 for x in items if x['status'] == 'fail')} |")
        lines += ["", "### 检查命令（经 checks.run）和导出", "",
                  "| 命令 | 在哪里 | 真的运行 | 复用 | 真的运行的总用时 | 平均 |", "|---|---|---|---|---|---|"]
        kinds = defaultdict(list)
        for c in checks:
            kinds[(c["check"], c.get("where") or "")].append(c)
        for (kind, where), items in sorted(kinds.items()):
            real = [x for x in items if not x["reused"]]
            total = sum(x["seconds"] for x in real)
            lines.append(f"| {kind} | {where} | {len(real)} | {len(items) - len(real)} | {secs(total)} | {secs(total / len(real)) if real else '—'} |")
        lines.append(f"| 合计 | | {sum(1 for c in checks if not c['reused'])} | {sum(1 for c in checks if c['reused'])} | "
                     f"{secs(sum(c['seconds'] for c in checks if not c['reused']))} | |")
        lines += ["", "| 导出 | 次数 | 文件 | 总用时 |", "|---|---|---|---|"]
        for purpose in sorted({e.get("purpose") or "" for e in exports}):
            items = [e for e in exports if (e.get("purpose") or "") == purpose]
            lines.append(f"| {purpose} | {len(items)} | {items[0]['files']} | {secs(sum(e['seconds'] for e in items))} |")
        lines += [f"| 参照：改之前的做法（git archive 整个导出一份），量一次 | 1 | 全部 | {secs(self.archive_seconds())} |"]
        if self.isolated:
            i = self.isolation_check()
            test = i.get("selftest") or {}
            policy = {None: "决定的记录里没有这个条件", True: "成立", False: "不成立"}[i["policy_isolated"]]
            lines += ["", "## 隔离（--isolated）", "",
                      f"- 自检（aipm doctor isolation，接入时由脚本扮演人运行）：{'通过' if test.get('ok') else '没通过或没有运行'}，"
                      f"{test.get('items', 0)} 项，机制 {'、'.join(test.get('mechanisms') or []) or '—'}",
                      f"- 会话：{i['sessions']['total']} 个，记为在隔离里运行的 {i['sessions']['isolated']} 个",
                      f"- 检查命令（真的运行的）：{i['checks']['total']} 次，记为在隔离里运行的 {i['checks']['isolated']} 次",
                      f"- 修复的发布：{ {'policy': '按策略确认', 'human': '人确认'}.get(i['fix_release_via'] or '', '没有发布') }；"
                      f"策略的 isolated 条件：{policy}",
                      "- 核对：" + ("；".join(i["problems"]) if i["problems"] else "会话和检查命令都在隔离里，没有发现问题")]
        if self.remote:
            r = self.remote_result()
            lines += ["", "## 远端和代码托管平台（--remote）", "",
                      f"- 人的批准：经平台回流 {r['approvals_via_forge']} 条记录（{r['forge_rounds']} 次在平台上批准），本机签名的 "
                      f"{len(r['approvals_signed_locally'])} 条" + (f"：{'、'.join(r['approvals_signed_locally'])}" if r["approvals_signed_locally"] else ""),
                      f"- 平台上的请求：{r['requests']} 个；远端的变更分支：{'、'.join(r['change_branches_on_remote']) or '没有'}",
                      f"- 远端的主干和本地一致：{'是' if r['trunk_pushed'] else '否'}；远端的状态分支和本地一致：{'是' if r['state_pushed'] else '否'}"]
        (self.root / ".aipm" / "drill-timings.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        return lines

    def archive_seconds(self) -> float:
        with tempfile.TemporaryDirectory(dir=self.root.parent) as tmp:
            clock = time.time()
            subprocess.run(f"git archive HEAD | tar -x -C {tmp}", shell=True, cwd=self.root, env=self.env, check=False)
            return time.time() - clock

    def extra_result(self) -> dict:
        rows = self.timings()
        checks = [r for r in rows if r["kind"] == "check"]
        return {"remote": self.remote_result(), "isolation_check": self.isolation_check(), "timings": {"gate_runs": sum(1 for r in rows if r["kind"] == "gate"),
                            "check_runs": sum(1 for c in checks if not c["reused"]), "check_reused": sum(1 for c in checks if c["reused"]),
                            "check_seconds": round(sum(c["seconds"] for c in checks if not c["reused"]), 1),
                            "export_seconds": round(sum(r["seconds"] for r in rows if r["kind"] == "export"), 2),
                            "stages": [list(x) for x in self.stage_times()]}}

    # ---------- 收尾：不留东西 ----------

    def cleanup(self) -> list[str]:
        notes = play.stop_live(self.live, self.port)
        if self.source_state is not None:
            now = self.snapshot(Path(self.args.source).resolve())
            notes.append("原克隆：" + ("没有改动（HEAD、引用、工作区状态都和开始时一样）" if now == self.source_state else
                                     f"和开始时不一样：{ {k: (self.source_state[k][:60], now[k][:60]) for k in now if now[k] != self.source_state[k]} }"))
        return notes


def main() -> int:
    if "--fake-agent" in sys.argv[1:]:
        return run_scenario.fake_agent(play)
    parser = argparse.ArgumentParser(description="在真实的开源仓库（Pylons/waitress）上跑一次完整的循环，出一份带用时的报告")
    parser.add_argument("--agents", choices=["fake", "real"], default="fake", help="fake：照抄剧本里的产出（默认）；real：真实的 agent 会话")
    parser.add_argument("--claude", help="claude 命令的完整路径（--agents real 时用）")
    parser.add_argument("--source", default=str(DEFAULT_SOURCE), help=f"本地克隆，从它复制（不改动它）。默认 {DEFAULT_SOURCE}")
    parser.add_argument("--repo-url", help=f"不用本地克隆，从这里克隆，例如 {play.SOURCE_URL}")
    parser.add_argument("--ref", help=f"用哪个提交。--repo-url 时默认 {play.SOURCE_REF[:12]}；--source 时默认它的 HEAD")
    parser.add_argument("--base-branch", default="main", help="主干分支的名字（演练把它建在所选的提交上），默认 main")
    parser.add_argument("--dir", help="项目建在哪里（要在 $TMPDIR 下）；默认在临时目录里新建")
    parser.add_argument("--port", type=int, default=18750, help="线上服务的端口（127.0.0.1），默认 18750")
    parser.add_argument("--engine", help="用这个目录里的引擎（它的 src/、templates/），默认是这个仓库的。用来和改动之前的引擎对比")
    parser.add_argument("--no-reuse", action="store_true", help="关掉检查结果的复用（checks.reuse: false），用来对比用时")
    parser.add_argument("--full-suite", action="store_true", help="不排除 unix 套接字的测试（能绑定 unix 套接字的机器上用）")
    parser.add_argument("--budget", default="2.00", help="真实 agent：每次会话的费用上限（美元）")
    parser.add_argument("--minutes", type=int, default=20, help="真实 agent：每次会话的时限（分钟）")
    parser.add_argument("--max-rounds", type=int, default=30, help="每个变更最多推进多少轮")
    parser.add_argument("--max-cost", default="15", help="真实 agent：一个变更的费用上限（美元）")
    parser.add_argument("--approver", default="drill-approver", help="审批记录里的名字（不用你的用户名）")
    parser.add_argument("--answers", help="人对待定问题的统一答复（文件，每行一条）；不给时用剧本里写好的决定")
    parser.add_argument("--ask", action="store_true", help="遇到待定问题时停下来让你亲自回答")
    parser.add_argument("--expect", help="JSON 文件：{故障: 结论}，与结果不一致时以非零退出")
    parser.add_argument("--remote", action="store_true",
                        help="带着远端（演练目录里的裸仓库）和假的代码托管平台跑：人的批准全部在平台上做、经 aipm forge sync 回流")
    parser.add_argument("--isolated", action="store_true",
                        help="真实 agent：在操作系统级的隔离里运行（保留模板的 isolation.mode: required，按策略发布照样要求隔离）。"
                             "接入时先运行 aipm doctor isolation，没通过就停下")
    parser.add_argument("--replace-claude-sandbox", action="store_true",
                        help="和 --isolated 一起用：你的 Claude Code 设置里开着命令沙箱（sandbox.enabled）时加上，引擎隔离的会话里关掉它，"
                             "由引擎的隔离代替（写进演练项目的 isolation.session.replace_claude_sandbox）。不加时自检不过、演练停下并说明原因")
    args = parser.parse_args()
    if args.isolated and args.agents != "real":
        print("--isolated 只用于 --agents real：假 agent 用主检出 .aipm/ 下的标记文件扮演场景，隔离里读不到。", file=sys.stderr)
        return 2
    if args.replace_claude_sandbox and not args.isolated:
        print("--replace-claude-sandbox 要和 --isolated 一起用：不开隔离时引擎不动你的 Claude Code 命令沙箱。", file=sys.stderr)
        return 2
    if args.repo_url and not args.ref:
        args.ref = play.SOURCE_REF
    if args.agents == "real":
        if not args.claude or not Path(args.claude).is_file():
            print("找不到 claude 命令。用 --claude 指定它的完整路径。", file=sys.stderr)
            return 2
        args.claude = str(Path(args.claude).resolve())
    args.fake_first, args.upto = 0, len(play.CHANGES)

    def interrupted(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)

    run = Drill(args)
    say(f"项目目录：{run.root}\n线上：127.0.0.1:{run.port}（{run.live}）\n模式：{args.agents}\n")
    stopped, result = None, None
    try:
        try:
            run.setup()
        except Halt as e:
            stopped = f"准备项目时停下：{e}"
            say(stopped)
            return 1
        try:
            for spec in play.CHANGES:
                stopped = run.run_change(spec)
                if stopped:
                    break
        except (KeyboardInterrupt, EOFError):
            stopped = "被中断"
        result = run.report(stopped, len(play.CHANGES))
    except KeyboardInterrupt:
        stopped = "被中断"
    finally:
        for line in run.cleanup():
            say(f"收尾：{line}")
        say(f"注意：{run.isolation_note}")
    isolation_problems = ((result or {}).get("isolation_check") or {}).get("problems") or []
    for problem in isolation_problems:  # --isolated：有一个会话或一次检查没在隔离里，这次运行就不能当作“隔离下走通”
        say(f"隔离的核对没过：{problem}")
    remote_problems = []
    if args.remote and result is not None:  # 人的批准要全部从平台回流，远端要和本地一致
        r = result.get("remote") or {}
        remote_problems = ([f"有本机签名的批准：{r['approvals_signed_locally']}"] if r.get("approvals_signed_locally") else []) + \
            (["远端的主干和本地不一致"] if not r.get("trunk_pushed") else []) + (["远端的状态分支和本地不一致"] if not r.get("state_pushed") else []) + \
            (["没有一条批准是从平台回流的"] if not r.get("approvals_via_forge") else [])
        for problem in remote_problems:
            say(f"远端演练的核对没过：{problem}")
    if args.expect and result is not None:
        expected = json.loads(Path(args.expect).read_text(encoding="utf-8"))
        diff = {k: (v, result["faults"].get(k)) for k, v in expected.items() if result["faults"].get(k) != v}
        for key, (want, got) in diff.items():
            say(f"与预期不一致：{key} 预期 {want}，实际 {got}")
        return 1 if diff or stopped or result["record_problems"] or remote_problems or isolation_problems else 0
    return 0 if result and not stopped and not remote_problems and not isolation_problems \
        and all(v == "ok" for v in result["faults"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
