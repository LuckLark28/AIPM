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
- 一份本机草稿 D-0001

然后在项目里运行 client/src/mock/fixtures 用到的只读命令，输出写进那个目录（项目的绝对路径换成 /demo/textkit）。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "client" / "src" / "mock" / "fixtures"
sys.path[:0] = [str(REPO / "src"), str(REPO / "scripts")]

import run_scenario as rs  # noqa: E402
import scenario_data as data  # noqa: E402

DEMO_ROOT = "/demo/textkit"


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


def capture(root: Path) -> None:
    """运行客户端用到的只读命令，存下输出。"""
    env_aipm = [sys.executable, "-m", "aipm"]
    env = {"PYTHONPATH": str(REPO / "src"), "PATH": "/usr/bin:/bin"}

    def run(*args: str) -> dict:
        r = subprocess.run([*env_aipm, *args, "--json"], cwd=root, capture_output=True, text=True, env=env)
        if r.returncode not in (0, 1) or not r.stdout.strip().startswith("{"):
            raise SystemExit(f"aipm {' '.join(args)} 失败（{r.returncode}）：{r.stderr[-400:]}")
        return json.loads(r.stdout)

    def clean(obj):
        text = json.dumps(obj, ensure_ascii=False, indent=2)
        for p in {str(root), str(root.resolve())}:
            text = text.replace(p, DEMO_ROOT)
        # 本机的 Python 和仓库路径不进样例数据
        return text.replace(sys.executable, "python3").replace(str(REPO), "/demo/aipm") + "\n"

    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.glob("*.json"):
        old.unlink()
    files: dict[str, object] = {}
    files["inbox.json"] = run("inbox")
    status_all = run("status", "--all")
    files["status-all.json"] = status_all
    files["draft-list.json"] = run("draft", "list")
    for cid in [c["change_id"] for c in status_all["changes"]]:
        files[f"history-{cid}.json"] = run("history", "--change", cid)
    # 等审批的变更：待定问题和批准前的自动检查（卡片上用）。check 只看不记，不改变示例项目的状态
    for c in status_all["changes"]:
        if c["state"] == "awaiting_approval":
            files[f"open-questions-{c['change_id']}.json"] = run("open-question", "list", "--change", c["change_id"])
            files[f"check-{c['change_id']}.json"] = run("check", "--change", c["change_id"])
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
    for name, obj in files.items():
        (OUT / name).write_text(clean(obj), encoding="utf-8")
    print(f"写了 {len(files)} 个文件到 {OUT}")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--dir", required=True, help="示例项目建在哪里（不存在或空的目录）")
    p.add_argument("--capture-only", action="store_true", help="项目已经建好，只重新存输出")
    args = p.parse_args()
    root = Path(args.dir).resolve()
    if not args.capture_only:
        build(root)
    capture(root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
