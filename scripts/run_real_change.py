#!/usr/bin/env python3
"""用真实的 agent 让一个小变更从 design 一路走到发布确认。

这是对整套流程和十个角色提示词的第一次真实检验。脚本做的事：

1. 在一个新目录里建一个很小的真实项目（一个 Python 包和它的测试），配好 aipm、hook 和启动 agent 的命令。
2. 以“提需求的人”的身份写好 intent（给 textkit 加一个 slugify 函数），提交并走到 design 阶段。
3. 反复运行 aipm dispatch，让 designer、architect、reviewer、dev、test、releaser 依次或并行工作。
   reviewer 在 design、architect、develop 三个出口各做一次独立审查（spec 对照 intent、方案对照 spec、代码对照 spec），
   由引擎自己请求；develop 按追溯链里的工作单元（不写就是每个角色一个单元）开工作区，每个会话最多
   agents.max_tasks_per_session 个任务。变异检查（commands.mutation）和两项可配置的检查（构建、依赖）和示例场景一样，
   脚本写在项目的 scripts/ 里（角色写不到）。
4. 每到需要人审批的地方停下来，把要审的内容显示出来，等你输入 y 或 n。
5. 变更卡住、被暂停或走完时结束，并写一份过程报告。

用法（在普通终端里运行，不要在沙箱里）。--claude 写 claude 可执行文件的完整路径：有的机器上 claude 不在 PATH 上
（例如只装了桌面应用，用的是应用自带的那一个），不要写成从 PATH 里找的写法：

    .venv/bin/python scripts/run_real_change.py --claude <claude 的完整路径>

脚本不会执行 agent 写的发布脚本，走到“发布已确认”就停。项目目录会保留，路径在输出里。
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "src")]
import yaml  # noqa: E402
from aipm.release import script_path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scenario_data  # noqa: E402  变异检查、可配置的检查的脚本和配置，和示例场景同一份

CHG = "CHG-0001"
STATE = Path(".aipm") / "state"  # 引擎状态：状态分支的工作区，引擎自己提交，不在主检出的改动里
WORK = Path(".aipm") / "worktrees" / CHG / "change"  # 变更的工作区：文档、代码和提交都在这里，主检出一直停在主干上
DIFF_LINES = 200  # 审批时最多显示多少行未提交的改动
# 各角色在 Bash 里还能运行的命令，写进 aipm.yaml 的 agents.bash，和生产项目一样由引擎的守卫判定。
# releaser 能自己测试写好的脚本；不放开发布和回滚脚本，避免在会话里直接动主干。
# 这只防误操作，不是安全边界：脚本和测试的内容是角色自己写的，它们运行时做什么守卫管不到
ROLE_COMMANDS = {"dev": [f"{sys.executable} -m pytest", "python3 -m pytest", "python -m pytest"],
                 "test": [f"{sys.executable} -m pytest", "python3 -m pytest", "python -m pytest"],
                 "releaser": ["bash -n scripts/release/*", "bash scripts/release/rehearse*", "bash scripts/release/verify*"]}
QUOTA = {"five_hour": "5 小时额度", "seven_day": "7 天额度", "seven_day_overage_included": "7 天额度（按模型）"}

INTENT = """
# Intent：给 textkit 加一个生成 URL 片段的函数

## 1. 解决谁的问题

使用 textkit 的开发者需要把文章标题变成可以放进 URL 的片段。现在每个人自己写，结果不一致：有人保留大写，有人留下连续的连字符。

## 2. 核心价值

一个行为明确的 `slugify` 函数，所有调用方得到相同的结果。

## 3. 最小场景

1. 开发者调用 `textkit.slugify("Hello, World!")`
2. 得到 `hello-world`
3. 把它拼进 URL

## 4. 成功标准

### SC-1 行为明确且一致

- 表述：slugify 对同一输入总是给出同一结果，规则在文档字符串里写清楚
- 是否可度量：否
- 原因：这是一个库函数，没有线上指标，以规则是否写清、测试是否覆盖来判断
- 评估人：textkit 的维护者
- 评估时间：合并后一周内

## 5. 不做什么

- 不处理非 ASCII 字符的音译（例如把中文转成拼音）
- 不改动已有的 `word_count`

## 6. AI 做的假设

| # | 假设 | 如果不成立会影响什么 |
|---|---|---|
| 1 | 结果只包含小写字母、数字和连字符 | 需要重新定义允许的字符 |

## 7. 待定问题

- [x] 空字符串怎么处理？返回空字符串
"""
SUCCESS = [{"id": "SC-1", "statement": "slugify 对同一输入总是给出同一结果，规则写清楚", "measurable": False,
            "reason": "库函数，没有线上指标，以规则是否写清、测试是否覆盖来判断",
            "evaluation": {"by": "textkit 的维护者", "when": "合并后一周内"}}]


def say(text: str = "") -> None:
    print(text, flush=True)


TOOLS = ("Bash", "Read", "Edit", "Write", "Glob", "Grep")


def agent_command(claude: str, budget: str) -> str:
    """启动一个真实 agent 会话的命令（填进 aipm.yaml 的 agents.command）。run_scenario.py 也用它。

    和生产项目的模板一样：hook 由引擎用 --settings 指定，Bash 命令不按前缀放行，每一条都由 aipm guard bash 判定。"""
    return " ".join(["CLAUDE_CODE_PROMPT_CACHE_TTL=5m", shlex.quote(claude), "-p", '"$(cat "$AIPM_PROMPT_FILE")"',
                     "--model", '"$AIPM_MODEL"', "--effort", '"$AIPM_EFFORT"',
                     "--settings", '"$AIPM_CLAUDE_SETTINGS"', "--setting-sources", "user", "--tools", ",".join(TOOLS),
                     "--permission-mode", "acceptEdits", "--allowedTools", *TOOLS,
                     "--output-format", "stream-json", "--verbose", "--exclude-dynamic-system-prompt-sections",
                     "--disable-slash-commands", "--strict-mcp-config",  # 让会话之间能共用缓存，见 02-engine.md 11.5
                     "$AIPM_SESSION_ARGS", "--max-budget-usd", shlex.quote(budget)])


def approver_key(where: Path, name: str) -> tuple[Path, str]:
    """脚本扮演的人用来签名的密钥：临时生成，登记成审批人。agent 会话拿不到它。返回（私钥文件，aipm.yaml 里的那一段）。"""
    key = where / "approver-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "aipm-script-approver", "-f", str(key)], check=True)
    pub = " ".join(Path(f"{key}.pub").read_text(encoding="utf-8").split()[:2])
    return key, f'  approvers:\n    - name: {name}\n      key: "{pub}"\n      can: [all]'


def role_commands(text: str) -> str:
    """把 ROLE_COMMANDS 写进 aipm.yaml 的 agents.bash。"""
    for role, commands in ROLE_COMMANDS.items():
        line = next(l for l in text.splitlines() if l.startswith(f"    {role}: []"))
        text = text.replace(line, f"    {role}: {json.dumps(commands)}")
    return text


class Run:
    def __init__(self, args) -> None:
        self.args = args
        self.root = Path(args.dir).resolve() if args.dir else Path(tempfile.mkdtemp(prefix="aipm-real-")).resolve() / "textkit"
        self.bin = self.root.parent / f"{self.root.name}-bin"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AIPM_")}
        self.env["PATH"] = f"{self.bin}{os.pathsep}{self.env['PATH']}"
        self.timeline: list[str] = []
        self.sessions = 0
        self.cost = 0.0
        self.quota, self.quota_used = {}, {}
        self.started = time.time()

    # ---------- 基础 ----------

    @property
    def work(self) -> Path:
        return self.root / WORK

    def sh(self, *cmd: str, check: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess:
        r = subprocess.run(cmd, cwd=cwd or self.root, env=self.env, capture_output=True, text=True)
        if check and r.returncode != 0:
            raise SystemExit(f"命令失败：{' '.join(cmd)}\n{r.stdout}{r.stderr}")
        return r

    def aipm(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return self.sh("aipm", *args, check=check)

    def status(self) -> dict:
        return yaml.safe_load((self.root / STATE / "changes" / CHG / "status.yaml").read_text(encoding="utf-8"))

    def note(self, line: str) -> None:
        self.timeline.append(f"- {time.strftime('%H:%M:%S')} {line}")
        say(line)

    # ---------- 准备项目 ----------

    def setup(self) -> None:
        if self.root.exists() and any(self.root.iterdir()):
            raise SystemExit(f"{self.root} 不是空目录。换一个 --dir，或删掉它。")
        self.root.mkdir(parents=True, exist_ok=True)
        self.bin.mkdir(parents=True, exist_ok=True)
        wrapper = self.bin / "aipm"
        wrapper.write_text(f'#!/bin/sh\nPYTHONPATH="{REPO / "src"}" exec "{sys.executable}" -m aipm "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        key, approvers = approver_key(self.bin, self.args.approver)
        self.env["AIPM_SIGNING_KEY"] = str(key)

        # 一个很小的真实项目
        (self.root / "src" / "textkit").mkdir(parents=True)
        (self.root / "src" / "textkit" / "__init__.py").write_text(
            '"""textkit：一组处理文本的小函数。"""\n\n\ndef word_count(text: str) -> int:\n'
            '    """按空白切分后的词数。"""\n    return len(text.split())\n', encoding="utf-8")
        (self.root / "tests" / "unit").mkdir(parents=True)
        (self.root / "tests" / "unit" / "test_word_count.py").write_text(
            "from textkit import word_count\n\n\ndef test_word_count():\n    assert word_count('a b  c') == 3\n", encoding="utf-8")
        (self.root / "CLAUDE.md").write_text(
            "# textkit\n\n- Python 包在 `src/textkit/`，测试在 `tests/unit/`，用 pytest。\n"
            f"- 运行测试：`{sys.executable} -m pytest -q tests`（pytest.ini 已经把 `src` 加进导入路径，命令前不要再加环境变量）\n"
            "- 公开函数都要有文档字符串，说明规则和边界情况。\n"
            "- 发布脚本放在 `scripts/release/`：演练脚本的文件名以 `rehearse` 开头，发布后检查脚本以 `verify` 开头。"
            "releaser 会话可以运行 `bash -n scripts/release/…`、`bash scripts/release/rehearse…`、`bash scripts/release/verify…`"
            "（用相对路径，命令前不要加环境变量赋值）。发布和回滚脚本只在演练的临时副本里执行，不要对本仓库直接运行。\n"
            "- 这个项目由 aipm 管理流程。你的角色和任务在启动时给出，流程命令是 `aipm`。\n", encoding="utf-8")
        (self.root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")  # 否则会话跑测试留下的缓存会挡住合并
        # 变异检查（C3）和可配置的检查（C7）的脚本：项目级的，放在角色写不到的 scripts/ 里
        for rel, body in scenario_data.project_files(sys.executable).items():
            if rel.startswith(f"{scenario_data.CHECK_DIR}/") and rel.endswith((".py",)) and "contract" not in rel:
                (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
                (self.root / rel).write_text(body, encoding="utf-8")
        (self.root / "pytest.ini").write_text("[pytest]\npythonpath = src\n", encoding="utf-8")  # agent 不能在命令前设置环境变量
        # hook 不放在项目的 .claude/settings.json 里：引擎启动会话时用 --settings 指定

        self.sh("git", "init", "-q", "-b", "main")
        self.sh("git", "config", "user.name", "aipm-agent")
        self.sh("git", "config", "user.email", "aipm-agent@example.invalid")
        self.aipm("init")

        command = agent_command(self.args.claude, self.args.budget)
        config = self.root / "aipm.yaml"
        text = config.read_text(encoding="utf-8")
        checks = scenario_data.check_config(sys.executable)
        for old, new in (
            ('command: ""\n  max_minutes: 30', f"command: {json.dumps(command)}\n  max_minutes: {self.args.minutes}"),
            # 引擎运行的测试命令写逐个用例的结果（{report}）：偶发失败时分得出是哪个测试
            ('  test: ""', f"  test: {json.dumps(f'PYTHONPATH=src {sys.executable} -m pytest -q -p no:cacheprovider --junitxml={{report}} tests')}"),
            ('  test_report: ""', f"  test_report: {json.dumps(f'PYTHONPATH=src {sys.executable} -m pytest -q -p no:cacheprovider --junitxml={{report}} {{tests}}')}"),
            ('  mutation: ""', f"  mutation: {json.dumps(checks['mutation'])}"),
            ("quality_gates: []", "quality_gates:\n" + "".join(f"  - {json.dumps(g, ensure_ascii=False)}\n" for g in checks["quality_gates"])),
            ('  unit_tests: ["tests/unit/**", "tests/integration/**"]', '  unit_tests: ["tests/unit/**"]'),
            ("  skip: []", "  skip: [api, schema, ui]   # 这个示例项目没有接口、数据库和页面"),
            ("  max_cost_usd_per_change: 20", f"  max_cost_usd_per_change: {self.args.max_cost}"),
            ("  approvers: []", approvers),
            # 人自己的 Claude Code 设置里开着命令沙箱时，引擎的隔离里套不了第二层：人明确同意后才在引擎隔离的会话里关掉它
            *([("    replace_claude_sandbox: false", "    replace_claude_sandbox: true")] if self.args.replace_claude_sandbox else []),
        ):
            if old not in text:
                raise SystemExit(f"aipm.yaml 里找不到预期的内容：{old!r}。脚本需要更新。")
            text = text.replace(old, new)
        config.write_text(role_commands(text), encoding="utf-8")
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "初始项目")

        # 以提需求的人的身份写 intent：在变更的工作区里写、提交
        self.aipm("new", "--title", "给 textkit 加 slugify 函数", "--by", self.args.approver)
        intent = self.work / "changes" / CHG / "intent.md"
        head = intent.read_text(encoding="utf-8").split("\n---\n", 1)[0] + "\n---\n"
        intent.write_text(head + INTENT, encoding="utf-8")
        trace = self.work / "changes" / CHG / "trace.yaml"
        trace.write_text(yaml.safe_dump({"change_id": CHG, "success_criteria": SUCCESS}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        self.sh("git", "add", "-A", cwd=self.work)
        self.sh("git", "commit", "-q", "-m", "intent", cwd=self.work)
        r = self.aipm("submit", "--change", CHG, check=False)
        if r.returncode != 0:
            raise SystemExit(f"预置的 intent 没有通过 plan 阶段的闸门，脚本需要更新：\n{r.stdout}")
        self.note("项目已建好，intent 已提交，等待审批")

    # ---------- 人工审批 ----------

    def show(self, rel: str, limit: int = 60) -> None:
        path = self.work / rel
        if not path.is_file():
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        say(f"\n----- {rel}（共 {len(lines)} 行" + (f"，显示前 {limit} 行" if len(lines) > limit else "") + "）-----")
        say("\n".join(lines[:limit]))
        say("----- 结束 -----")

    def show_stage(self, stage: str) -> None:
        """显示这个阶段要审的内容。"""
        prefix = f"changes/{CHG}/"
        if stage == "plan":
            self.show(prefix + "intent.md")
        elif stage == "design":
            self.show(prefix + "spec.md", 90)
        elif stage == "architect":
            self.show(prefix + "tech-plan.md", 120)
        elif stage == "deploy":
            self.show(prefix + "deploy-plan.yaml")
            plan = yaml.safe_load((self.work / prefix / "deploy-plan.yaml").read_text(encoding="utf-8")) or {}
            commands = [(plan.get(section) or {}).get("command") for section in ("deploy", "verify", "rollback")]
            commands.append((plan.get("rollback") or {}).get("rehearsal_command"))
            for script in dict.fromkeys(script_path(c or "") for c in commands):
                if script:
                    self.show(script, 40)
            say("\n注意：批准只是确认发布。这个脚本不会执行上面的发布脚本。")

    def show_uncommitted(self) -> bool:
        """显示发布确认之前变更工作区里还没提交的改动。引擎状态不在这里。没有时返回 False。"""
        git = ("git", "-c", "core.quotepath=off")
        listed = self.sh(*git, "status", "--porcelain", "--untracked-files=all", cwd=self.work).stdout.rstrip()
        if not listed:
            return False
        say("\n注意：工作区有未提交的改动。要批准就得先提交它们，它们会进入被确认发布的版本：")
        say(listed)
        diff = self.sh(*git, "diff", "HEAD", cwd=self.work).stdout.rstrip().splitlines()  # 包括文件权限的变化
        if diff:
            say("\n".join(diff[:DIFF_LINES]))
        if len(diff) > DIFF_LINES:
            say(f"（只显示前 {DIFF_LINES} 行，共 {len(diff)} 行。完整内容：git -C {shlex.quote(str(self.work))} diff HEAD）")
        for line in listed.splitlines():
            if line.startswith("?? "):
                self.show(line[3:])
        return True

    def decide(self, question: str) -> str | None:
        """问人批准还是驳回。批准返回 None，驳回返回理由。含糊的输入重新问，不当成决定。"""
        while True:
            answer = input(f"{question}[y/n] ").strip().lower()
            if answer == "y":
                return None
            if answer != "n":
                say("请输入 y 或 n。")
                continue
            reason = input("驳回的理由（直接回车返回上一步）：").strip()
            if reason.lower() in ("y", "n"):
                say(f"理由只写了“{reason}”，像是误输入，没有驳回。")
            elif reason:
                return reason

    def approve(self, stage: str) -> bool:
        status = self.status()
        say(f"\n===== 需要人审批：{stage} 阶段 =====")
        for reason in status.get("approval_reasons") or []:
            say(f"需要审批的原因：{reason}")
        self.show_stage(stage)
        dirty = stage == "deploy" and self.show_uncommitted()
        if self.args.auto_approve:
            if dirty:
                say("（--auto-approve 不提交没有人看过的改动，审批停在这里）")
                return False
            say("（--auto-approve：自动批准）")
            rejected = None
        else:
            rejected = self.decide(f"提交上面这些改动并批准 {stage} 阶段吗？" if dirty else f"批准 {stage} 阶段吗？")
        if rejected is None:
            if dirty:
                self.sh("git", "add", "-A", cwd=self.work)
                self.sh("git", "commit", "-q", "-m", "发布确认前提交工作区改动", cwd=self.work)
                self.note("发布确认前提交了变更工作区里的改动")
            r = self.aipm("approve", "--change", CHG, "--by", self.args.approver, check=False)
            output = (r.stdout + r.stderr).strip()
            if r.returncode != 0:
                say(output)
            verdict = "人批准了" if r.returncode == 0 else "批准没有成功："
            self.note(f"{verdict} {stage}：{output.splitlines()[0] if output else ''}")
            return r.returncode == 0
        self.aipm("reject", "--change", CHG, "--by", self.args.approver, "--reason", rejected)
        self.note(f"人驳回了 {stage}：{rejected}")
        return True

    # ---------- 主循环 ----------

    def loop(self) -> str:
        for number in range(1, self.args.max_rounds + 1):
            status = self.status()
            stage, state = status["stage"], status["state"]
            if state == "awaiting_approval":
                if not self.approve(stage):
                    return "审批没有成功，见上面的输出"
                continue
            if state == "blocked":
                return f"变更被暂停：{status['blocked_reason']}"
            if state in ("done", "cancelled"):
                return f"变更已结束：{state}"
            if stage == "maintain":
                return "发布已确认，变更进入 maintain 阶段。完整走通"
            say(f"\n===== 第 {number} 轮：{stage} 阶段 =====")
            r = self.aipm("dispatch", "--json", check=False)
            if r.returncode != 0:
                return f"aipm dispatch 失败：{(r.stdout + r.stderr).strip()[-500:]}"
            data = json.loads(r.stdout)
            entry = data["rounds"][0]
            self.quota, self.quota_used = data.get("quota") or {}, (data.get("quota_used") or {}).get(CHG) or {}
            if not entry["jobs"]:
                waiting = "；".join(w["reason"] for w in entry["waiting"]) or "没有说明"
                return f"没有可以自动推进的事：{waiting}"
            for job, result in zip(entry["jobs"], entry["results"]):
                who = job["role"] or "引擎"
                if job["kind"] == "engine":
                    self.note(f"{who}：{job['reason']} → {'完成' if result['ok'] else '未完成'}。{result['note'][:300]}")
                elif result.get("skipped"):
                    self.note(f"{who}：跳过，{result['skipped']}")
                else:
                    self.sessions += 1
                    outcome = "超时" if result["timed_out"] else ("结束" if result["ok"] else f"失败（退出码 {result['exit']}）")
                    cost = ""
                    if result.get("cost_usd") is not None:
                        self.cost += result["cost_usd"]
                        t = result.get("tokens") or {}
                        cost = (f"，{result['cost_usd']:.2f} 美元，{result.get('model')}，{result.get('turns')} 轮，"
                                f"缓存写入 {t.get('cache_write', 0)} / 缓存读取 {t.get('cache_read', 0)} / 输出 {t.get('output', 0)} token")
                        q = result.get("quota") or {}
                        if q:
                            used = result.get("quota_used") or {}
                            cost += "，" + "，".join(f"{QUOTA.get(k, k)} {w['percent']:g}%" + (f"（+{used[k]:g}）" if used.get(k) else "") for k, w in sorted(q.items()))
                    self.note(f"{who}：{job['reason']} → {outcome}，{'有进展' if result['progressed'] else '没有进展'}{cost}（日志 {result['log']}）")
            for q in entry.get("queued") or []:
                self.note(f"引擎代 {q['role']} 执行：aipm {' '.join(q['argv'])} → {'完成' if q['ok'] else '失败：' + q['output'][-200:]}")
            after = self.status()
            say(f"状态：{after['stage']} / {after['state']}" +
                (f"，任务 {', '.join(f'{t} {v['status']}' for t, v in sorted(after['tasks'].items()))}" if after["tasks"] else ""))
        return f"达到轮数上限 {self.args.max_rounds}，没有走完"

    # ---------- 报告 ----------

    def report(self, outcome: str) -> None:
        status = self.status()
        minutes = (time.time() - self.started) / 60
        crs = sorted((self.root / STATE / "changes" / CHG / "change-requests").glob("CR-*.yaml"))
        signals = sorted((self.root / STATE / "signals").glob("SIG-*.yaml"))
        guard = self.root / ".aipm" / "guard.log"
        denials = guard.read_text(encoding="utf-8").splitlines() if guard.is_file() else []
        lines = [
            "# 真实 agent 运行报告", "",
            f"- 结论：{outcome}",
            f"- 最终状态：{status['stage']} / {status['state']}" + (f"（{status['blocked_reason']}）" if status["blocked_reason"] else ""),
            f"- 启动的会话数：{self.sessions}，用时 {minutes:.1f} 分钟，agent 费用合计 {self.cost:.2f} 美元（按 API 单价换算的参考值）",
            "- 订阅额度：" + ("；".join(f"{QUOTA.get(k, k)}现在 {w['percent']:g}%，这个变更占了约 {self.quota_used.get(k, 0):g} 个百分点" for k, w in sorted(self.quota.items()))
                           or "会话没有报告额度占用"),
            f"- 变更请求：{len(crs)} 个；信号：{len(signals)} 条；被 hook 拦截的写入：{len(denials)} 次",
            f"- 审批记录：{'、'.join(f'{a['artifact']} {a['decision']}' for a in status['approvals']) or '无'}",
            f"- 项目目录：{self.root}", "", "## 过程", "", *self.timeline, "",
        ]
        if denials:
            lines += ["## 被 hook 拦截的写入", "", *[f"- {d}" for d in denials[:30]], ""]
        for path in crs:
            c = yaml.safe_load(path.read_text(encoding="utf-8"))
            lines.append(f"- 变更请求 {c['id']}（{c['level']}，{c['status']}，{c['raised_by']} 提出）：{c['claim']}")
        lines += ["", "## 埋点汇总（aipm stats）", "", "```", self.aipm("stats", check=False).stdout.strip(), "```"]
        log = self.sh("git", "log", "--oneline", "--all", "--exclude=refs/heads/aipm-state", "-30", check=False).stdout.strip()
        lines += ["", "## 提交记录", "", "```", log, "```", ""]
        out = self.root / ".aipm" / "run-report.md"
        out.parent.mkdir(exist_ok=True)
        out.write_text("\n".join(lines), encoding="utf-8")
        say("\n" + "\n".join(lines[:8]))
        say(f"\n完整报告：{out}\n会话日志：{self.root / '.aipm' / 'agents' / 'logs'}")


def main() -> int:
    parser = argparse.ArgumentParser(description="用真实的 agent 跑一个完整的小变更")
    parser.add_argument("--claude", required=True, help="claude 可执行文件的完整路径（它不一定在 PATH 上）")
    parser.add_argument("--dir", help="项目建在哪里；默认在临时目录里新建")
    parser.add_argument("--budget", default="2.00", help="每次会话的费用上限（美元），默认 2.00")
    parser.add_argument("--minutes", type=int, default=15, help="每次会话的时限（分钟），默认 15")
    parser.add_argument("--max-rounds", type=int, default=20, help="最多推进多少轮，默认 20")
    parser.add_argument("--max-cost", default="10", help="整个变更在 agent 上的费用上限（美元），默认 10")
    parser.add_argument("--approver", default="real-run-approver", help="审批记录里的名字（固定的名字，不用本机的用户名）")
    parser.add_argument("--check-only", action="store_true",
                        help="只建项目、配好、提交 intent，不启动任何 agent（检查脚本和配置本身，不需要 claude）")
    parser.add_argument("--replace-claude-sandbox", action="store_true",
                        help="你的 Claude Code 设置里开着命令沙箱（sandbox.enabled）时加上：引擎隔离的会话里关掉它，由引擎的隔离代替"
                             "（写进这个示例项目的 isolation.session.replace_claude_sandbox）。不加时引擎不启动会话并说明原因")
    parser.add_argument("--auto-approve", action="store_true", help="遇到审批自动批准（只用于检查脚本本身）")
    args = parser.parse_args()
    if not args.check_only and not Path(args.claude).is_file():
        print(f"找不到 claude：{args.claude}。用 --claude 写它的完整路径。", file=sys.stderr)
        return 2
    args.claude = str(Path(args.claude).resolve())

    run = Run(args)
    say(f"项目目录：{run.root}\nclaude：{args.claude}\n每次会话上限：{args.budget} 美元 / {args.minutes} 分钟，"
        f"整个变更上限 {args.max_cost} 美元，最多 {args.max_rounds} 轮\n")
    run.env["AIPM_GUARD_LOG"] = str(run.root / ".aipm" / "guard.log")
    run.setup()
    if args.check_only:
        run.aipm("approve", "--change", CHG, "--by", args.approver)  # 扮演人批准 intent，看下一步会启动谁
        plan = run.aipm("dispatch", "--dry-run", "--json", check=False)
        jobs = json.loads(plan.stdout)["rounds"][0]["jobs"] if plan.returncode == 0 else []
        say(f"--check-only：项目和配置建好了，intent 过了 plan 的闸门并已批准；下一步会启动 {[j['role'] for j in jobs] or '（没有）'}。"
            "没有启动 agent")
        return 0 if plan.returncode == 0 else 1
    try:
        outcome = run.loop()
    except (KeyboardInterrupt, EOFError):
        outcome = "被人中断"
    run.report(outcome)
    return 0 if "完整走通" in outcome else 1


if __name__ == "__main__":
    sys.exit(main())
