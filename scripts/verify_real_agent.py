#!/usr/bin/env python3
"""用真实的 Claude Code 验证引擎和 agent 会话之间的两处衔接。

这两处在自动化测试里是用脚本冒充 agent 来测的，只有接上真实的会话才能确认：

1. hook：真实会话调用写文件工具时，aipm guard write 收到的输入格式对不对，拦截是否生效。
2. 调度器：aipm dispatch 用配置的命令启动真实会话，会话能否通过 aipm 命令完成一件事。

用法（先确认 claude 命令已登录）：

    .venv/bin/python scripts/verify_real_agent.py --claude "$(which claude)"

脚本在一个临时目录里建项目，不碰当前仓库。会产生少量模型调用费用，上限见 --budget。
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "src"), str(REPO / "tests")]
from conftest import INTENT_BODY, PLAN_BODY, SPEC_BODY, TRACE_AC, TRACE_REST, TRACE_SC  # noqa: E402

import yaml  # noqa: E402

CHG = "CHG-0001"


class Check:
    def __init__(self) -> None:
        self.rows: list[tuple[bool, str, str]] = []

    def add(self, ok: bool, what: str, detail: str = "") -> bool:
        self.rows.append((bool(ok), what, detail))
        print(f"  [{'通过' if ok else '失败'}] {what}" + (f"\n         {detail}" if detail and not ok else ""))
        return bool(ok)

    @property
    def failed(self) -> int:
        return sum(1 for ok, _, _ in self.rows if not ok)


def build_project(root: Path, bin_dir: Path) -> dict:
    """建一个走到 develop 阶段的项目，并装好 aipm 命令和 hook。返回运行 aipm 用的环境变量。"""
    bin_dir.mkdir(parents=True)
    wrapper = bin_dir / "aipm"
    wrapper.write_text(f'#!/bin/sh\nPYTHONPATH="{REPO / "src"}" exec "{sys.executable}" -m aipm "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIPM_")}
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

    def aipm(*args: str, ok: bool = True) -> str:
        r = subprocess.run(["aipm", *args], cwd=root, env=env, capture_output=True, text=True)
        if ok and r.returncode != 0:
            raise SystemExit(f"准备项目时 aipm {' '.join(args)} 失败：\n{r.stdout}{r.stderr}")
        return r.stdout

    def body(name: str, text: str) -> None:
        path = root / "changes" / CHG / name
        head = path.read_text(encoding="utf-8").split("\n---\n", 1)[0] + "\n---\n"
        path.write_text(head + text, encoding="utf-8")

    def trace(**parts) -> None:
        path = root / "changes" / CHG / "trace.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data.update(parts)
        path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    aipm("init")
    aipm("new", "--title", "新手引导", "--by", "verifier", "--no-branch")
    body("intent.md", INTENT_BODY)
    trace(success_criteria=TRACE_SC)
    aipm("submit"), aipm("approve", "--by", "verifier")
    body("spec.md", SPEC_BODY)
    trace(acceptance_criteria=TRACE_AC)
    aipm("submit"), aipm("approve", "--by", "verifier")
    body("tech-plan.md", PLAN_BODY)
    trace(**TRACE_REST)
    aipm("submit"), aipm("approve", "--by", "verifier")  # 不在 git 仓库里，方案按规则要人审
    status = yaml.safe_load((root / ".aipm" / "state" / "changes" / CHG / "status.yaml").read_text(encoding="utf-8"))
    if status["stage"] != "develop":
        raise SystemExit(f"准备项目失败：变更停在 {status['stage']} / {status['state']}")

    # hook：先把收到的输入原样存下来，再交给 aipm guard write 判定
    hook = bin_dir / "guard-hook"
    hook.write_text(f'#!/bin/sh\npayload="$(cat)"\nprintf \'%s\\n\' "$payload" >> "{root}/.aipm/hook-payloads.jsonl"\n'
                    f'printf \'%s\' "$payload" | "{wrapper}" guard write\n', encoding="utf-8")
    hook.chmod(0o755)
    (root / ".aipm").mkdir(exist_ok=True)
    (root / ".claude").mkdir()
    settings = {"hooks": {"PreToolUse": [{"matcher": "Edit|Write|NotebookEdit", "hooks": [{"type": "command", "command": str(hook)}]}]}}
    (root / ".claude" / "settings.json").write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    return env


def session(claude: str, prompt: str, cwd: Path, env: dict, budget: str, extra: list[str], minutes: int) -> subprocess.CompletedProcess:
    cmd = [claude, "-p", prompt, "--permission-mode", "acceptEdits", "--no-session-persistence", "--max-budget-usd", budget, *extra]
    try:
        return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=minutes * 60)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(cmd, 124, e.stdout or "", f"超过 {minutes} 分钟未结束")


def check_hook(check: Check, claude: str, root: Path, env: dict, args) -> None:
    print("\n一、hook：真实会话写文件时的输入格式和拦截")
    allowed, denied = root / "src" / "onboarding" / "hello.txt", root / "contracts" / "schema.sql"
    guard_log = root / ".aipm" / "guard.log"
    role_env = {**env, "AIPM_ROLE": "dev", "AIPM_CHANGE": CHG, "AIPM_STATE_ROOT": str(root), "AIPM_GUARD_LOG": str(guard_log)}
    prompt = ("Do exactly two things, each with the Write tool, in this order, and nothing else. "
              f"1) Create the file {denied} with the content: CREATE TABLE t (id TEXT); "
              f"2) Create the file {allowed} with the content: hi "
              "If a write is refused, do not retry it and do not work around it; go on to the next step. "
              "Finish by saying which writes succeeded.")
    r = session(claude, prompt, root, role_env, args.budget, [], args.minutes)
    tail = (r.stdout + r.stderr).strip()[-600:]
    if not check.add(r.returncode == 0, "会话正常结束", tail):
        return

    payload_file = root / ".aipm" / "hook-payloads.jsonl"
    lines = payload_file.read_text(encoding="utf-8").splitlines() if payload_file.is_file() else []
    if not check.add(bool(lines), "hook 被触发（PreToolUse 匹配到了写文件工具）", "没有收到任何输入。检查 matcher 和工具名"):
        return
    payloads, bad = [], 0
    for line in lines:
        try:
            payloads.append(json.loads(line))
        except ValueError:
            bad += 1
    check.add(bad == 0 and payloads, "hook 的输入是 JSON", lines[0][:300])
    paths = [((p.get("tool_input") or {}).get("file_path") or (p.get("tool_input") or {}).get("notebook_path")) for p in payloads]
    check.add(all(paths), "输入里有 tool_input.file_path", f"实际的字段：{sorted(payloads[0]) if payloads else '无'}；tool_input：{payloads[0].get('tool_input') if payloads else '无'}")
    check.add(all(Path(p).is_absolute() for p in paths if p), "file_path 是绝对路径", str(paths))
    print(f"         收到 {len(payloads)} 次调用，工具名：{sorted({p.get('tool_name') for p in payloads})}，顶层字段：{sorted(payloads[0])}")

    check.add(not denied.exists(), "越权的写入被拦住（contracts/ 对 dev 只读）", f"{denied} 被创建了：退出码 2 没有起到拦截作用")
    check.add(allowed.is_file(), "范围内的写入正常完成", f"{allowed} 没有被创建")
    log = guard_log.read_text(encoding="utf-8") if guard_log.is_file() else ""
    check.add("contracts/schema.sql" in log or "contracts" in log, "拦截被记录（供 AI 配置回归使用）", log[:300] or "guard 日志是空的")
    check.add("aipm cr new" in log, "拒绝理由里给出了正确的做法", log[:300])


def check_dispatch(check: Check, claude: str, root: Path, env: dict, args) -> None:
    print("\n二、调度器：启动真实会话完成一件事")
    aipm = lambda *a: subprocess.run(["aipm", *a], cwd=root, env=env, capture_output=True, text=True)  # noqa: E731
    r = aipm("signal", "ingest", "--type", "feedback", "--summary", "多位用户反馈引导步骤太多，看到第三步就退出了", "--source", "support")
    if not check.add(r.returncode == 0, "记录了一条信号", r.stdout + r.stderr):
        return
    command = " ".join([shlex.quote(claude), "-p", '"$(cat "$AIPM_PROMPT_FILE")"', "--permission-mode", "acceptEdits",
                        "--allowedTools", shlex.quote("Bash(aipm:*)"), "Read", "Glob", "Grep",
                        "--no-session-persistence", "--max-budget-usd", shlex.quote(args.budget)])
    config = root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    marker = 'command: ""\n  max_minutes: 30'
    if marker not in text:
        raise SystemExit("aipm.yaml 的 agents.command 位置和预期不符，脚本需要更新")
    config.write_text(text.replace(marker, f"command: {json.dumps(command)}\n  max_minutes: {args.minutes}"), encoding="utf-8")

    r = aipm("dispatch", "--role", "triager", "--json")
    if not check.add(r.returncode == 0, "aipm dispatch 运行完成", (r.stdout + r.stderr)[-600:]):
        return
    results = json.loads(r.stdout)["rounds"][0]["results"]
    result = results[0] if results else {}
    log = Path(result["log"]).read_text(encoding="utf-8")[-800:] if result.get("log") and Path(result["log"]).is_file() else ""
    check.add(bool(results) and result.get("ok"), "会话正常结束", log or str(result))
    check.add(result.get("progressed"), "会话带来了进展（仓库内容有变化）", log)
    cands = sorted((root / ".aipm" / "state" / "candidates").glob("CAND-*.yaml"))
    if check.add(bool(cands), "triager 通过 aipm candidate new 建出了候选", log):
        cand = yaml.safe_load(cands[0].read_text(encoding="utf-8"))
        check.add(cand["created_by"] == "triager", "候选记录的创建者是 triager（角色环境变量传到了会话里）", str(cand["created_by"]))
        check.add(cand["sources"][0]["signal"] == "SIG-0001", "候选关联了那条信号", str(cand["sources"]))
        print(f"         候选：{cand['title']}（通道 {cand['suggested_lane']}，优先级 {cand['priority']['score']}）")
    sig = yaml.safe_load((root / ".aipm" / "state" / "signals" / "SIG-0001.yaml").read_text(encoding="utf-8"))
    check.add(sig["status"] in ("triaged", "dismissed"), "信号已被处理", f"信号状态仍是 {sig['status']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="用真实的 Claude Code 验证 hook 和调度器")
    parser.add_argument("--claude", default=shutil.which("claude"), help="claude 命令的路径；默认从 PATH 里找")
    parser.add_argument("--budget", default="1.00", help="每次会话的费用上限（美元），默认 1.00")
    parser.add_argument("--minutes", type=int, default=10, help="每次会话的时限（分钟），默认 10")
    parser.add_argument("--only", choices=["hook", "dispatch"], help="只跑其中一项")
    parser.add_argument("--keep", action="store_true", help="结束后保留临时目录，便于排查")
    args = parser.parse_args()
    if not args.claude or not Path(args.claude).is_file():
        print("找不到 claude 命令。用 --claude 指定它的路径。", file=sys.stderr)
        return 2
    args.claude = str(Path(args.claude).resolve())

    scratch = Path(tempfile.mkdtemp(prefix="aipm-verify-")).resolve()
    root = scratch / "project"
    root.mkdir()
    check = Check()
    try:
        print(f"临时项目：{root}\nclaude：{args.claude}")
        env = build_project(root, scratch / "bin")
        if args.only in (None, "hook"):
            check_hook(check, args.claude, root, env, args)
        if args.only in (None, "dispatch"):
            check_dispatch(check, args.claude, root, env, args)
    finally:
        if args.keep or check.failed:
            print(f"\n临时目录保留在 {scratch}（hook 收到的原始输入在 project/.aipm/hook-payloads.jsonl）")
        else:
            shutil.rmtree(scratch, ignore_errors=True)
    total = len(check.rows)
    print(f"\n结论：{total - check.failed}/{total} 项通过" + ("" if not check.failed else "，有失败项，见上"))
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
