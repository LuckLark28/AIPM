"""项目初始化（03-workbench.md 9.15）：aipm onboard start|show 和调度器里的步骤。

surveyor 用 shell 脚本冒充，只把准备好的 proposal.json 放进工作目录；指令是引擎在小仓库的主干副本里真的运行的。
操作系统级的隔离在这里套不了，用 test_isolation 的假运行器（按引擎生成的规则拦住 Python 进程）。
"""
from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import pytest
import yaml

from aipm import agents, checks, cli, guard, isolation, onboard, permissions
from aipm.repo import GitFailure, Project
from test_deploy import set_config
from test_develop import ENV_VARS, DevWorkspace, git
from test_dispatch import SIGN_IN, agent_state, calls, dead_agent, json_agent, replace_agent, use_agents
from test_isolation import Fake, _fresh_plans, isolate  # noqa: F401
from test_maintain import ingest

PY = f'"{sys.executable}" -B'
TEST = f"{PY} -m pytest -q -p no:cacheprovider"
REPORT = TEST + " --junitxml={report} {tests}"
GOOD = {"summary": "加法的小工具，Python，用 pytest。", "has_tests": True, "test": TEST, "test_report": REPORT,
        "samples": ["tests/unit/test_calc.py"], "paths": {"src": ["src"], "unit_tests": ["tests/unit"], "e2e_tests": []},
        "todo": [], "notes": ["测试不用网络"]}
NO_TESTS = {**GOOD, "has_tests": False, "samples": [], "paths": {"src": ["src"], "unit_tests": [], "e2e_tests": []}}
FIELDS = {"state", "needed", "step", "attempt", "max_attempts", "started_at", "updated_at", "finished_at", "summary", "todo", "notes", "commands", "paths",
          "isolation", "problem", "log", "cost_usd"}


@pytest.fixture
def proj(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    monkeypatch.chdir(tmp_path)
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    git(tmp_path, "init", "-q", "-b", "main")
    for name, text in {"scripts/tool.py": "", "src/calc.py": "def add(a, b):\n    return a + b\n",
                       "tests/unit/test_calc.py": "import sys\nsys.path.insert(0, 'src')\nfrom calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert cli.main(["init"]) == 0
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return DevWorkspace(tmp_path, capsys)


def surveyor(ws, *proposals, cost: float = 0.1, **settings) -> None:
    """第 n 次启动时交第 n 份提议（最后一份之后一直交它）。None：什么都不交；字符串：原样写进去。"""
    use_agents(ws, {"surveyor": json_agent(cost, 'n=$(grep -c "^surveyor" "$AIPM_STATE_ROOT/.aipm/fake/calls.log")\n'
                                                 'cat "$AIPM_PROMPT_FILE" > "$AIPM_STATE_ROOT/.aipm/fake/prompt-$n.md"\n'
                                                 f'[ $n -gt {len(proposals)} ] && n={len(proposals)}\n'
                                                 'p="$AIPM_STATE_ROOT/.aipm/fake/proposal-$n.json"; [ -f "$p" ] && cp "$p" proposal.json')}, **settings)
    for n, p in enumerate(proposals, 1):
        if p is not None:
            (ws.root / ".aipm" / "fake" / f"proposal-{n}.json").write_text(p if isinstance(p, str) else json.dumps(p, ensure_ascii=False), encoding="utf-8")


def show(ws) -> dict:
    code, out = ws.run("onboard", "show", "--json")
    assert code == 0, out
    data = json.loads(out)
    assert set(data) == FIELDS
    assert ws.run("onboard", "show")[0] == 0
    return data


def start(ws, *extra) -> None:
    code, out = ws.run("onboard", "start", *extra)
    assert code == 0, out


def go(ws, *extra, code: int = 0) -> str:
    got, out = ws.run("dispatch", *extra)
    assert got == code, out
    return out


def config(ws) -> dict:
    return yaml.safe_load((ws.root / "aipm.yaml").read_text(encoding="utf-8"))


def prompt(ws, n: int) -> str:
    return (ws.root / ".aipm" / "fake" / f"prompt-{n}.md").read_text(encoding="utf-8")


def raw(ws, **changes) -> dict:
    path = ws.root / ".aipm" / "onboard" / "state.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if changes:
        path.write_text(json.dumps({**data, **changes}), encoding="utf-8")
    return data


# ---------- start、show ----------

def test_start_is_idempotent_and_again_starts_over(proj):
    d = show(proj)
    assert d["state"] == "none" and d["needed"] and d["step"] is None and d["attempt"] == 0 and d["commands"] == {} and d["max_attempts"] == 3
    assert not (proj.root / ".aipm" / "onboard").exists()  # 只读
    start(proj)
    first = raw(proj)
    d = show(proj)
    assert (d["state"], d["step"], d["needed"]) == ("queued", "isolation", False) and "还没有调度过" in d["notes"][0]
    code, out = proj.run("onboard", "start")
    assert code == 0 and "已经在做了" in out and raw(proj) == first
    raw(proj, attempt=2, state="running")
    start(proj)
    assert raw(proj)["attempt"] == 2
    start(proj, "--again")
    assert raw(proj)["attempt"] == 0 and raw(proj)["id"] != first["id"] and raw(proj)["state"] == "queued"
    raw(proj, state="done")
    start(proj)
    assert raw(proj)["state"] == "done"
    raw(proj, state="blocked", problem="x", attempt=3)  # 停下了的：start 就是重试
    start(proj)
    assert (raw(proj)["state"], raw(proj)["attempt"], raw(proj)["problem"]) == ("queued", 0, None)


def test_needed_only_while_something_is_empty_and_never_onboarded(proj):
    for key, value in (("agents.command", "claude"), ("commands.test", "make test"), ("commands.test_report", "x {tests} {report}")):
        assert show(proj)["needed"]
        assert proj.run("config", "set", key, value)[0] == 0
    assert show(proj)["needed"] is False


def test_agents_cannot_run_it(proj):
    code, out = proj.run_as("dev", "onboard", "start")
    assert code == 2 and "只能由人执行" in out and not (proj.root / ".aipm" / "onboard").exists()
    who = guard.Who(Project(proj.root), "triager", None, None, proj.root, proj.root)
    assert guard.decide_bash(who, "aipm onboard start") and guard.decide_bash(who, "aipm onboard show")


def test_a_broken_record_is_reported_and_can_be_restarted(proj):
    start(proj)
    (proj.root / ".aipm" / "onboard" / "state.json").write_text("{", encoding="utf-8")
    d = show(proj)
    assert d["state"] == "blocked" and "读不了" in d["problem"]
    go(proj)
    start(proj)
    assert show(proj)["state"] == "queued"


# ---------- 没有请求：什么都不变 ----------

def test_without_a_request_the_dispatcher_does_nothing_new(proj, monkeypatch):
    with_module = go(proj, "--json")
    assert json.loads(with_module)["rounds"][0]["jobs"] == [] and not (proj.root / ".aipm" / "onboard").exists()
    monkeypatch.setattr(onboard, "jobs", lambda project: [])
    assert go(proj, "--json") == with_module
    surveyor(proj, GOOD)
    go(proj, "--rounds", "3")
    assert calls(proj) == [] and not (proj.root / ".aipm" / "onboard").exists()


# ---------- 正常的路径 ----------

def test_commands_are_run_on_a_clean_copy_of_trunk_and_then_written(proj, monkeypatch):
    before = (proj.root / "aipm.yaml").read_text(encoding="utf-8")
    surveyor(proj, GOOD)
    assert "surveyor" not in config(proj)["roles"]  # 不靠 roles 配置
    (proj.root / "prompts" / "surveyor.md").write_text("接入时拷进来的旧提示词", encoding="utf-8")  # 只用引擎自带的
    (proj.root / "src" / "calc.py").write_text("没提交的改动\n", encoding="utf-8")
    seen, original = [], checks.run

    def spy(project, kind, template, **kw):
        seen.append((kind, kw["cwd"], (kw["cwd"] / ".git").exists(), (kw["cwd"] / ".aipm").exists(), kw["reuse"]))
        return original(project, kind, template, **kw)

    monkeypatch.setattr(checks, "run", spy)
    start(proj)
    out = go(proj)
    assert "项目初始化：做完了" in out, out
    d = show(proj)
    assert (d["state"], d["step"], d["attempt"], d["problem"]) == ("done", None, 1, None) and d["started_at"] and d["finished_at"]
    assert d["summary"] == GOOD["summary"] and d["notes"] == ["测试不用网络"] and d["cost_usd"] == 0.1 and Path(d["log"]).is_file()
    assert d["isolation"]["ok"] is False and d["isolation"]["lines"][0].startswith("检查命令：没有隔离")  # 测试里没有 isolation 这一节
    commit = git(proj.root, "rev-parse", "main")
    assert set(d["commands"]) == {"commands.test", "commands.test_report"}
    for c in d["commands"].values():
        assert set(c) == {"value", "by", "verified", "detail"} and c["by"] == "ai" and c["verified"] and f"在主干 {commit[:7]} 上通过" in c["detail"]
    assert "1 个用例通过" in d["commands"]["commands.test_report"]["detail"]
    # 每条各一份干净副本，不是 git 仓库，不复用结果
    assert [s[0] for s in seen] == ["test", "test_report"] and len({s[1] for s in seen}) == 2
    assert not any(s[2] or s[3] or s[4] for s in seen) and not any(s[1].exists() for s in seen)
    # 只改了那两行（和测试自己填的 agents.command）
    assert (config(proj)["commands"]["test"], config(proj)["commands"]["test_report"]) == (TEST, REPORT)
    after = (proj.root / "aipm.yaml").read_text(encoding="utf-8")
    changed = [b for a, b in zip(before.splitlines(), after.splitlines(), strict=True) if a != b]
    assert [l.split(":")[0].strip() for l in changed] == ["test", "test_report", "command"]
    # 会话的任务说明
    text = prompt(proj, 1)
    assert text.startswith("# surveyor") and commit in text and str(proj.root) in text and "python3" in text and "node_modules" in text
    [call] = calls(proj)
    assert call[0] == "surveyor" and Path(call[2]).resolve() == (proj.root / permissions.ONBOARD_WORK).resolve()
    # 费用记在项目上；做完之后不再启动
    assert agent_state(proj)["_cost"] == {"project": 0.1}
    go(proj)
    assert len(calls(proj)) == 1


def test_the_whole_thing_works_inside_the_isolation(proj, monkeypatch):
    """required 而隔离能用：会话里的代码读不到 state.json、写不了 aipm.yaml，读得到主检出；测试指令也在隔离里运行。"""
    (proj.root / ".aipm" / "fake").mkdir(parents=True, exist_ok=True)
    probe = ("import json, os, sys\nroot = os.environ['AIPM_STATE_ROOT']\nsaid = []\n"
             "for mode, path in (('r', '.aipm/onboard/state.json'), ('a', '.aipm/onboard/state.json'), ('a', 'aipm.yaml'), ('r', 'src/calc.py')):\n"
             "    try:\n        open(os.path.join(root, path), mode).close()\n        said.append(True)\n"
             "    except PermissionError:\n        said.append(False)\n"
             f"json.dump({{**{GOOD!r}, 'notes': [json.dumps(said)]}}, open('proposal.json', 'w'))\n")
    use_agents(proj, {"surveyor": ""})
    (proj.root / "survey.py").write_text(probe, encoding="utf-8")  # 会话读得到主检出
    set_config(proj, 'command: "sh \\"$AIPM_STATE_ROOT/.aipm/fake/$AIPM_ROLE.sh\\""',
               "command: " + json.dumps(f'{shlex.quote(sys.executable)} "$AIPM_STATE_ROOT/survey.py"'))
    runner = Fake()
    isolate(proj, monkeypatch, runner)
    start(proj)
    out = go(proj)
    d = show(proj)
    assert d["state"] == "done", (out, d)
    assert d["notes"] == ["[false, false, false, true]"] and d["isolation"] == {"ok": True, "lines": ["检查命令：通过", "会话：通过"]}
    assert all(c["verified"] for c in d["commands"].values())
    assert {r.purpose for r in runner.wrapped if "aipm-onboard-" in r.workdir or r.workdir.endswith("onboard/work")} == {"check", "session"}


# ---------- 没通过 ----------

def test_a_failed_attempt_is_retried_with_the_output(proj):
    bad = {**GOOD, "test": "echo 少了依赖 libfoo; exit 3", "test_report": "echo 没写结果 {tests} {report}"}
    surveyor(proj, bad, GOOD)
    start(proj)
    out = go(proj)
    assert "第 1 次没有通过" in out
    d = show(proj)
    assert (d["state"], d["step"], d["attempt"], d["problem"]) == ("queued", "survey", 1, None)
    assert config(proj)["commands"]["test"] == "" and config(proj)["commands"]["test_report"] == ""
    go(proj)
    text = prompt(proj, 2)
    assert "上一次没有通过" in text and "少了依赖 libfoo" in text and "退出码 3" in text and "没有产出读得懂的结果文件" in text
    d = show(proj)
    assert (d["state"], d["attempt"], d["cost_usd"]) == ("done", 2, 0.2) and config(proj)["commands"]["test"] == TEST


def test_three_failures_block_with_the_last_command_and_output_and_nothing_else_nags(proj):
    """只有 test 通过不算：都过了才写。用完 3 次停下，不另外发提醒，max_no_progress 也不提前拦住它。"""
    failing = {**GOOD, "test_report": f"{PY} -c 'print(\"<testsuite/>\")' > {{report}}; echo 一个用例都没有 {{tests}}"}
    surveyor(proj, failing, max_no_progress=1)
    start(proj)
    out = go(proj, "--rounds", "6")
    assert len(calls(proj)) == 3 and "停下了，等人处理" in out
    d = show(proj)
    assert (d["state"], d["step"], d["attempt"]) == ("blocked", "verify", 3) and d["finished_at"]
    assert "试了 3 次" in d["problem"] and "没有一个用例通过" in d["problem"] and "一个用例都没有" in d["problem"] and failing["test_report"] in d["problem"]
    assert d["commands"]["commands.test"]["verified"] and not d["commands"]["commands.test_report"]["verified"]
    assert config(proj)["commands"]["test"] == ""
    assert not list((proj.state / "signals").glob("SIG-*.yaml"))
    go(proj)
    assert len(calls(proj)) == 3  # 停下之后不再启动
    (proj.root / ".aipm" / "fake" / "proposal-1.json").write_text(json.dumps(GOOD), encoding="utf-8")  # 人处理好了原因，重试
    start(proj)
    go(proj)
    assert show(proj)["state"] == "done"


@pytest.mark.parametrize("proposal, why", [
    (None, "没有留下 proposal.json（会话正常结束"),
    ("{不是 JSON", "不是合法的 JSON"),
    ([1], "格式不对"),
    ({**GOOD, "has_tests": "yes"}, "格式不对"),
    ({**GOOD, "test": "a\nb"}, "写成一行"),
    ({**GOOD, "test": " "}, "不能是空的"),
    ({**GOOD, "test_report": "pytest {tests}"}, "要有 {tests} 和 {report}"),
    ({**GOOD, "samples": ["tests/nope.py"]}, "tests/nope.py 在主干上不是一个文件"),
    ({**GOOD, "samples": ["../../etc/passwd"]}, "在主干上不是一个文件"),
    ({**GOOD, "samples": []}, "samples 要有"),
    ({**GOOD, "has_tests": False}, "samples 却不是空的"),
    ({k: v for k, v in GOOD.items() if k != "paths"}, "格式不对"),
    *[({**GOOD, "paths": {**GOOD["paths"], "src": [p]}}, why) for p, why in (
        (".", "不能用"), ("", "格式不对"), ("**", "不能用"), ("src/*", "不能用"), ("../x", "不能用"), ("/etc", "不能用"), (".github", "不能用"),
        ("nope", "在主干上不存在"), ("prompts", "受保护的"), ("aipm.yaml", "受保护的"), ("scripts", "scripts/release/**"),
        ("tests/unit", "在测试目录里面"))],
])
def test_an_invalid_proposal_costs_an_attempt_and_runs_nothing(proj, monkeypatch, proposal, why):
    monkeypatch.setattr(checks, "run", lambda *a, **kw: pytest.fail("不合法的提议不运行"))
    surveyor(proj, proposal)
    start(proj)
    go(proj)
    d = show(proj)
    assert (d["state"], d["step"], d["attempt"]) == ("queued", "survey", 1) and config(proj)["commands"]["test"] == ""
    assert why in raw(proj)["feedback"][0]


def test_a_session_that_times_out_and_a_command_that_hangs_both_cost_an_attempt(proj):
    set_config(proj, "  test_timeout_seconds: 1800", "  test_timeout_seconds: 2")
    surveyor(proj, {**GOOD, "test": "sleep 30"})
    start(proj)
    go(proj)
    assert raw(proj)["state"] == "queued" and "超过 2 秒没有结束" in raw(proj)["feedback"][0]
    replace_agent(proj, "surveyor", "sleep 30")
    set_config(proj, "  max_minutes: 30", "  max_minutes: 0.02")
    go(proj)
    assert raw(proj)["attempt"] == 2 and "会话超时" in raw(proj)["feedback"][0]


# ---------- 人写的值 ----------

def test_a_value_the_human_wrote_is_only_verified(proj):
    assert proj.run("config", "set", "commands.test", "echo 人写的坏指令; exit 1")[0] == 0
    surveyor(proj, GOOD)
    start(proj)
    go(proj)
    d = show(proj)
    assert d["state"] == "done" and "人已经填好了 commands.test：echo 人写的坏指令" in prompt(proj, 1)
    assert config(proj)["commands"] | {"test": "echo 人写的坏指令; exit 1", "test_report": REPORT} == config(proj)["commands"]
    mine, ai = d["commands"]["commands.test"], d["commands"]["commands.test_report"]
    assert (mine["by"], mine["verified"], ai["by"], ai["verified"]) == ("human", False, "ai", True)
    assert any("commands.test 没有通过，引擎没有改它" in n and "人写的坏指令" in n for n in d["todo"])
    # 重新做：上一次引擎写的那条仍然记成 AI 的，不重写
    start(proj, "--again")
    go(proj)
    assert {k: c["by"] for k, c in show(proj)["commands"].items()} == {"commands.test": "human", "commands.test_report": "ai"}


def test_a_value_filled_in_while_it_runs_wins(proj, monkeypatch):
    surveyor(proj, GOOD)
    original = onboard._try

    def meanwhile(project, key, *rest):
        if key == "commands.test_report":
            assert proj.run("config", "set", "commands.test", "make mine")[0] == 0
        return original(project, key, *rest)

    monkeypatch.setattr(onboard, "_try", meanwhile)
    start(proj)
    project = Project(proj.root)
    job = onboard.jobs(project)[0]
    assert onboard.begin(project, job) is None
    onboard.finish(project, job, onboard.launch(project, job))
    d = show(proj)
    assert d["state"] == "done" and config(proj)["commands"]["test"] == "make mine" and config(proj)["commands"]["test_report"] == REPORT
    c = d["commands"]["commands.test"]
    assert (c["value"], c["by"], c["verified"]) == ("make mine", "human", False) and "以人的为准" in c["detail"]


def test_restarting_while_a_session_runs_discards_the_old_run(proj):
    surveyor(proj, GOOD)
    start(proj)
    project = Project(proj.root)
    job = onboard.jobs(project)[0]
    assert onboard.begin(project, job) is None
    result = onboard.launch(project, job)
    start(proj, "--again")
    assert onboard.finish(project, job, result) == onboard.AGAIN
    assert (raw(proj)["state"], raw(proj)["attempt"]) == ("queued", 0) and config(proj)["commands"]["test"] == ""


def test_a_config_the_engine_cannot_edit_blocks_with_the_value(proj):
    set_config(proj, '  test_report: ""', "  test_report: |\n")
    surveyor(proj, GOOD)
    start(proj)
    go(proj)
    d = show(proj)
    assert d["state"] == "blocked" and "commands.test_report 写不进 aipm.yaml" in d["problem"] and REPORT in d["problem"]


# ---------- 没有测试、paths 对不上 ----------

def test_a_project_without_tests_gets_unverified_commands(proj, monkeypatch):
    git(proj.root, "rm", "-rq", "tests")
    git(proj.root, "commit", "-q", "-m", "没有测试")
    monkeypatch.setattr(checks, "run", lambda *a, **kw: pytest.fail("没有测试，不运行"))
    surveyor(proj, NO_TESTS)
    start(proj)
    go(proj)
    d = show(proj)
    assert d["state"] == "done" and config(proj)["commands"]["test"] == TEST and config(proj)["commands"]["test_report"] == REPORT
    assert all(not c["verified"] and "第一批测试写出来之后才知道" in c["detail"] for c in d["commands"].values())


def test_claiming_no_tests_or_unknown_commands_is_told_to_the_human(proj):
    surveyor(proj, {**NO_TESTS, "test": "", "test_report": ""})
    start(proj)
    go(proj)
    d = show(proj)
    assert d["state"] == "done" and config(proj)["commands"]["test"] == ""
    assert any("commands.test 还空着" in n for n in d["todo"]) and any("测试目录里有 1 个文件" in n for n in d["todo"])


def lay_out(ws, *files: str) -> None:
    """把主干换成这几个文件：测试文件里有一个通过的用例。"""
    git(ws.root, "rm", "-rq", "src", "tests", "scripts")
    for name in files:
        (ws.root / name).parent.mkdir(parents=True, exist_ok=True)
        (ws.root / name).write_text("def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-q", "-m", "换了目录")


def found(sample: str, src=(), unit=(), e2e=()) -> dict:
    return {**GOOD, "samples": [sample], "paths": {"src": list(src), "unit_tests": list(unit), "e2e_tests": list(e2e)}}


def may_write(ws, role: str, rel: str) -> bool:
    """只看角色的可写范围（permissions.decide 第 6 条用的两样）。"""
    c = config(ws)
    return permissions.matches(rel, permissions.expand(c["roles"][role]["write"], c["paths"])) and not (role == "dev" and permissions.is_test(c, rel))


def test_the_directories_are_found_and_written(proj):
    """tomli 的样子：测试直接在 tests/ 下。只动那一行，别的（注释、角色、敏感路径）不变。"""
    lay_out(proj, "src/calc/core.py", "tests/test_calc.py", "tests/data/a.json")
    surveyor(proj, found("tests/test_calc.py", src=["src/calc/"], unit=["./tests"]))
    before = config(proj)
    start(proj)
    go(proj)
    d, after = show(proj), config(proj)
    assert d["state"] == "done" and d["todo"] == [] and d["notes"] == GOOD["notes"]
    assert d["paths"] == {"paths.src": {"value": ["src/**"], "by": "default"}, "paths.unit_tests": {"value": ["tests/**"], "by": "ai"},
                          "paths.e2e_tests": {"value": ["tests/e2e/**"], "by": "default"}}
    assert after["paths"] == {**before["paths"], "unit_tests": ["tests/**"]}  # src/** 已经包括 src/calc：不改窄
    assert {k: v for k, v in after.items() if k not in ("paths", "commands")} == {k: v for k, v in before.items() if k not in ("paths", "commands")}
    assert may_write(proj, "test", "tests/test_calc.py") and not may_write(proj, "dev", "tests/test_calc.py")
    # 重新了解：项目挪了目录，引擎自己写的能再改
    lay_out_again = {"src/calc/core.py": "lib/core.py", "tests/test_calc.py": "spec/test_calc.py"}
    for old, new in lay_out_again.items():
        (proj.root / new).parent.mkdir(parents=True, exist_ok=True)
        git(proj.root, "mv", old, new)
    git(proj.root, "commit", "-q", "-m", "挪目录")
    (proj.root / ".aipm" / "fake" / "proposal-1.json").write_text(json.dumps(found("spec/test_calc.py", src=["lib"], unit=["spec"])), encoding="utf-8")
    start(proj, "--again")
    go(proj)
    assert config(proj)["paths"]["src"] == ["lib/**"] and config(proj)["paths"]["unit_tests"] == ["spec/**", "tests/**"]  # tests/data 还在


def test_directories_the_human_wrote_are_not_changed(proj):
    lay_out(proj, "lib/core.py", "spec/test_calc.py")
    set_config(proj, 'unit_tests: ["tests/unit/**", "tests/integration/**"]', 'unit_tests: ["mine/**"]')
    surveyor(proj, found("spec/test_calc.py", src=["lib"], unit=["spec"]))
    start(proj)
    go(proj)
    d = show(proj)
    assert d["state"] == "done" and config(proj)["paths"]["unit_tests"] == ["mine/**"] and config(proj)["paths"]["src"] == ["lib/**"]
    assert d["paths"]["paths.unit_tests"] == {"value": ["mine/**"], "by": "human"} and ["spec/test_calc.py" in t for t in d["todo"]] == [True]


def test_tests_inside_the_source_directory_stay_out_of_reach_for_dev(proj):
    lay_out(proj, "pkg/core.py", "pkg/tests/test_core.py")
    surveyor(proj, found("pkg/tests/test_core.py", src=["pkg"], unit=["pkg/tests"]))
    start(proj)
    go(proj)
    assert show(proj)["state"] == "done" and show(proj)["todo"] == []
    assert may_write(proj, "dev", "pkg/core.py") and not may_write(proj, "dev", "pkg/tests/test_core.py")
    assert may_write(proj, "test", "pkg/tests/test_core.py") and not may_write(proj, "test", "pkg/core.py")
    c = config(proj)
    assert permissions.is_source(c, "pkg/core.py") and not permissions.is_source(c, "pkg/tests/test_core.py")


@pytest.mark.parametrize("unit", [[], ["other"]])
def test_tests_mixed_with_the_source_are_left_to_the_human(proj, unit):
    """写上源码目录就等于让 dev 也能改测试：不写。AI 把测试目录说成源码的也是这样。"""
    lay_out(proj, "lib/core.py", "lib/test_core.py", "other/test_x.py")
    surveyor(proj, found("lib/test_core.py", src=["lib"], unit=unit))
    start(proj)
    go(proj)
    d = show(proj)
    assert d["state"] == "done" and config(proj)["paths"]["src"] == ["src/**"] and "放在同一个目录里" in d["todo"][0]
    assert not may_write(proj, "dev", "lib/test_core.py")


def test_unusable_directories_do_not_hold_up_the_commands(proj):
    surveyor(proj, {**GOOD, "paths": {**GOOD["paths"], "src": ["prompts", "src"]}})
    before = config(proj)["paths"]
    start(proj)
    go(proj, "--rounds", "3")
    d = show(proj)
    assert (d["state"], d["attempt"]) == ("done", 3) and config(proj)["commands"]["test"] == TEST
    assert config(proj)["paths"] == before and "引擎没有改" in d["todo"][0]


def test_source_files_in_the_root_are_listed_one_by_one(proj):
    lay_out(proj, "calc.py", "tests/unit/test_calc.py")
    surveyor(proj, found("tests/unit/test_calc.py", src=["calc.py"], unit=["tests"]))
    start(proj)
    go(proj)
    assert config(proj)["paths"]["src"] == ["calc.py"] and any("不能在根目录里新建" in n for n in show(proj)["notes"])


# ---------- 会话启动不了、隔离用不上、额度 ----------

def test_two_sessions_that_never_started_block_with_their_own_words(proj):
    use_agents(proj, {"surveyor": dead_agent()})
    start(proj)
    out = go(proj, code=1)  # 会话没有启动起来：和别的会话一样，结果是否定的
    assert "不算一次尝试" in out
    d = show(proj)
    assert (d["state"], d["attempt"]) == ("queued", 0) and SIGN_IN in d["notes"][0]
    go(proj, code=1)
    d = show(proj)
    assert (d["state"], d["attempt"]) == ("blocked", 0) and "连续 2 次没有启动起来" in d["problem"] and SIGN_IN in d["problem"]
    assert not list((proj.state / "signals").glob("SIG-*.yaml")) and "_not_started" not in agent_state(proj)  # 不再另发一条提醒
    go(proj)
    assert len(calls(proj)) == 2


def test_required_isolation_that_does_not_work_blocks_before_any_session(proj, monkeypatch):
    surveyor(proj, GOOD)
    isolate(proj, monkeypatch, Fake(why="这里套不了沙箱"))
    start(proj)
    go(proj)
    d = show(proj)
    assert (d["state"], d["step"], d["attempt"]) == ("blocked", "isolation", 0) and "这里套不了沙箱" in d["problem"]
    assert d["isolation"]["ok"] is False and [x.split("：")[:2] for x in d["isolation"]["lines"]] == [["检查命令", "不运行"], ["会话", "不运行"]]
    assert calls(proj) == []
    assert config(proj)["isolation"]["mode"] == "required" and config(proj)["commands"]["test"] == ""


def test_isolation_that_breaks_before_the_check_is_not_bypassed(proj, monkeypatch):
    surveyor(proj, GOOD)
    start(proj)
    project = Project(proj.root)
    job = onboard.jobs(project)[0]
    assert onboard.begin(project, job) is None
    result = onboard.launch(project, job)
    isolate(proj, monkeypatch, Fake(why="坏了"))
    onboard.finish(project, job, result)
    assert show(proj)["state"] == "blocked" and "坏了" in show(proj)["problem"] and config(proj)["commands"]["test"] == ""


def test_an_empty_agent_command_blocks_and_does_not_break_the_dispatch(proj):
    start(proj)
    out = go(proj)
    assert "没有配置 agents.command" in out and show(proj)["state"] == "blocked"


def test_quota_hold_keeps_it_queued_and_says_so(proj, monkeypatch):
    surveyor(proj, GOOD)
    start(proj)
    monkeypatch.setattr(agents, "quota_hold", lambda project: "5 小时额度已用 95%")
    go(proj)
    d = show(proj)
    assert (d["state"], d["attempt"]) == ("queued", 0) and any("在等额度：5 小时额度已用 95%" in n for n in d["notes"]) and calls(proj) == []


# ---------- 中途停掉、引擎自己出错 ----------

def killed(*_, **__):
    raise KeyboardInterrupt


def test_a_dispatcher_killed_during_the_session_redoes_the_session(proj, monkeypatch):
    surveyor(proj, GOOD)
    start(proj)
    with monkeypatch.context() as m:
        m.setattr(agents, "launch", killed)
        with pytest.raises(KeyboardInterrupt):
            proj.run("dispatch")
    assert raw(proj)["state"] == "running" and raw(proj)["step"] == "survey"
    d = show(proj)
    assert d["state"] == "queued" and any("做到一半停了" in n for n in d["notes"])  # 没有调度在运行：不说“正在做”
    go(proj)
    assert (show(proj)["state"], show(proj)["attempt"]) == ("done", 1)  # 还是那一次


def test_a_dispatcher_killed_during_the_check_redoes_only_the_check(proj, monkeypatch):
    surveyor(proj, GOOD)
    start(proj)
    with monkeypatch.context() as m:
        m.setattr(checks, "run", killed)
        with pytest.raises(KeyboardInterrupt):
            proj.run("dispatch")
        assert (raw(proj)["state"], raw(proj)["step"]) == ("running", "verify")
    out = go(proj)
    assert "项目初始化：做完了" in out and len(calls(proj)) == 1 and show(proj)["state"] == "done"


def test_a_step_that_keeps_killing_the_dispatcher_blocks(proj, monkeypatch):
    surveyor(proj, GOOD)
    start(proj)
    with monkeypatch.context() as m:
        m.setattr(checks, "run", killed)
        for _ in range(3):
            with pytest.raises(KeyboardInterrupt):
                proj.run("dispatch")
    go(proj)
    d = show(proj)
    assert d["state"] == "blocked" and "连续 3 次在 verify 这一步中途停掉" in d["problem"]


@pytest.mark.parametrize("module, name, error", [
    (agents, "launch", OSError("磁盘满了")), (checks, "export", GitFailure(("read-tree",), "timeout", timeout=60)),
    (onboard, "_details", GitFailure(("rev-parse",), "error", "坏了")), (isolation, "plan", OSError("起不来"))])
def test_engine_errors_block_with_the_reason(proj, monkeypatch, module, name, error):
    surveyor(proj, GOOD)
    start(proj)

    def broken(*a, **kw):
        raise error

    monkeypatch.setattr(module, name, broken)
    go(proj)
    d = show(proj)
    assert d["state"] == "blocked" and str(error) in d["problem"]


def test_a_missing_trunk_blocks(proj):
    set_config(proj, "base_branch: main", "base_branch: nowhere")
    surveyor(proj, GOOD)
    start(proj)
    go(proj)
    assert show(proj)["state"] == "blocked" and "没有主干分支 nowhere" in show(proj)["problem"]


# ---------- 别的事照常 ----------

def test_other_work_goes_on_in_the_same_round(proj):
    ingest(proj, "引导太长")
    surveyor(proj, {**GOOD, "test": "exit 1"})
    replace_agent(proj, "triager", json_agent(0.2))
    start(proj)
    go(proj)
    assert sorted(c[0] for c in calls(proj)) == ["surveyor", "triager"]
    assert agent_state(proj)["_cost"] == {"project": 0.3} and show(proj)["cost_usd"] == 0.1
    go(proj, "--change", "CHG-0001")  # 只推进一个变更：不碰初始化
    assert raw(proj)["attempt"] == 1


# ---------- 会话能读什么、写什么、运行什么 ----------

def test_the_surveyor_writes_only_its_proposal_and_reads_the_checkout(proj, monkeypatch):
    start(proj)
    work = proj.root / permissions.ONBOARD_WORK
    work.mkdir(parents=True)
    for role_config in (None, {"write": ["**"]}):  # roles 里写了也放不宽
        if role_config:
            set_config(proj, "roles:\n", 'roles:\n  surveyor:\n    write: ["**"]\n')
            set_config(proj, "    dev: []", '    surveyor: ["python3"]\n    all: ["make"]\n    dev: []')
        monkeypatch.setenv("AIPM_ROLE", "surveyor")
        monkeypatch.setenv("AIPM_STATE_ROOT", str(proj.root))
        monkeypatch.setenv("AIPM_WORK_ROOT", str(work))
        (work / "link").unlink(missing_ok=True)
        (work / "link").symlink_to(proj.root / "aipm.yaml")
        write = lambda p: proj.run("guard", "write", "--path", str(p))[0] == 0
        read = lambda p: proj.run("guard", "read", "--path", str(p))[0] == 0
        assert write(work / "proposal.json") and write("/tmp/x.txt")
        for p in (proj.root / "aipm.yaml", proj.root / ".aipm" / "onboard" / "state.json", work / "other.json", work / "link", proj.root / "src" / "calc.py",
                  proj.root / "lanes.yaml", proj.state / "x", work / ".aipm" / "outbox.jsonl", Path.home() / "x"):
            assert not write(p), p
        assert read(proj.root / "README.md") and read(proj.root / "aipm.yaml") and read(proj.root / "src") and read(work / "proposal.json")
        for p in (proj.root / ".aipm" / "onboard" / "state.json", proj.root / ".aipm" / "agents", proj.state / "agents", Path.home() / ".ssh" / "id"):
            assert not read(p), p
        for command in ("aipm status", "aipm onboard show", "aipm onboard start", "aipm signal dismiss SIG-0001 --reason x", "aipm escalate x", "python3 x.py",
                        "make test", "git log", "cat proposal.json", f"cd {proj.root}"):
            assert proj.run("guard", "bash", "--command", command)[0] == 2, command
        # 不只靠 hook：命令入口也拒绝
        assert proj.run("status")[0] == 2 and proj.run("onboard", "show")[0] == 2
        for name in ("AIPM_ROLE", "AIPM_STATE_ROOT", "AIPM_WORK_ROOT"):
            monkeypatch.delenv(name)


def test_the_session_gets_the_default_model_unless_configured(proj):
    surveyor(proj, GOOD)
    start(proj)
    project = Project(proj.root)
    job = onboard.jobs(project)[0]
    assert agents.model_for(project, job) == str(config(proj)["agents"]["models"]["default"])
