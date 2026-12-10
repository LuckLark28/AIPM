#!/usr/bin/env python3
"""给工作台的浏览器预览（mock 模式）生成样例数据：用真实的引擎和假 agent 铺一个示例项目，再把客户端用到的只读命令的输出和文档存下来。

样例数据不手写，都来自引擎的真实输出。重新生成（在仓库根目录）：

    .venv/bin/python client/scripts/make_fixtures.py --dir "$TMPDIR/aipm-workbench-demo"

--dir 必须是不存在或空的目录。脚本借用 scripts/run_scenario.py 的场景（示例库 textkit、假 agent、脚本扮演人），
不跑完整的六个变更，而是停在几个“有事等人”的位置：

- CHG-0001 整个走完（已上线、已关闭），带着场景里的两个故障，流转记录比较丰富
- CHG-0002 停在功能方案等人批准（spec.md 里还有没回答的待定问题）
- CHG-0003 designer 上报了一个问题，变更暂停等人回答
- CHG-0004 需求批准了，AI 在写功能方案（AI 在做）
- CHG-0005 需求写好了，等人批准
- CHG-0006 需求批准后被人暂缓
- CHG-0007 建了之后被人废弃
- 一条用户反馈 → triager 整理成候选 → planner 起草好需求文档（新需求建议）
- 一份本机草稿 D-0001，和 AI（假的讨论 agent，client/scripts/fake_discuss.py）聊过一轮：需求文档写好了，可以交给引擎
- CHG-0002 上也聊过一轮（假 agent 只回话，不改文档）

然后在项目里运行 client/src/mock/fixtures 用到的只读命令，输出写进那个目录（项目的绝对路径换成 /demo/textkit）。
两次讨论的输出（引擎的讨论记录里第一轮的那几行）存成 discuss-<对象>.json，浏览器预览里回放，标明是模拟的。

接入项目和初始化的样例另外存（connect-*.json）：在一个临时的新仓库里照工作台自动接入的写法走一遍（core/src/connect.rs），初始化用假的
surveyor，测试指令是引擎真的运行的，路径换成 /demo/new-project。只重新存这一部分（不用 --dir，别的样例不动）：

    .venv/bin/python client/scripts/make_fixtures.py --connect-only
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "client" / "src" / "mock" / "fixtures"
sys.path[:0] = [str(REPO / "src"), str(REPO / "scripts")]

import run_scenario as rs  # noqa: E402
import scenario_data as data  # noqa: E402

DEMO_ROOT = "/demo/textkit"
CONNECT_ROOT = "/demo/new-project"


class Stop(Exception):
    """停在想要的状态上。"""


class Builder(rs.Scenario):
    stop_before_approval: set[tuple[str, str]] = set()
    stop_on_escalation = False

    def approve(self, cid: str, stage: str) -> None:
        if (cid, stage) in self.stop_before_approval:
            raise Stop(f"{cid} 停在 {stage} 等人批准")
        super().approve(cid, stage)

    def settle(self, cid: str, f, st: dict) -> bool:
        if self.stop_on_escalation and f.key == "escalation" and st["state"] == "blocked":
            raise Stop(f"{cid} 上报了问题，等人回答")
        return super().settle(cid, f, st)

    def begin(self, key: str, faults: list[str] | None = None) -> tuple[dict, list]:
        spec = next(c for c in data.CHANGES if c["key"] == key)
        fs = [rs.Fault(k, *rs.FAULTS[k]) for k in (spec["faults"] if faults is None else faults)]
        self.faults += fs
        self.current = {"id": None, "title": spec["title"], "source": "人写的需求", "decisions": spec.get("decisions"),
                        "outcome": "", "sessions": 0, "cost": 0.0, "approvals": 0, "interventions": 0, "main_tests": "—",
                        "trace_tests": "—", "old_tests": [], "lane": "—"}
        self.changes.append(self.current)
        rs.say(f"\n===== {spec['title']} =====")
        return spec, fs

    def opened_and_looped(self, key: str, faults: list[str]) -> str:
        spec, fs = self.begin(key, faults)
        cid = self.open_by_human(spec)
        for f in fs:
            f.change = cid
        try:
            self.loop(cid, fs)
        except Stop as e:
            rs.say(str(e))
        return cid


def build(root: Path) -> None:
    args = argparse.Namespace(agents="fake", claude=None, dir=str(root), upto=1, fake_first=0, budget="2.00", minutes=15,
                              max_rounds=30, max_cost="10", approver="scenario-approver", answers=None, ask=False, expect=None)
    b = Builder(args)
    b.setup()
    # 1. 第一个变更整个走完
    stopped = b.run_change(data.CHANGES[0])
    if stopped:
        raise SystemExit(f"第一个变更没有走完：{stopped}")
    # 2. 功能方案等人批准
    b.stop_before_approval = {("CHG-0002", "design")}
    b.opened_and_looped("max-length", [])
    # 3. designer 上报问题
    b.stop_on_escalation = True
    b.opened_and_looped("separator", ["escalation"])
    b.stop_on_escalation = False
    # 4. 需求批准了，AI 在做功能方案
    spec, _ = b.begin("truncate-words", [])
    cid = b.open_by_human(spec)
    b.sign_off(cid, "plan")
    # 5. 需求等人批准
    spec, _ = b.begin("cli-rename", [])
    b.open_by_human(spec)
    # 6. 需求批准后暂缓
    spec, _ = b.begin("initials-units", [])
    cid = b.open_by_human(spec)
    b.sign_off(cid, "plan")
    b.aipm("suspend", "--change", cid, "--reason", "先把命令行改名做完再做这个", "--by", b.by)
    # 7. 废弃
    out = json.loads(b.aipm("new", "--title", "slugify 支持把中文转成拼音", "--by", b.by, "--json").stdout)
    b.aipm("cancel", "--change", out["change_id"], "--reason", "要引入第三方拼音库，和不引入第三方包的约定冲突，不做了", "--by", b.by)
    # 8. 一条用户反馈变成新需求建议（候选），planner 起草好需求文档
    sig = next(c for c in data.CHANGES if c.get("source") == "signal")
    b.aipm("signal", "ingest", "--type", "feedback", "--summary", sig["signal"], "--source", "support")
    b.dispatch(None, "--role", "triager")
    for _ in range(3):
        b.dispatch(None, "--role", "planner")
        cands = json.loads(b.aipm("candidate", "list", "--json").stdout)["candidates"]
        if cands and all((c.get("doc") or {}).get("state") == "drafted" for c in cands):
            break
    # 9. 本机草稿
    b.aipm("draft", "new", "--title", "导出词频统计为 CSV", "--lane", "minor", "--reason", "只加一个导出函数，不改已有接口", "--by", b.by)
    # 10. 和 AI 讨论（假的讨论 agent）：草稿上聊一轮（它把需求文档写好），CHG-0002 上聊一轮（只回话）
    use_fake_discussion(root)
    discuss(root, "D-0001", "运营同事想把词频统计放进表格里做图，现在只能在终端里看、手工抄。希望能导出成 CSV。")
    discuss(root, "CHG-0002", "上限为什么定在 1 万条？")


FAKE_DISCUSS = REPO / "client" / "scripts" / "fake_discuss.py"


def use_fake_discussion(root: Path) -> None:
    """讨论用假的 agent（agents.discussion.command；引擎要求命令带 hook 的设置文件 AIPM_CLAUDE_SETTINGS）。"""
    config = root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    cmd = f'FAKE_DISCUSS_PAUSE=0.05 {sys.executable} {FAKE_DISCUSS} --settings "$AIPM_CLAUDE_SETTINGS" $AIPM_SESSION_ARGS'
    old = '  discussion:\n    command: ""'
    if old not in text:
        raise SystemExit("aipm.yaml 里找不到 agents.discussion.command，脚本需要更新")
    config.write_text(text.replace(old, f"  discussion:\n    command: {json.dumps(cmd)}", 1), encoding="utf-8")


def discuss(root: Path, target: str, words: str) -> None:
    """照工作台的写法开一次讨论：aipm discuss <对象> --json，发一句话，这一轮结束后发 end。"""
    env = {"PYTHONPATH": str(REPO / "src"), "PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/")}
    p = subprocess.Popen([sys.executable, "-m", "aipm", "discuss", target, "--json"], cwd=root, env=env, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert p.stdin and p.stdout
    p.stdin.write(json.dumps({"type": "message", "text": words, "id": "c1"}, ensure_ascii=False) + "\n")
    p.stdin.flush()
    for line in p.stdout:
        event = json.loads(line)
        if event["type"] in ("refused", "closed"):
            raise SystemExit(f"讨论 {target} 没开成：{line}")
        if event["type"] == "turn_done":
            break
    p.stdin.write('{"type":"end"}\n')
    p.stdin.close()
    p.stdout.read()
    if p.wait(timeout=60) != 0:
        raise SystemExit(f"讨论 {target} 退出码 {p.returncode}：{p.stderr.read()[-400:] if p.stderr else ''}")


def runner(root: Path, extra_env: dict | None = None):
    env = {"PYTHONPATH": str(REPO / "src"), "PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/"), **(extra_env or {})}

    def run(*args: str) -> dict:
        r = subprocess.run([sys.executable, "-m", "aipm", *args, "--json"], cwd=root, capture_output=True, text=True, env=env)
        if r.returncode not in (0, 1) or not r.stdout.strip().startswith("{"):
            raise SystemExit(f"aipm {' '.join(args)} 失败（{r.returncode}）：{r.stderr[-400:]}")
        return json.loads(r.stdout)
    return run


def cleaner(replace: dict[str, str]):
    def clean(obj):
        text = json.dumps(obj, ensure_ascii=False, indent=2)
        for src in sorted(replace, key=len, reverse=True):
            text = text.replace(src, replace[src])
        # 本机的 Python、仓库路径和家目录不进样例数据
        return text.replace(sys.executable, "python3").replace(str(REPO), "/demo/aipm").replace(os.environ.get("HOME", "/nonexistent"), "~") + "\n"
    return clean


def capture_settings(root: Path) -> dict[str, object]:
    """示例项目的设置页：项目配置和签名自检（浏览器预览里没有签名密钥，签名自检是“用不了”的样子）。都是只读命令。"""
    run = runner(root)
    return {"config-get.json": run("config", "get"), "doctor-signing.json": run("doctor", "signing")}


CLAUDE = ("CLAUDE_CODE_PROMPT_CACHE_TTL=5m '/demo/home/Library/Application Support/AIPM Workbench/bin/aipm-claude' -p \"$(cat \"$AIPM_PROMPT_FILE\")\" "
          "--settings \"$AIPM_CLAUDE_SETTINGS\" --output-format stream-json --verbose $AIPM_SESSION_ARGS")
TESTS = f"{sys.executable} -m pytest -q"
PROPOSAL = {"summary": "一个待办清单的小工具，Python 写的，没有第三方依赖，测试用 pytest。", "has_tests": True, "test": TESTS,
            "test_report": TESTS + " --junitxml={report} {tests}", "samples": ["tests/test_todo.py"],
            "paths": {"src": ["src"], "unit_tests": ["tests"], "e2e_tests": []}, "todo": [],
            "notes": ["README 里的安装步骤是旧的，照着做装不上。"]}


def capture_connect() -> None:
    """接入项目：在临时的新仓库里照工作台自动接入的顺序走一遍（core/src/connect.rs），存下读到的输出。
    初始化的四种状态都是引擎的真实输出：刚记下（queued）、假会话进行中（running）、三次都没通过（blocked）、做完（done）。
    只改一处：这里套不了系统沙箱，用 warn 跑，isolation 换成隔离用得上时引擎写的样子。"""
    tmp = Path(tempfile.mkdtemp(prefix="aipm-connect-")).resolve()
    repo, key, agent = tmp / "new-project", tmp / "keys" / "id_ed25519", tmp / "agent"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    key.parent.mkdir()
    agent.mkdir()
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "you@laptop", "-f", str(key)], check=True)
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)  # noqa: E731
    git("init", "-q", "-b", "main")
    (repo / "README.md").write_text("# new-project\n", encoding="utf-8")
    (repo / "src" / "todo.py").write_text("def add(items, text):\n    return [*items, text]\n", encoding="utf-8")
    (repo / "tests" / "test_todo.py").write_text(
        "import sys\nsys.path.insert(0, 'src')\nfrom todo import add\n\n\ndef test_add():\n    assert add([], 'x') == ['x']\n", encoding="utf-8")
    git("add", "-A")
    git("-c", "user.name=demo", "-c", "user.email=demo@example.com", "commit", "-q", "-m", "first")
    run = runner(repo, {"AIPM_SIGNING_KEY": str(key)})
    files: dict[str, object] = {"connect-init-check.json": run("init", "--check")}
    run("init")
    pub = Path(f"{key}.pub").read_text(encoding="utf-8").strip()
    run("config", "approver", "add", "--name=you", f"--public-key={pub}", "--can=all")
    run("config", "env", "add", "CLAUDE_CODE_OAUTH_TOKEN")
    run("config", "set", "isolation.session.replace_claude_sandbox", "true")
    files["connect-doctor-isolation.json"] = run("doctor", "isolation")

    def onboard(proposal: dict) -> dict:
        """换一份提议，调度到停下来；会话进行中时存一次 show。"""
        (agent / "proposal.json").write_text(json.dumps(proposal, ensure_ascii=False), encoding="utf-8")
        run("onboard", "start")
        for _ in range(4):
            p = subprocess.Popen([sys.executable, "-m", "aipm", "dispatch"], cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env={"PYTHONPATH": str(REPO / "src"), "PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/"), "TMPDIR": str(tmp)})
            while p.poll() is None:
                now = run("onboard", "show")
                if now["state"] == "running" and now["step"] == "survey":
                    files.setdefault("connect-onboard-running.json", now)
            if (now := run("onboard", "show"))["state"] in ("done", "blocked"):
                return now
        raise SystemExit(f"初始化没有停下来：{now}")

    run("config", "set", "agents.command", CLAUDE)
    run("onboard", "start")
    files["connect-onboard-queued.json"] = run("onboard", "show")
    run("config", "set", "isolation.mode", "warn")
    run("config", "set", "agents.command", f"sleep 2; cp '{agent}/proposal.json' proposal.json")
    files["connect-onboard-blocked.json"] = onboard({**PROPOSAL, "test": TESTS + " --no-such-option"})
    files["connect-onboard-done.json"] = onboard(PROPOSAL)
    for state in ("running", "blocked", "done"):
        files[f"connect-onboard-{state}.json"]["isolation"] = {"ok": True, "lines": ["检查命令：通过", "会话：通过"]}  # type: ignore[index]
    run("config", "set", "isolation.mode", "required")
    run("config", "set", "agents.command", CLAUDE)
    files["connect-doctor-signing.json"] = run("doctor", "signing")
    files["connect-config-get.json"] = run("config", "get")
    files["connect-inbox.json"] = run("inbox")
    files["connect-status-all.json"] = {**run("status", "--all"), "isolation": []}  # 同上：隔离用得上时没有这几句
    files["connect-draft-list.json"] = run("draft", "list")
    clean = cleaner({str(repo): CONNECT_ROOT, str(key): "~/.ssh/aipm_workbench_ed25519", str(tmp): "/demo", "/demo/home": "~"})
    for name, obj in files.items():
        (OUT / name).write_text(clean(obj), encoding="utf-8")
    print(f"写了 {len(files)} 个接入项目的样例到 {OUT}")


def capture_health(root: Path) -> dict[str, object]:
    """总览的系统健康和费用：三条都是只读命令。"""
    run = runner(root)
    return {"metrics.json": run("metrics"), "stats.json": run("stats"), "health-report.json": run("health", "report")}


def capture(root: Path) -> None:
    """运行客户端用到的只读命令，存下输出。"""
    run = runner(root)
    clean = cleaner({str(root): DEMO_ROOT, str(root.resolve()): DEMO_ROOT})

    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.glob("*.json"):
        old.unlink()
    files: dict[str, object] = {}
    files["inbox.json"] = run("inbox")
    status_all = run("status", "--all")
    files["status-all.json"] = status_all
    files["draft-list.json"] = run("draft", "list")
    files.update(capture_health(root))
    for cid in [c["change_id"] for c in status_all["changes"]]:
        files[f"history-{cid}.json"] = run("history", "--change", cid)
    # 等审批的变更：待定问题和批准前的自动检查（卡片上用）。check 只看不记，不改变示例项目的状态
    for c in status_all["changes"]:
        if c["state"] == "awaiting_approval":
            files[f"open-questions-{c['change_id']}.json"] = run("open-question", "list", "--change", c["change_id"])
            files[f"check-{c['change_id']}.json"] = run("check", "--change", c["change_id"])
    # 新需求建议的评审页：内容和待定问题；发布审核单：有发布方案的变更
    for item in files["inbox.json"]["items"]:  # type: ignore[index]
        cand = (item.get("detail") or {}).get("candidate_id")
        if cand:
            files[f"candidate-show-{cand}.json"] = run("candidate", "show", cand)
            files[f"open-questions-{cand}.json"] = run("open-question", "list", "--candidate", cand)
    for c in status_all["changes"]:
        if c["stage"] in ("deploy", "maintain"):
            files[f"deploy-show-{c['change_id']}.json"] = run("deploy", "show", "--change", c["change_id"])
    # 文档：mock 模式没有文件系统，把客户端会去读的文件存下来（目录是 status --json 给的 docs.dir）
    docs: dict[str, str] = {}
    for c in status_all["changes"]:
        rel = (c.get("docs") or {}).get("dir")
        base = root / rel if rel else None
        if base is not None and base.is_dir():
            for f in sorted([*base.glob("*.md"), *base.glob("deploy-plan.yaml")]):
                docs[str(f.relative_to(root))] = f.read_text(encoding="utf-8")
    for d in files["draft-list.json"]["drafts"]:  # type: ignore[index]
        intent = Path(d["dir"]) / "intent.md"
        if intent.is_file():
            docs[str(intent.relative_to(root))] = intent.read_text(encoding="utf-8")
    files["files.json"] = docs
    # 草稿：内容和核对结果；交给引擎时改通道要先按那个通道核对
    for d in files["draft-list.json"]["drafts"]:  # type: ignore[index]
        files[f"draft-show-{d['id']}.json"] = run("draft", "show", d["id"])
        for lane in ("minor", "feature", "critical"):
            files[f"draft-check-{d['id']}-{lane}.json"] = run("draft", "check", d["id"], "--lane", lane)
    # 讨论：引擎的讨论记录里第一次讨论的 opened 和第一轮（accepted 到 turn_done），浏览器预览里回放
    for rec in sorted((root / ".aipm" / "agents" / "discussions").glob("*.jsonl")):
        lines = [json.loads(x) for x in rec.read_text(encoding="utf-8").splitlines() if x.strip()]
        out = [{k: v for k, v in x.items() if k != "dir"} for x in lines if x.get("dir") == "out"]
        opened = next(x for x in out if x["type"] == "opened")
        start = next(i for i, x in enumerate(out) if x["type"] == "accepted")
        end = next(i for i, x in enumerate(out) if x["type"] == "turn_done")
        files[f"discuss-{rec.stem}.json"] = {"opened": opened, "turn": out[start:end + 1]}
    files.update(capture_settings(root))
    for name, obj in files.items():
        (OUT / name).write_text(clean(obj), encoding="utf-8")
    print(f"写了 {len(files)} 个文件到 {OUT}")
    capture_connect()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--dir", help="示例项目建在哪里（不存在或空的目录）")
    p.add_argument("--capture-only", action="store_true", help="项目已经建好，只重新存输出")
    p.add_argument("--connect-only", action="store_true", help="只重新存接入项目和初始化的样例（connect-*.json）")
    p.add_argument("--health-only", action="store_true", help="项目已经建好，只存系统健康和费用的样例，别的样例不动")
    args = p.parse_args()
    if args.connect_only:
        capture_connect()
        return 0
    if not args.dir:
        p.error("要写 --dir")
    root = Path(args.dir).resolve()
    if args.health_only:
        clean = cleaner({str(root): DEMO_ROOT})
        for name, obj in capture_health(root).items():
            (OUT / name).write_text(clean(obj), encoding="utf-8")
        return 0
    if not args.capture_only:
        build(root)
    capture(root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
