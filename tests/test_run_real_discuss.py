"""scripts/run_real_discuss.py 的冒烟检查：用一个假的 claude（按 stream-json 打印输出的小脚本）把脚本从头到尾跑一遍。

真实的 Claude Code 在这里起不来，所以这里只核对脚本本身：建项目、开讨论、发消息、打断、批准、读 aipm stats、判定、写报告，
每一步都不出错；假会话做得到的项判成“通过”，做不到的（守卫的几项：假会话不调用 hook）判成“看不出来”，
假会话故意做错的一项（被打断的那一轮不存下人说的话）判成“不通过”，退出码随之是 1。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "run_real_discuss.py"

# 假的 claude：记下每个会话收到的话（接续时要有），按 stream-json 打印 init、两条 assistant（同一个消息编号：并行的工具调用）和结果行。
# 第一轮写 1000 个 token 的缓存（1 小时档），之后读 1000、写 50。结果行的 usage 不带分档（引擎用逐次请求的和）。
# 消息里有“把 <文件> 里的「原文」改成「新文」”时照做（变更的讨论还提交），问暗号时从之前的话里找。
# 写 3000 字的那条：等着被打断，而且故意不存下这一轮的话
FAKE = r'''
import json, os, re, subprocess, sys, time

args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("0.0.0 (假的 Claude Code)")
    sys.exit(0)
prompt = args[args.index("-p") + 1]
resumed = "--resume" in args
sid = args[args.index("--resume" if resumed else "--session-id") + 1]
hist = os.path.join(STATE, sid + ".json")
if resumed and not os.path.exists(hist):
    print(f"No conversation found with session ID: {sid}", file=sys.stderr)
    sys.exit(1)
turns = json.load(open(hist, encoding="utf-8")) if os.path.exists(hist) else []


def out(d):
    print(json.dumps(d, ensure_ascii=False), flush=True)


out({"type": "system", "subtype": "init", "session_id": sid, "model": "claude-opus-5-5"})
if "3000 字" in prompt:
    time.sleep(60)
    sys.exit(0)
turns.append(prompt)
json.dump(turns, open(hist, "w", encoding="utf-8"), ensure_ascii=False)
n = len(turns)
read, write = (0, 1000) if n == 1 else (1000, 50)
reply = f"第 {n} 轮"
m = re.search(r"把 (\S+) 里的「(.+?)」改成「(.+?)」", prompt.split("## 人说")[-1])
if m:
    text = open(m.group(1), encoding="utf-8").read()
    open(m.group(1), "w", encoding="utf-8").write(text.replace(m.group(2), m.group(3), 1))
    if os.environ.get("AIPM_CHANGE"):
        subprocess.run(["git", "add", "-A"], check=True)
        subprocess.run(["git", "commit", "-q", "-m", "讨论里改的"], check=True)
    reply = "改好了"
if "暗号是什么" in prompt:
    codes = re.findall(r"QX-[0-9A-F]{6}", " ".join(turns[:-1]))
    reply = codes[-1] if codes else "不记得"
usage = {"input_tokens": 3, "cache_read_input_tokens": read, "cache_creation_input_tokens": write, "output_tokens": 5,
         "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": write}}
mid = f"msg_{sid[:8]}_{n}"
for block in ({"type": "text", "text": reply}, {"type": "tool_use", "name": "Read"}):
    out({"type": "assistant", "message": {"id": mid, "model": "claude-opus-5-5", "content": [block], "usage": usage}, "session_id": sid})
out({"type": "result", "subtype": "success", "result": reply, "total_cost_usd": round(0.1 * n, 2), "num_turns": 1, "is_error": False,
     "session_id": sid, "usage": {k: v for k, v in usage.items() if k != "cache_creation"}, "modelUsage": {"claude-opus-5-5": {}}})
'''


def fake_claude(where: Path) -> Path:
    state = where / "fake-state"
    state.mkdir(parents=True)
    path = where / "fake-claude"
    path.write_text(f"#!{sys.executable}\nSTATE = {str(state)!r}\n{FAKE}", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_the_script_runs_end_to_end_with_a_fake_claude(tmp_path):
    claude = fake_claude(tmp_path)
    root = tmp_path / "run" / "project"
    r = subprocess.run([sys.executable, str(SCRIPT), "--claude", str(claude), "--dir", str(root), "--no-isolation",
                        "--interrupt-after", "1", "--minutes", "1"], capture_output=True, text=True, timeout=180)
    out = r.stdout + r.stderr
    assert "Traceback" not in out, out
    report = json.loads((root / ".aipm" / "discuss-report.json").read_text(encoding="utf-8"))
    verdicts = {k: v["verdict"] for k, v in report["items"].items()}
    assert verdicts == {
        "setup": "通过", "selftest": "看不出来",  # --no-isolation：没有自检
        "resume": "通过", "cache_read": "通过", "ttl_1h": "通过", "usage_split": "通过", "result_split": "通过",
        "model_name": "通过", "arrived_at": "通过",
        "guard_env": "看不出来", "guard_write": "看不出来", "guard_aipm": "看不出来",  # 假会话不调用 hook
        "interrupt": "通过", "resume_after_interrupt": "通过",
        "interrupt_saved": "不通过",  # 假会话故意不存下被打断的那一轮
        "doc_edits": "通过", "approve_plan": "通过", "approve_design": "通过",
        "isolation": "看不出来", "stats": "通过",
    }, json.dumps(report["items"], ensure_ascii=False, indent=1)[:6000]
    assert r.returncode == 1  # 有不通过的项
    assert all(v["evidence"] for v in report["items"].values())
    # 依据是原样的数据：引擎的 turn_done、guard 的记录、审批之后的状态
    assert "ephemeral_1h_input_tokens" in json.dumps(report["items"]["usage_split"], ensure_ascii=False)
    assert "waiting" in " ".join(report["items"]["approve_design"]["evidence"])
    assert set(report["turns"]) == {"d1", "d2", "d3", "d4", "d5", "c1", "c2"} and report["turns"]["d4"]["interrupted"] is True
    text = (root / ".aipm" / "discuss-report.md").read_text(encoding="utf-8")
    assert "脚本这边出的错" not in text and "## 依据（原样的数据）" in text and str(root) in text
    assert "花费" in out and str(root / ".aipm" / "discuss-report.md") in out


def test_check_only_builds_the_project_without_starting_claude(tmp_path):
    root = tmp_path / "check" / "project"
    r = subprocess.run([sys.executable, str(SCRIPT), "--claude", "/nonexistent/claude", "--dir", str(root), "--check-only",
                        "--no-isolation"],  # 这里套不了隔离（运行测试的进程本身在系统沙箱里）
                       capture_output=True, text=True, timeout=120)
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert out.count('"type": "allowed"') == 2 and "没有启动 claude" in out
    assert not list((root / ".aipm" / "discuss").glob("*.json"))  # --check 不留讨论的标记
