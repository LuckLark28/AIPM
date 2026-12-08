"""讨论会话（03-workbench.md 9.3，02-engine.md 第 30 节）和缓存的埋点（9.7，30.8）。

会话一律用假的命令冒充（shell 脚本按 Claude Code 的 stream-json 格式打印几行），不启动真实的 Claude Code。
aipm discuss 作为子进程运行：标准输入、标准输出一行一个 JSON，和客户端用的一样。

- 协议：opened、accepted、output、turn_done、closed 的字段，消息发出和输出到达的时间；第一轮 --session-id，之后 --resume。
- 讨论用 1 小时的缓存保留，后台会话不变（5 分钟）。
- 不带来新权限：agent 不能运行 aipm discuss；会话里只能运行只读的 aipm 命令；只有讨论开着时这个阶段的角色才能改等审批的文档，
  已签名在等重新审查时不行；草稿、候选只能写自己的目录。改了审查过的内容照样作废，走“先签名后重新审查”。
- 拒绝：等重新审查、暂缓、结束、有后台会话在跑、已经有讨论开着、阶段进行中。
- 暂停着（交给人处理）的变更各阶段都能讨论：plan、design、architect 用这个阶段的角色、能改这个阶段的文档；develop 用 architect、
  deploy 用 releaser，只读（什么都不能写、不能提交、不能运行项目配置的命令）。暂缓、因为费用上限暂停的不行。讨论开着时
  恢复、退回、回答、裁决都等它结束，暂缓、取消不等。
- 互斥：讨论开着时调度器不启动这个阶段的角色、不做引擎动作；标记带时限，过期了不算；正常结束时清掉。
- 记账：讨论的花费计入变更的费用上限，到了上限就停下；草稿、候选的先记在项目上，建变更时转过去。
"""
from __future__ import annotations

import fcntl
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from aipm import agents, cachecost, cli, cr, discuss, guard, handoff, history, permissions, reqdoc
from aipm.repo import Project
from conftest import INTENT_BODY
from test_candidate_docs import a_candidate, draft_candidate
from test_deploy import deploying  # noqa: F401
from test_develop import CHG, DevWorkspace, dev, git, started  # noqa: F401
from test_dispatch import AIPM, SRC, planned, use_agents
from test_draft import fill, new_draft, run_json
from test_lanes import repo
from test_maintain import cand
from test_reapproval import awaiting

FAKE_DIR = ".aipm/fake"
# 冒充讨论用的 Claude Code：记下身份和参数，按 stream-json 打印一条初始化、一条回答（带这次请求的缓存用量）、最后的结果。
# 第一轮写 1000 个 token 的缓存，之后每轮读到这 1000 个、只写 50 个。费用按 Claude Code 新版本的做法报告整个会话的累计（每轮 0.25）。
# .aipm/fake/extra.sh 存在时在回答和结果之间执行它（各个测试放自己要会话做的事）
FAKE = r'''
F="$AIPM_STATE_ROOT/.aipm/fake"
echo "$AIPM_ROLE|$AIPM_CHANGE|$AIPM_CANDIDATE|$AIPM_DRAFT|$CLAUDE_CODE_PROMPT_CACHE_TTL|$AIPM_SESSION_ARGS|$PWD|${AIPM_DISCUSSION:+token}" >> "$F/discuss.log"
sid="${AIPM_SESSION_ARGS#* }"
n=$(( $(cat "$F/turns-$sid" 2>/dev/null || echo 0) + 1 ))
echo $n > "$F/turns-$sid"
if [ $n -eq 1 ]; then r=0; w=1000; else r=1000; w=50; fi
printf '{"type":"system","subtype":"init","session_id":"%s"}\n' "$sid"
printf '{"type":"assistant","message":{"id":"msg_%s","content":[{"type":"text","text":"第 %s 轮"}],"usage":{"input_tokens":3,"cache_read_input_tokens":%s,"cache_creation_input_tokens":%s,"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens":%s}}}}\n' "$n" "$n" "$r" "$w" "$w"
printf '{"type":"assistant","message":{"id":"msg_%s","content":[{"type":"tool_use","name":"Read"}],"usage":{"input_tokens":3,"cache_read_input_tokens":%s,"cache_creation_input_tokens":%s,"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens":%s}}}}\n' "$n" "$r" "$w" "$w"
[ -f "$F/extra.sh" ] && . "$F/extra.sh"
cost=$(awk "BEGIN{print 0.25*$n}")
printf '{"type":"result","result":"好","total_cost_usd":%s,"num_turns":1,"is_error":false,"session_id":"%s","usage":{"input_tokens":3,"cache_read_input_tokens":%s,"cache_creation_input_tokens":%s,"output_tokens":10},"modelUsage":{"claude-opus-5-5":{}}}\n' "$cost" "$sid" "$r" "$w"
'''
COMMAND = 'sh "$AIPM_STATE_ROOT/.aipm/fake/discuss.sh" --settings "$AIPM_CLAUDE_SETTINGS" $AIPM_SESSION_ARGS'


def use_discussion(ws, command: str | None = COMMAND, extra: str | None = None, **conf) -> None:
    """讨论用假的命令；conf 改 agents.discussion 的其他项（turn_minutes、idle_minutes、cache_ttl）。"""
    fake = ws.root / FAKE_DIR
    fake.mkdir(parents=True, exist_ok=True)
    (fake / "discuss.sh").write_text(FAKE, encoding="utf-8")
    if extra is not None:
        (fake / "extra.sh").write_text(extra, encoding="utf-8")
    config = ws.root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    if command is not None:
        text = text.replace('  discussion:\n    command: ""', f"  discussion:\n    command: {json.dumps(command)}", 1)
    for key, value in conf.items():
        line = next(l for l in text.splitlines() if l.startswith(f"    {key}:"))
        text = text.replace(line, f"    {key}: {value}", 1)
    config.write_text(text, encoding="utf-8")


def set_agents(ws, key: str, value) -> None:
    config = ws.root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    line = next(l for l in text.splitlines() if l.startswith(f"  {key}:"))
    config.write_text(text.replace(line, f"  {key}: {value}", 1), encoding="utf-8")


def fake_calls(ws) -> list[list[str]]:
    log = ws.root / FAKE_DIR / "discuss.log"
    return [line.split("|") for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []


class Talk:
    """一次 aipm discuss（子进程）。send 发一行，wait 等某种输出。"""

    def __init__(self, ws, target: str, *extra: str, env: dict | None = None):
        environ = {**os.environ, "PYTHONPATH": SRC, **(env or {})}
        self.p = subprocess.Popen([sys.executable, "-m", "aipm", "discuss", target, *extra], cwd=ws.root, env=environ,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.events: list[dict] = []
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.p.stdout:
            e = json.loads(line)
            self.events.append(e)
            self.q.put(e)
        self.q.put(None)

    def send(self, type_: str = "message", **fields) -> None:
        self.p.stdin.write(json.dumps({"type": type_, **fields}, ensure_ascii=False) + "\n")
        self.p.stdin.flush()

    def wait(self, type_: str, timeout: float = 60, **match) -> dict:
        deadline = time.time() + timeout
        while True:
            try:
                e = self.q.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                raise AssertionError(f"{timeout} 秒内没有等到 {type_}：{self.events}") from None
            if e is None:
                raise AssertionError(f"讨论已经结束，没有等到 {type_}：{self.events}\n{self.p.stderr.read()}")
            if e["type"] == type_ and all(e.get(k) == v for k, v in match.items()):
                return e

    def say(self, text: str, mid: str | None = None) -> dict:
        self.send(text=text, **({"id": mid} if mid else {}))
        return self.wait("turn_done", **({"message_id": mid} if mid else {}))

    def end(self) -> int:
        self.send("end")
        return self.p.wait(timeout=60)

    def kill(self) -> None:
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait(timeout=30)


@pytest.fixture
def talks():
    opened: list[Talk] = []
    yield opened
    for t in opened:
        t.kill()


def discussion_events(ws) -> list[dict]:
    return [e for e in history.read(Project(ws.root)) if e["type"] == "discussion"]


def check(ws, target: str) -> tuple[int, dict]:
    """aipm discuss --check（在测试进程里）：能讨论时 allowed，不能时 refused。"""
    code, out = ws.run("discuss", target, "--check")
    return code, json.loads(out.strip().splitlines()[-1])


def hold(ws, target: str, seconds: float = 600, token: str = "t0ken") -> discuss.Marker:
    """在测试进程里拿着讨论的标记，冒充一个开着的讨论。"""
    m = discuss.Marker.acquire(Project(ws.root), target, {"id": "x", "token": token, "kind": "change", "target": target,
                                                          "role": "designer", "stage": "design", "change_id": target,
                                                          "pid": os.getpid(), "started_at": "2026-12-08T00:00:00Z"})
    assert m is not None
    m.refresh(seconds, False)
    return m


def as_session(env: dict):
    """临时设置会话的身份（环境变量），返回恢复用的函数。"""
    saved = {k: os.environ.get(k) for k in env}
    for k, v in env.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    return lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in saved.items()]


@pytest.fixture
def proj(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    repo(tmp_path, monkeypatch)
    return DevWorkspace(tmp_path, capsys)


# ---------- 协议和时间 ----------

def test_a_change_discussion_streams_each_turn_with_times_and_resumes_the_session(ws, talks):
    """由人提出、停在需求阶段的变更：和 planner 讨论。每一轮启动一次命令，第一轮 --session-id，之后 --resume 同一个会话。"""
    use_discussion(ws)
    talk = Talk(ws, CHG)
    talks.append(talk)
    opened = talk.wait("opened")
    assert (opened["kind"], opened["target"], opened["role"], opened["stage"], opened["change_id"]) == ("change", CHG, "planner", "plan", CHG)
    assert opened["protocol"] == discuss.PROTOCOL and opened["cache_ttl"] == "1h" and opened["guarded"] is True
    assert (opened["resumed"], opened["fresh_reason"]) == (False, "first") and opened["turn_minutes"] == 15 and opened["idle_minutes"] == 60
    assert opened["spent_usd"] == 0 and opened["limit_usd"] == 20 and opened["discussion"] and opened["at"]
    # 开着时 aipm status、aipm inbox 都看得到（不含口令）
    code, out = ws.run("status", "--json", "--change", CHG)
    shown = json.loads(out)["changes"][0]["discussion"]
    assert shown["role"] == "planner" and shown["target"] == CHG and "token" not in shown and shown["expires_at"]
    code, out = ws.run("inbox", "--json")
    data = json.loads(out)
    [item] = [i for i in data["items"] if i["change_id"] == CHG]
    assert item["type"] == "plan_discussion" and item["discussion"]["role"] == "planner"
    assert [d["target"] for d in data["discussions"]] == [CHG]

    first = talk.say("引导要不要能跳过？", "a1")
    accepted = next(e for e in talk.events if e["type"] == "accepted" and e["message_id"] == "a1")
    outputs = [e for e in talk.events if e["type"] == "output" and e["message_id"] == "a1"]
    assert [o["seq"] for o in outputs] == list(range(1, len(outputs) + 1))
    assert [o["kind"] for o in outputs] == ["system", "text", "tool", "result"]
    assert outputs[1]["text"] == "第 1 轮" and outputs[2]["text"] == "Read"
    # 时间：发出 ≤ 第一段到达 ≤ 最后一段到达 ≤ 结束，毫秒精度
    assert accepted["sent_at"] == first["sent_at"] <= first["first_output_at"] <= first["last_output_at"] <= first["ended_at"]
    assert first["first_output_at"] == outputs[0]["arrived_at"] and first["last_output_at"] == outputs[-1]["arrived_at"]
    assert cachecost.parse_stamp(first["sent_at"]) and "." in first["sent_at"]
    assert first["ok"] is True and first["exit"] == 0 and first["cost_usd"] == 0.25 and first["resumed"] is False
    assert first["charged_usd"] == 0.25 and first["usage"] == "read" and first["model"] == "claude-opus-5-5"
    # 缓存的埋点：第一次请求写了 1000、读 0，全部是 1 小时档；同一条消息（并行的工具调用）只算一次
    cache = first["cache"]
    assert cache["ttl"] == "1h" and cache["ttl_observed"] == "1h" and cache["requests"] == 1
    assert cache["first"] == {"read": 0, "write": 1000, "write_5m": 0, "write_1h": 1000, "input": 3}
    assert cache["first_request_at"] == outputs[1]["arrived_at"] and cache["request_at"] == [outputs[1]["arrived_at"]]

    second = talk.say("可以跳过，记下来", "a2")
    assert second["resumed"] is True and second["session"] == first["session"] == opened["session"]
    assert second["cost_usd"] == 0.25 and second["charged_usd"] == 0.5  # 报告的是累计，减掉上一轮的
    assert second["cache"]["first"]["read"] == 1000 and second["cache"]["first"]["write"] == 50
    assert talk.end() == 0
    closed = talk.wait("closed")
    assert (closed["reason"], closed["turns"], closed["cost_usd"]) == ("end", 2, 0.5)

    # 会话的身份：这个阶段的角色和变更，讨论的口令；讨论用 1 小时；第一轮 --session-id，第二轮 --resume
    calls = fake_calls(ws)
    sid = first["session"]
    assert [c[:6] for c in calls] == [["planner", CHG, "", "", "1h", f"--session-id {sid}"], ["planner", CHG, "", "", "1h", f"--resume {sid}"]]
    assert all(Path(c[6]).resolve() == ws.work.resolve() and c[7] == "token" for c in calls)
    # 结束：标记清掉，费用计入变更，流转记录有打开、每一轮、关闭
    assert discuss.active(Project(ws.root), CHG) is None
    assert json.loads(ws.run("status", "--json", "--change", CHG)[1])["changes"][0]["discussion"] is None
    assert agents.charged(Project(ws.root), CHG) == 0.5
    events = discussion_events(ws)
    assert [e["event"] for e in events] == ["opened", "turn", "turn", "closed"]
    assert all(e["change"] == CHG and e["kind"] == "change" and e["role"] == "planner" for e in events)
    assert events[1]["sent_at"] == first["sent_at"] and events[1]["cache"]["first"]["write"] == 1000
    transcript = (ws.root / discuss.TRANSCRIPTS / f"{CHG}.jsonl").read_text(encoding="utf-8").splitlines()
    assert any(json.loads(l)["dir"] == "in" for l in transcript) and any(json.loads(l).get("type") == "turn_done" for l in transcript)


def test_a_new_process_resumes_within_the_cache_ttl_unless_asked_for_a_new_session(ws, talks):
    use_discussion(ws)
    talk = Talk(ws, CHG)
    talks.append(talk)
    first = talk.say("第一句")
    assert talk.end() == 0
    again = Talk(ws, CHG)
    talks.append(again)
    opened = again.wait("opened")
    assert opened["resumed"] is True and opened["session"] == first["session"] and opened["fresh_reason"] is None
    assert again.say("接着说")["cost_usd"] == 0.25  # 换了进程也只算这一轮的
    assert again.end() == 0
    fresh = Talk(ws, CHG, "--new")
    talks.append(fresh)
    opened = fresh.wait("opened")
    assert (opened["resumed"], opened["fresh_reason"]) == (False, "asked") and opened["session"] != first["session"]
    assert fresh.end() == 0


def test_bad_lines_are_reported_and_messages_sent_during_a_turn_are_queued(ws, talks):
    use_discussion(ws, extra="sleep 1\n")
    talk = Talk(ws, CHG)
    talks.append(talk)
    talk.wait("opened")
    talk.p.stdin.write("不是 JSON\n")
    talk.p.stdin.flush()
    assert "不是 JSON" in talk.wait("error")["error"]
    talk.send("dance")
    assert "认不出" in talk.wait("error")["error"]
    talk.send("ping")
    talk.wait("pong")
    talk.send("interrupt")
    assert "没有进行中" in talk.wait("error")["error"]
    talk.send(text="一", id="m1")
    talk.wait("accepted", message_id="m1")
    talk.send(text="二", id="m2")  # 第一轮还在进行：排队，等它结束后发出
    assert talk.wait("turn_done", message_id="m1")["ok"]
    assert talk.wait("turn_done", message_id="m2")["resumed"] is True
    assert talk.end() == 0


def test_a_turn_can_be_interrupted_and_has_its_own_time_limit(ws, talks):
    use_discussion(ws, extra="sleep 30\n", turn_minutes=0.05)
    talk = Talk(ws, CHG)
    talks.append(talk)
    talk.wait("opened")
    talk.send(text="慢慢想", id="m1")
    talk.wait("output", message_id="m1")
    talk.send("interrupt")
    done = talk.wait("turn_done", message_id="m1")
    assert done["interrupted"] is True and done["ok"] is False and done["exit"] is None and not done["timed_out"]
    done = talk.say("再想", "m2")  # 一轮的时限 3 秒
    assert done["timed_out"] is True and done["ok"] is False and not done["interrupted"]
    assert talk.end() == 0


# ---------- 缓存的保留时长：讨论 1 小时，后台会话不变 ----------

BACKGROUND = r'''
echo "$AIPM_ROLE|$CLAUDE_CODE_PROMPT_CACHE_TTL" >> "$AIPM_STATE_ROOT/.aipm/fake/background.log"
printf '{"type":"assistant","message":{"id":"msg_1","content":[{"type":"text","text":"x"}],"usage":{"input_tokens":3,"cache_read_input_tokens":0,"cache_creation_input_tokens":800,"cache_creation":{"ephemeral_5m_input_tokens":800,"ephemeral_1h_input_tokens":0}}}}\n'
printf '{"type":"result","result":"x","total_cost_usd":0.1,"num_turns":1,"is_error":false,"usage":{"input_tokens":3,"cache_read_input_tokens":0,"cache_creation_input_tokens":800,"output_tokens":1},"modelUsage":{"claude-opus-5-5":{}}}\n'
'''


def test_discussions_use_1h_while_background_sessions_keep_5m(ws, talks):
    fake = ws.root / FAKE_DIR
    fake.mkdir(parents=True, exist_ok=True)
    (fake / "bg.sh").write_text(BACKGROUND, encoding="utf-8")
    command = 'CLAUDE_CODE_PROMPT_CACHE_TTL=5m sh "$AIPM_STATE_ROOT/.aipm/fake/bg.sh" --settings "$AIPM_CLAUDE_SETTINGS" $AIPM_SESSION_ARGS'
    config = ws.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace('  command: ""\n  max_minutes: 30',
                                                                 f"  command: {json.dumps(command)}\n  max_minutes: 30", 1), encoding="utf-8")
    use_discussion(ws, command=None)  # 讨论没有单独配置命令：从 agents.command 推出来
    project = Project(ws.root)
    derived = discuss.command_for(project, discuss.settings(project))
    assert derived.startswith("CLAUDE_CODE_PROMPT_CACHE_TTL=1h sh ") and agents.settings(project)["command"] == command
    # 后台会话：设计阶段由调度器启动 designer，命令原样（5 分钟）
    ws.to_design()
    code, out = ws.run("dispatch", "--json")
    assert code == 0, out
    assert ["designer", "5m"] in [l.split("|") for l in (fake / "background.log").read_text(encoding="utf-8").splitlines()]
    [session] = [e for e in history.read(project) if e["type"] == "session" and e.get("role") == "designer"]
    assert session["cache"]["ttl"] == "5m" and session["cache"]["ttl_observed"] == "5m"
    assert session["cache"]["first"]["write_5m"] == 800 and session["started_at"] and session["ended_at"]
    # 讨论：同一个脚本，保留时长换成 1 小时
    did = new_draft(ws)
    talk = Talk(ws, did)
    talks.append(talk)
    assert talk.wait("opened")["cache_ttl"] == "1h"
    assert talk.say("看看草稿")["cache"]["ttl"] == "1h"
    assert talk.end() == 0
    assert (fake / "background.log").read_text(encoding="utf-8").splitlines()[-1] == "planner|1h"
    # 写错了不开
    use_discussion(ws, command=None, cache_ttl="30m")
    code, out = ws.run("discuss", did, "--check")
    assert code == 2 and "cache_ttl" in out


# ---------- 不带来新权限 ----------

def test_agents_cannot_open_a_discussion(ws):
    use_discussion(ws)
    code, out = ws.run_as("planner", "discuss", CHG)
    assert code == 2 and "只能由人执行" in out
    restore = as_session({"AIPM_ROLE": "planner", "AIPM_CHANGE": CHG})
    try:
        code, out = ws.run("guard", "bash", "--command", f"aipm discuss {CHG}")
    finally:
        restore()
    assert code == 2
    assert not any(k[0] == "discuss" for k in guard.AGENT_AIPM) and not discussion_events(ws)


def test_the_session_may_run_only_read_only_aipm_commands(ws, talks):
    script = (f'{AIPM} submit --change {CHG} >/dev/null 2>&1; echo "submit=$?" >> "$F/aipm.log"\n'
              f'{AIPM} approve --change {CHG} --by alice >/dev/null 2>&1; echo "approve=$?" >> "$F/aipm.log"\n'
              f'{AIPM} open-question resolve Q-1 --change {CHG} --text x >/dev/null 2>&1; echo "resolve=$?" >> "$F/aipm.log"\n'
              f'{AIPM} status --change {CHG} --json >/dev/null 2>&1; echo "status=$?" >> "$F/aipm.log"\n'
              f'{AIPM} open-question list --change {CHG} --json >/dev/null 2>&1; echo "list=$?" >> "$F/aipm.log"\n')
    ws.to_plan_filled()
    use_discussion(ws, extra=script)
    talk = Talk(ws, CHG)
    talks.append(talk)
    assert talk.say("交了吧")["ok"]
    assert talk.end() == 0
    codes = dict(l.split("=") for l in (ws.root / FAKE_DIR / "aipm.log").read_text(encoding="utf-8").splitlines())
    assert codes == {"submit": "2", "approve": "2", "resolve": "2", "status": "0", "list": "0"}
    assert ws.status()["state"] == "in_progress"  # 讨论里没有交、没有批
    # Bash 的守卫同样只放行只读的
    project = Project(ws.root)
    who = guard.Who(project, "planner", CHG, None, ws.work, ws.work, discussion=True)
    assert guard.decide_bash(who, f"aipm submit --change {CHG}") and guard.decide_bash(who, f"aipm task done T-01 --change {CHG}")
    assert guard.decide_bash(who, f"aipm status --change {CHG}") is None
    assert guard.decide_bash(guard.Who(project, "planner", CHG, None, ws.work, ws.work), f"aipm submit --change {CHG}") is None


def test_only_a_live_discussion_lets_the_stage_role_edit_a_document_awaiting_approval(ws):
    ws.to_plan_filled()
    assert ws.run("submit")[0] == 0
    assert (ws.status()["stage"], ws.status()["state"]) == ("plan", "awaiting_approval")
    project = Project(ws.root)
    intent = ws.dir / "intent.md"

    def write(role="planner", discussion=None, target=intent) -> bool:
        return permissions.decide(project, ws.work, role, CHG, None, target, discussion=discussion).allowed

    assert not write() and not write(discussion=False)  # 后台会话照旧：文档已冻结
    assert write(discussion=True)
    assert not write("designer", True) and not write("reviewer", True)  # 别的角色不行
    assert not write(discussion=True, target=ws.root / "aipm.yaml")  # 角色本来不能写的照样不能写
    # hook 的入口：口令对得上、讨论开着才算
    m = hold(ws, CHG, token="right")
    restore = as_session({"AIPM_ROLE": "planner", "AIPM_CHANGE": CHG, "AIPM_WORK_ROOT": str(ws.work), "AIPM_DISCUSSION": "right"})
    try:
        assert ws.run("guard", "write", "--path", str(intent))[0] == 0
        os.environ["AIPM_DISCUSSION"] = "wrong"
        code, out = ws.run("guard", "write", "--path", str(intent))
        assert code == 2 and "结束或过期" in out
        assert ws.run("guard", "bash", "--command", "ls")[0] == 2
        os.environ["AIPM_DISCUSSION"] = "right"
        m.refresh(-1, False)  # 过期了：和结束一样
        assert ws.run("guard", "write", "--path", str(intent))[0] == 2
        assert ws.run("guard", "read", "--path", str(intent))[0] == 2
    finally:
        restore()
        m.release()


def test_draft_and_candidate_discussions_write_only_their_own_dir(ws):
    project = Project(ws.root)
    did, other = new_draft(ws), new_draft(ws, "支付")
    folder = ws.root / reqdoc.DRAFTS / did

    def write(target: Path, role="planner", change=None, draft=did) -> bool:
        return permissions.decide(project, folder, role, change, None, target, draft=draft, discussion=True).allowed

    assert write(folder / "intent.md") and write(folder / "trace.yaml") and write(Path("/tmp/scratch.txt"))
    for target in (folder / "draft.yaml", folder / "notes.md", ws.root / reqdoc.DRAFTS / other / "intent.md", ws.root / "aipm.yaml",
                   ws.root / "src" / "app.py", ws.dir / "intent.md", ws.root / ".aipm" / "candidates" / "CAND-0001" / "intent.md"):
        assert not write(target), target
    assert not write(folder / "intent.md", role="designer") and not write(folder / "intent.md", change=CHG)
    assert not write(folder / "intent.md", draft="../D-0002")
    # 读：主检出只读，别的草稿读不到
    who = guard.Who(project, "planner", None, None, folder, folder, draft=did, discussion=True)
    assert guard.decide_read(who, "Read", {"file_path": str(ws.root / "aipm.yaml")}) is None
    assert guard.decide_read(who, "Read", {"file_path": str(ws.root / reqdoc.DRAFTS / other / "intent.md")})
    # 候选：沿用起草它的 planner 的规则（第 28 节），讨论里还能交自己的文档
    cid = a_candidate(ws)
    work = reqdoc.prepare_work_dir(project, cid)
    assert permissions.decide(project, work, "planner", None, None, work / "intent.md", candidate=cid, discussion=True).allowed
    assert not permissions.decide(project, work, "planner", None, None, folder / "intent.md", candidate=cid, discussion=True).allowed
    assert guard.discussion_allows(["candidate", "draft", cid], cid) and not guard.discussion_allows(["candidate", "approve", cid], cid)
    assert not guard.discussion_allows(["candidate", "draft", "CAND-9999"], cid)


def test_an_edit_in_the_discussion_voids_the_review_and_approval_goes_through_rereview(tmp_path, monkeypatch, capsys, talks):
    """design 等审批、spec 审查过：讨论里 designer 改了 spec，审查照常作废；人批准时先签名，等重新审查（16.1），不开口子。"""
    ws = awaiting(tmp_path, monkeypatch, capsys, "design")
    script = ('sed -i.bak "s/共三步/共五步/" "changes/$AIPM_CHANGE/spec.md" && rm -f "changes/$AIPM_CHANGE/spec.md.bak" && '
              'git add -A && git commit -q -m "讨论里改了 spec"\n')
    use_discussion(ws, extra=script)
    # 讨论开着时这个阶段的角色可以改 spec（只看守卫的判断，假的会话不经过 hook）
    project = Project(ws.root)
    assert permissions.decide(project, ws.work, "designer", CHG, None, ws.dir / "spec.md", discussion=True).allowed
    talk = Talk(ws, CHG)
    talks.append(talk)
    assert talk.wait("opened")["role"] == "designer"
    code, out = ws.run("approve", "--by", "alice")
    assert code == 2 and "讨论开着" in out  # 讨论开着时不审批
    assert talk.say("改成五步")["ok"]
    assert talk.end() == 0
    assert "共五步" in (ws.dir / "spec.md").read_text(encoding="utf-8")
    assert ws.check()["D4"]["status"] == "fail"  # 审查之后内容变了
    code, out = ws.run("approve", "--by", "alice", "--json")
    assert code == 0, out
    s = ws.status()
    assert (s["state"], s["rereview"]["state"]) == ("awaiting_approval", "waiting")  # 先签名，等重新审查
    # 等重新审查时：不能讨论，守卫也不放行改文档
    code, data = check(ws, CHG)
    assert code == 2 and data["type"] == "refused" and "重新审查" in data["reason"]
    assert not permissions.decide(project, ws.work, "designer", CHG, None, ws.dir / "spec.md", discussion=True).allowed


# ---------- 拒绝 ----------

def test_refused_while_suspended_finished_or_mid_stage(ws):
    use_discussion(ws)
    code, data = check(ws, CHG)
    assert code == 0 and data["type"] == "allowed" and data["role"] == "planner"
    assert not discussion_events(ws) and discuss.active(Project(ws.root), CHG) is None  # --check 不留标记、不记流转
    assert ws.run("suspend", "--reason", "先停一下", "--by", "alice", "--change", CHG)[0] == 0
    code, data = check(ws, CHG)
    assert code == 2 and "暂缓" in data["reason"] and data["protocol"] == discuss.PROTOCOL
    assert ws.run("resume", "--reason", "继续", "--by", "alice", "--change", CHG)[0] == 0
    assert check(ws, CHG)[0] == 0
    ws.to_design()  # design 进行中：由调度器启动 designer 推进
    code, data = check(ws, CHG)
    assert code == 2 and "进行中" in data["reason"]
    assert ws.run("cancel", "--reason", "不做了", "--by", "alice", "--change", CHG)[0] == 0
    code, data = check(ws, CHG)
    assert code == 2 and "取消" in data["reason"]
    code, out = ws.run("discuss", "CHG-0099", "--check")
    assert code == 2 and "没有变更" in out
    code, out = ws.run("discuss", "foo", "--check")
    assert code == 2 and "认不出" in out


def test_refused_without_the_engine_guard(ws):
    use_discussion(ws, command='sh "$AIPM_STATE_ROOT/.aipm/fake/discuss.sh"')
    code, data = check(ws, CHG)
    assert code == 2 and "AIPM_CLAUDE_SETTINGS" in data["reason"]


# ---------- 互斥 ----------

def test_no_discussion_while_a_session_or_engine_action_runs_and_no_second_discussion(ws, talks):
    use_discussion(ws)
    lock_dir = ws.root / agents.LOCAL_DIR / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / f"{CHG}_planner_plan.lock").open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write(json.dumps({"key": f"{CHG}:planner:plan", "role": "planner"}))
        lock.flush()
        code, data = check(ws, CHG)
        assert code == 2 and "会话或引擎的动作" in data["reason"]
        fcntl.flock(lock, fcntl.LOCK_UN)
    with agents.engine_lock(Project(ws.root), agents.Job(f"{CHG}:engine:start", "engine", None, CHG, ws.root, "x")) as held:
        assert held
        assert check(ws, CHG)[0] == 2
    assert check(ws, CHG)[0] == 0
    talk = Talk(ws, CHG)
    talks.append(talk)
    talk.wait("opened")
    code, data = check(ws, CHG)
    assert code == 2 and "已经有一个讨论开着" in data["reason"]
    assert talk.end() == 0


def test_the_dispatcher_leaves_the_change_alone_while_a_discussion_is_open(ws):
    ws.to_design()
    use_agents(ws, {"designer": "true"})
    assert [j[1] for j in planned(ws)] == ["designer"]
    project = Project(ws.root)
    m = hold(ws, CHG)
    try:
        assert planned(ws) == []
        code, out = ws.run("dispatch", "--dry-run", "--json")
        assert any("讨论" in w["reason"] for w in json.loads(out)["rounds"][0]["waiting"])
        job = agents.Job(f"{CHG}:designer:design", "agent", "designer", CHG, ws.work, "x")
        assert "讨论" in agents.launch(project, job)["skipped"]
        assert "讨论" in cli._engine_action(project, agents.Job(f"{CHG}:engine:start", "engine", None, CHG, ws.root, "x", action="start"))["skipped"]
        # 待办箱：讨论开着时调度器不代执行这个变更的
        outbox = ws.work / agents.OUTBOX
        outbox.parent.mkdir(parents=True, exist_ok=True)
        outbox.write_text(json.dumps({"argv": ["status"], "role": "designer", "change": CHG}) + "\n", encoding="utf-8")
        assert agents.drain(project, lambda argv: (0, "")) == [] and outbox.is_file()
        # 标记过期了就不算：调度器照常
        m.refresh(-1, False)
        assert discuss.active(project, CHG) is None
        assert [j[1] for j in planned(ws)] == ["designer"]
    finally:
        m.release()
        (ws.work / agents.OUTBOX).unlink(missing_ok=True)
    assert discuss.active(project, CHG) is None and not (ws.root / discuss.MARKERS / f"{CHG}.json").exists()


def test_the_marker_expires_by_itself(ws, talks):
    project = Project(ws.root)
    folder = ws.root / discuss.MARKERS
    folder.mkdir(parents=True, exist_ok=True)
    # 进程没了（锁随之释放）：留下的内容不算
    (folder / f"{CHG}.lock").write_text("", encoding="utf-8")
    (folder / f"{CHG}.json").write_text(json.dumps({"target": CHG, "expires": time.time() + 600}), encoding="utf-8")
    assert discuss.active(project, CHG) is None
    # 拿着锁、还没写下内容：算开着
    with (folder / f"{CHG}.lock").open("a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        (folder / f"{CHG}.json").unlink()
        assert discuss.active(project, CHG)["starting"] is True
        fcntl.flock(f, fcntl.LOCK_UN)
    # 没有新消息：空闲的时限到了自己关掉（ping 不算活动）
    use_discussion(ws, idle_minutes=0.03)
    talk = Talk(ws, CHG)
    talks.append(talk)
    talk.wait("opened")
    talk.send("ping")
    closed = talk.wait("closed", timeout=30)
    assert closed["reason"] == "idle" and talk.p.wait(timeout=30) == 0
    assert discuss.active(project, CHG) is None and not (folder / f"{CHG}.json").exists()


def test_human_commands_wait_for_the_discussion_to_end(proj):
    use_discussion(proj)
    did = new_draft(proj)
    fill(proj, did)
    m = hold(proj, did)
    try:
        code, out = proj.run("draft", "discard", did)
        assert code == 2 and "讨论开着" in out
        code, out = proj.run("new", "--draft", did)
        assert code == 2 and "讨论开着" in out
        code, data = run_json(proj, "draft", "list")
        assert data["drafts"][0]["discussion"]["target"] == did
    finally:
        m.release()
    assert run_json(proj, "draft", "list")[1]["drafts"][0]["discussion"] is None


# ---------- 暂停着的变更（交给人处理，02-engine.md 30.2、30.5） ----------

def pause(ws, gate: str = handoff.MERGE, quote: str = "src/a.py 冲突") -> None:
    handoff.pause(Project(ws.root), CHG, "测试：合并冲突", gate=gate, quote=quote,
                  commands=[f"aipm develop merge --change {CHG}", f"aipm resume --change {CHG} --reason \"<怎么解决的>\""])


def offered(ws) -> dict:
    """aipm status --json 里这个变更的 discuss：现在能不能开讨论、和谁、是不是只读。"""
    code, out = ws.run("status", "--json", "--change", CHG)
    assert code == 0, out
    return json.loads(out)["changes"][0]["discuss"]


def configure_commands(ws, **by_role: list[str]) -> None:
    """agents.bash 里给角色配命令（项目配置的命令：测试、构建、检查……）。"""
    config = ws.root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    for role, cmds in by_role.items():
        line = f"    {role}: {json.dumps(cmds, ensure_ascii=False)}"
        old = next((l for l in text.splitlines() if l.startswith(f"    {role}: []")), None)  # 模板里已经有这个角色（空的）
        text = text.replace(old, line, 1) if old else text.replace("  bash:\n", f"  bash:\n{line}\n", 1)
    config.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("stage, role, doc", [("plan", "planner", "intent.md"), ("design", "designer", "spec.md"),
                                              ("architect", "architect", "tech-plan.md")])
def test_a_paused_plan_design_or_architect_is_discussed_with_the_stage_role_who_may_edit_its_document(ws, stage, role, doc):
    {"plan": lambda: None, "design": ws.to_design, "architect": ws.to_architect}[stage]()
    use_discussion(ws)
    if stage != "plan":
        assert "进行中" in check(ws, CHG)[1]["reason"]  # 进行中照旧：由调度器启动的角色推进
    pause(ws)
    code, data = check(ws, CHG)
    assert code == 0 and (data["role"], data["stage"], data["read_only"]) == (role, stage, False)
    assert offered(ws) == {"allowed": True, "role": role, "stage": stage, "read_only": False, "reason": None}
    project = Project(ws.root)

    def write(discussion, who=role) -> bool:
        return permissions.decide(project, ws.work, who, CHG, None, ws.dir / doc, discussion=discussion).allowed

    assert not write(None) and not write(False)  # 后台会话照旧：暂停着，文档冻结
    assert write(True)  # 讨论开着时这个阶段的角色可以改
    assert not write(True, "reviewer")
    # 人主动暂缓之后：不能讨论，守卫也不放行
    assert ws.run("suspend", "--reason", "先停一下", "--by", "alice", "--change", CHG)[0] == 0
    code, data = check(ws, CHG)
    assert code == 2 and "暂缓" in data["reason"] and not write(True)
    assert offered(ws)["allowed"] is False


def test_a_paused_develop_is_discussed_with_the_architect_read_only(started, monkeypatch, talks):
    ws = started
    use_discussion(ws)
    configure_commands(ws, architect=["make lint"])
    code, data = check(ws, CHG)
    assert code == 2 and "没有可以讨论的角色" in data["reason"]  # develop 进行中照旧不能讨论
    project = Project(ws.root)
    plan = ws.dir / "tech-plan.md"
    unit = next(p for p in project.worktrees_root.joinpath(CHG).iterdir() if p.name != "change")
    # architect 平常能写的：有已采纳、待落实的 L1、L2 变更请求时，develop 阶段改变更工作区里的 tech-plan
    monkeypatch.setattr(cr, "accepted_level", lambda change: 2)

    def write(target: Path, discussion=None) -> bool:
        return permissions.decide(project, ws.work, "architect", CHG, None, target, discussion=discussion).allowed

    def who(discussion=None) -> guard.Who:
        return guard.Who(project, "architect", CHG, None, ws.work, ws.work, discussion=discussion)

    assert write(plan)
    assert guard.decide_bash(who(), "git commit -m x") is None and guard.decide_bash(who(), "make lint") is None
    pause(ws)
    code, data = check(ws, CHG)
    assert code == 0 and (data["role"], data["stage"], data["read_only"]) == ("architect", "develop", True)
    assert offered(ws) == {"allowed": True, "role": "architect", "stage": "develop", "read_only": True, "reason": None}
    assert write(plan)  # 讨论之外照旧
    # 讨论里什么都不能写：变更的工作区、主检出、单元的工作区、项目之外；只有系统临时目录可以
    for target in (plan, ws.dir / "notes.md", ws.work / "src" / "app.py", ws.root / "aipm.yaml", ws.root / "src" / "app.py",
                   unit / "src" / "app.py", Path.home() / "aipm-scratch.txt"):
        assert not write(target, True), target
    assert "只读" in permissions.decide(project, ws.work, "architect", CHG, None, plan, discussion=True).reason
    assert write(Path(tempfile.gettempdir()) / "aipm-scratch.txt", True)
    assert not permissions.decide(project, unit, "architect", CHG, None, unit / "src" / "app.py", discussion=True).allowed
    # Bash：不能提交、不能运行项目配置的命令；只读的 git、aipm 命令照常
    assert "只读" in guard.decide_bash(who(True), "git commit -m x")
    assert guard.decide_bash(who(True), "git add -A") and guard.decide_bash(who(True), "make lint")
    assert guard.decide_bash(who(True), "git status") is None and guard.decide_bash(who(True), "git log --oneline") is None
    assert guard.decide_bash(who(True), f"aipm status --change {CHG}") is None
    # hook 的入口：口令对得上、讨论开着，照样只读
    m = hold(ws, CHG, token="right")
    restore = as_session({"AIPM_ROLE": "architect", "AIPM_CHANGE": CHG, "AIPM_WORK_ROOT": str(ws.work), "AIPM_DISCUSSION": "right"})
    try:
        code, out = ws.run("guard", "write", "--path", str(plan))
        assert code == 2 and "只读" in out
        assert ws.run("guard", "bash", "--command", "git commit -m x")[0] == 2
        assert ws.run("guard", "bash", "--command", "git status")[0] == 0
    finally:
        restore()
        m.release()
    # 第一轮的提示词：写明只读、暂停的记录和分工
    prompt = discuss.first_prompt(project, discuss.resolve(project, CHG), "怎么办")
    assert "这次讨论只读" in prompt and "测试：合并冲突" in prompt and "src/a.py 冲突" in prompt
    assert f"aipm develop merge --change {CHG}" in prompt and "只能由人在讨论之外" in prompt
    assert "等重新审查通过才生效" not in prompt
    # 讨论开着时人暂缓了：下一轮之前发现，讨论结束
    talk = Talk(ws, CHG)
    talks.append(talk)
    opened = talk.wait("opened")
    assert (opened["role"], opened["read_only"], opened["paused"]) == ("architect", True, True)
    assert ws.run("suspend", "--reason", "先停一下", "--by", "alice", "--change", CHG)[0] == 0
    talk.send(text="继续说")
    assert "暂缓" in talk.wait("error")["error"]
    assert talk.wait("closed")["reason"] == "no_longer_allowed"


def test_a_paused_deploy_is_discussed_with_the_releaser_read_only(deploying):
    ws = deploying
    use_discussion(ws)
    configure_commands(ws, releaser=["make release-check"])
    project = Project(ws.root)
    plan = ws.dir / "deploy-plan.yaml"

    def write(target: Path = plan, discussion=None) -> bool:
        return permissions.decide(project, ws.work, "releaser", CHG, None, target, discussion=discussion).allowed

    def who(discussion=None) -> guard.Who:
        return guard.Who(project, "releaser", CHG, None, ws.work, ws.work, discussion=discussion)

    # releaser 平常（deploy 进行中）能写发布方案、提交、运行配置的命令
    assert write() and guard.decide_bash(who(), "git commit -m x") is None
    assert guard.decide_bash(who(), "make release-check") is None
    pause(ws, gate="健康探测", quote="/health 返回 500")
    code, data = check(ws, CHG)
    assert code == 0 and (data["role"], data["stage"], data["read_only"]) == ("releaser", "deploy", True)
    for target in (plan, ws.work / "scripts" / "release.sh", ws.root / "aipm.yaml", Path.home() / "aipm-scratch.txt"):
        assert not write(target, True), target
    assert write(Path(tempfile.gettempdir()) / "aipm-scratch.txt", True)
    assert "只读" in guard.decide_bash(who(True), "git commit -m x")
    assert guard.decide_bash(who(True), "make release-check")
    assert guard.decide_bash(who(True), "git diff HEAD~1") is None
    prompt = discuss.first_prompt(project, discuss.resolve(project, CHG), "怎么办")
    assert "这次讨论只读" in prompt and "/health 返回 500" in prompt and "健康探测" in prompt


def test_a_change_paused_for_its_cost_limit_is_not_discussed_until_resumed(ws):
    use_discussion(ws)
    ws.to_design()
    pause(ws, gate=handoff.COST, quote="费用到了上限")
    code, data = check(ws, CHG)
    assert code == 2 and "上限" in data["reason"] and f"aipm resume --change {CHG}" in data["reason"]
    assert ws.status()["state"] == "blocked"  # --check 只看不做
    assert offered(ws)["allowed"] is False and offered(ws)["role"] == "designer"
    project = Project(ws.root)
    assert not permissions.decide(project, ws.work, "designer", CHG, None, ws.dir / "spec.md", discussion=True).allowed
    assert ws.run("resume", "--reason", "值得继续", "--by", "alice", "--change", CHG)[0] == 0
    pause(ws)
    assert check(ws, CHG)[0] == 0


def test_agents_still_cannot_open_a_discussion_on_a_paused_change(started):
    use_discussion(started)
    pause(started)
    code, out = started.run_as("architect", "discuss", CHG)
    assert code == 2 and "只能由人执行" in out
    assert not discussion_events(started)


def test_while_a_paused_change_is_discussed_only_suspend_and_cancel_do_not_wait(ws):
    """讨论开着时：恢复、退回、回答上报的问题、裁决、改通道都会让变更离开暂停或改变它，等讨论结束；暂缓、取消随时能做。"""
    use_discussion(ws)
    ws.to_design()
    pause(ws)
    m = hold(ws, CHG)
    try:
        for argv in (("resume", "--reason", "好了", "--by", "alice"),
                     ("regress", "--to", "plan", "--reason", "重来", "--by", "alice"),
                     ("answer", "Q-1", "--text", "用方案一", "--by", "alice"),
                     ("cr", "resolve", "CR-001", "--accept", "--reason", "同意", "--by", "alice"),
                     ("lane", "set", "critical", "--reason", "风险高", "--by", "alice")):
            code, out = ws.run(*argv, "--change", CHG)
            assert code == 2 and "讨论开着" in out, (argv, out)
        assert (ws.status()["stage"], ws.status()["state"]) == ("design", "blocked")
        code, out = ws.run("suspend", "--reason", "先停一下", "--by", "alice", "--change", CHG)
        assert code == 0, out
        code, out = ws.run("resume", "--reason", "继续", "--by", "alice", "--change", CHG)
        assert code == 2 and "讨论开着" in out  # 从暂缓恢复也等
        code, out = ws.run("cancel", "--reason", "不做了", "--by", "alice", "--change", CHG)
        assert code == 0, out
    finally:
        m.release()
    assert ws.status()["state"] == "cancelled"


def test_the_inbox_offers_the_discussion_with_its_role(started):
    use_discussion(started)
    pause(started)
    code, out = started.run("inbox", "--json")
    assert code == 0, out
    [item] = [i for i in json.loads(out)["items"] if i["change_id"] == CHG]
    assert item["discuss"] == {"allowed": True, "role": "architect", "stage": "develop", "read_only": True, "reason": None}
    code, out = started.run("status", "--change", CHG)
    assert f"aipm discuss {CHG}（architect，只读）" in out


# ---------- 记账 ----------

def test_discussion_cost_counts_toward_the_change_limit_and_stops_the_discussion(ws, talks):
    use_discussion(ws)
    set_agents(ws, "max_cost_usd_per_change", 0.4)
    talk = Talk(ws, CHG)
    talks.append(talk)
    assert talk.wait("opened")["limit_usd"] == 0.4
    assert talk.say("一")["charged_usd"] == 0.25
    assert talk.say("二")["charged_usd"] == 0.5
    assert "上限" in talk.wait("error")["error"]
    assert talk.wait("closed")["reason"] == "over_budget"
    assert talk.p.wait(timeout=30) == 1
    s = ws.status()
    assert s["state"] == "blocked" and "费用" in s["blocked_reason"]  # 和调度器一样暂停，等人决定
    code, data = check(ws, CHG)
    assert code == 2


def test_draft_discussion_cost_is_kept_on_the_project_and_moves_to_the_change(proj, talks):
    use_discussion(proj)
    did = new_draft(proj)
    talk = Talk(proj, did)
    talks.append(talk)
    opened = talk.wait("opened")
    assert (opened["kind"], opened["role"], opened["draft"]) == ("draft", "planner", did)
    assert Path(opened["cwd"]).resolve() == (proj.root / reqdoc.DRAFTS / did).resolve()
    assert talk.say("帮我写")["charged_usd"] == 0.25
    assert talk.end() == 0
    calls = fake_calls(proj)
    assert calls[0][:5] == ["planner", "", "", did, "1h"]
    project = Project(proj.root)
    state = agents.load_state(project)
    assert state["_cost"]["project"] == 0.25 and list(state["_draft_cost"].values())[0]["usd"] == 0.25
    assert run_json(proj, "draft", "list")[1]["drafts"][0]["cost_usd"] == 0.25
    events = discussion_events(proj)
    assert all(e["subject"] == did and "change" not in e and e["kind"] == "draft" for e in events)
    fill(proj, did)
    code, data = run_json(proj, "new", "--draft", did)
    assert code == 0, data
    assert data["cost_moved_usd"] == 0.25
    state = agents.load_state(project)
    assert state["_cost"]["project"] == 0 and state["_cost"][CHG] == 0.25 and not state["_draft_cost"]
    assert agents.charged(project, CHG) == 0.25
    code, out = proj.run("verify")
    assert code == 0, out


def test_draft_discussion_stops_at_the_limit(ws, talks):
    use_discussion(ws)
    set_agents(ws, "max_cost_usd_per_change", 0.2)
    did = new_draft(ws)
    talk = Talk(ws, did)
    talks.append(talk)
    talk.say("一")
    assert talk.wait("closed")["reason"] == "over_budget" and talk.p.wait(timeout=30) == 1
    code, data = check(ws, did)
    assert code == 2 and "上限" in data["reason"]


def test_candidate_discussion_hands_in_through_the_engine_and_charges_the_candidate(ws, talks):
    cid = a_candidate(ws)
    assert draft_candidate(ws, cid)[0] == 0
    script = ('sed -i.bak "s/首周留存/首月留存/" intent.md && rm -f intent.md.bak && '
              f'{AIPM} candidate draft "$AIPM_CANDIDATE" --lane feature --reason "讨论后改了" >> "$F/aipm.log" 2>&1\n')
    use_discussion(ws, extra=script)
    talk = Talk(ws, cid)
    talks.append(talk)
    opened = talk.wait("opened")
    assert (opened["kind"], opened["role"], opened["candidate"]) == ("candidate", "planner", cid)
    code, out = ws.run("candidate", "approve", cid)
    assert code == 1 and "讨论开着" in out  # 批量批准：这一个没批，什么都没建
    done = talk.say("留存看一个月")
    assert done["ok"] and done["charged_usd"] == 0.25
    assert talk.end() == 0
    assert fake_calls(ws)[0][:5] == ["planner", "", cid, "", "1h"]
    stored = reqdoc.candidate_docset(Project(ws.root), cand(ws, cid)).read("intent.md")
    assert "首月留存" in stored  # 存下的是核对过的新版本
    state = agents.load_state(Project(ws.root))
    assert state["_candidate_cost"][cid]["usd"] == 0.25 and state["_cost"]["project"] == 0.25


# ---------- 缓存的埋点和对比 ----------

def _line(mid: str, read: int, write: int, w5: int | None, w1: int | None) -> str:
    cc = {} if w5 is None else {"cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1}}
    return json.dumps({"type": "assistant", "message": {"id": mid, "usage": {"input_tokens": 1, "cache_read_input_tokens": read,
                                                                              "cache_creation_input_tokens": write, **cc}}})


def test_session_cache_reads_the_first_request_and_the_split():
    arrivals = [("2026-12-08T00:00:00.100Z", '{"type":"system"}'),
                ("2026-12-08T00:00:01.000Z", _line("a", 0, 900, 900, 0)),
                ("2026-12-08T00:00:01.500Z", _line("a", 0, 900, 900, 0)),  # 并行的工具调用：同一条消息
                ("2026-12-08T00:00:03.000Z", _line("b", 900, 100, 100, 0)),
                ("2026-12-08T00:00:04.000Z", "不是 JSON")]
    c = cachecost.session_cache(arrivals, "5m")
    assert c["first"] == {"read": 0, "write": 900, "write_5m": 900, "write_1h": 0, "input": 1}
    assert (c["read"], c["write"], c["write_5m"], c["write_1h"], c["requests"]) == (900, 1000, 1000, 0, 2)
    assert c["request_at"] == ["2026-12-08T00:00:01.000Z", "2026-12-08T00:00:03.000Z"] and c["ttl_observed"] == "5m"
    assert cachecost.session_cache([("t", _line("a", 0, 10, None, None))], None)["write_5m"] is None  # 没有分档不当成 0
    assert cachecost.session_cache([("t", "x")], "5m") is None
    assert cachecost.configured_ttl("CLAUDE_CODE_PROMPT_CACHE_TTL=5m claude -p", {"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"}) == "5m"
    assert cachecost.configured_ttl("claude -p", {"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"}) == "1h"
    assert cachecost.configured_ttl("FORCE_PROMPT_CACHING_5M=1 CLAUDE_CODE_PROMPT_CACHE_TTL=1h claude", {}) == "5m"


def test_the_comparison_buckets_gaps_and_prices_both_ttls():
    def row(at_start: str, at_end: str, read: int, write: int, **extra) -> dict:
        return {"type": "session", "model": "claude-opus-5-5", "started_at": at_start, "ended_at": at_end,
                "cache": {"first": {"read": read, "write": write}, "read": read, "write": write, "write_5m": write, "write_1h": 0,
                          "first_request_at": at_start, "last_request_at": at_end}, **extra}
    rows = [row("2026-12-08T00:00:00Z", "2026-12-08T00:01:00Z", 0, 1000),        # 第一个：没有上一次
            row("2026-12-08T00:03:00Z", "2026-12-08T00:04:00Z", 1000, 0),        # 间隔 2 分钟：两种都命中
            row("2026-12-08T00:24:00Z", "2026-12-08T00:25:00Z", 0, 1000),        # 间隔 20 分钟：5 分钟档没命中
            row("2026-12-08T03:00:00Z", "2026-12-08T03:01:00Z", 0, 1000),        # 间隔 2 个多小时：都没命中
            {"type": "session", "model": "claude-opus-5-5", "started_at": "2026-12-08T04:00:00Z"}]  # 没有埋点
    out = cachecost.compare(rows, {"input_usd_per_mtok": {"opus-5-5": 5}})
    b = out["background"]["buckets"]
    assert out["background"]["counted"] == 4 and out["background"]["without_cache_data"] == 1
    assert [b[k]["count"] for k in cachecost.BUCKETS] == [1, 1, 1, 1]
    read = 0.05  # opus-5-5 的读（默认值，read_by_model）
    assert b["under_5m"]["cost_5m"] == b["under_5m"]["cost_1h"] == round(1000 * read, 1) and b["under_5m"]["cheaper"] == "same"
    assert (b["5_to_60m"]["cost_5m"], b["5_to_60m"]["cost_1h"], b["5_to_60m"]["cheaper"]) == (1250.0, 50.0, "1h")
    assert (b["over_60m"]["cost_5m"], b["over_60m"]["cost_1h"], b["over_60m"]["cheaper"]) == (1250.0, 2000.0, "5m")
    assert b["5_to_60m"]["usd_5m"] == round(1250 * 5 / 1e6, 4)
    assert out["source"] == cachecost.DEFAULT_SOURCE and not out["problems"]
    # 价格倍数是配置项：改了就按改的算，写错的用默认值并说明
    out = cachecost.compare(rows, {"write_1h": 3, "read": -1})
    assert out["background"]["buckets"]["over_60m"]["cost_1h"] == 3000.0 and out["pricing"]["read"] == 0.1
    assert any("read" in p for p in out["problems"])


def test_stats_reports_discussions_and_the_cache_comparison(ws, talks):
    use_discussion(ws)
    talk = Talk(ws, CHG)
    talks.append(talk)
    talk.say("一")
    talk.say("二")
    assert talk.end() == 0
    code, out = ws.run("stats", "--json")
    assert code == 0, out
    data = json.loads(out)
    [d] = data["discussions"]
    assert (d["target"], d["kind"], d["turns"], d["cost_usd"]) == (CHG, "change", 2, 0.5)
    disc = data["cache"]["discussion"]
    assert disc["counted"] == 2 and disc["buckets"]["no_previous"]["count"] == 1 and disc["buckets"]["under_5m"]["count"] == 1
    assert data["cache"]["pricing"]["write_1h"] == 2 and data["cache"]["source"].startswith("https://")
    code, out = ws.run("stats")
    assert code == 0 and "讨论" in out and "缓存" in out
