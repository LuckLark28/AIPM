"""develop 阶段按任务或组件分的工作单元（审查报告 G1，02-engine.md 第 23 节）。

例子是四个单元：两个实现类（api、web，api 有三个任务）、两个验证类（checks 写单元测试，journeys 写页面测试）。
每条不变量都试着骗过它：验证类的单元读实现、一个单元写别的单元的范围、替别的单元标任务完成或提交、两个实现单元的范围重叠、
单元的种类写错或没写、任务多到要分几次会话。"""
from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from aipm import agents, develop, evidence, gates, guard, owners, permissions, review, units
from aipm.repo import Project
from conftest import PLAN_BODY, cached_state
from test_deploy import set_config, write_release_plan
from test_develop import CHG, ENV_VARS, commit_file, dev, git  # noqa: F401
from test_dispatch import dispatch, use_agents

SRC = str(Path(__file__).resolve().parents[1] / "src")
UNITS = [{"id": "api", "role": "dev"}, {"id": "web", "role": "dev"}, {"id": "checks", "role": "test"}, {"id": "journeys", "role": "e2e"}]
TASKS = [
    {"id": "T-01", "unit": "api", "covers": ["AC-1"], "scope": ["src/onboarding/api/**"], "depends_on": []},
    {"id": "T-02", "unit": "web", "covers": ["AC-1"], "scope": ["src/onboarding/web/**"], "depends_on": []},
    {"id": "T-03", "unit": "checks", "covers": ["AC-1"], "scope": ["tests/unit/onboarding/**"], "depends_on": []},
    {"id": "T-04", "unit": "journeys", "covers": ["AC-1"], "scope": ["tests/e2e/onboarding/**"], "depends_on": []},
    {"id": "T-05", "unit": "api", "covers": ["AC-1"], "scope": ["src/onboarding/api-b/**"], "depends_on": ["T-01"]},
    {"id": "T-06", "unit": "api", "covers": ["AC-1"], "scope": ["src/onboarding/api-c/**"], "depends_on": []},
]
TESTS = [{"id": "TS-01", "kind": "unit", "verifies": ["AC-1"], "task": "T-03", "path": "tests/unit/onboarding/redirect.test.ts"},
         {"id": "TS-02", "kind": "e2e", "verifies": ["AC-1"], "task": "T-04", "path": "tests/e2e/onboarding/flow.spec.ts"}]
# 每个任务写的文件（在任务范围里）。测试命令：都在才算通过
FILES = {"T-01": "src/onboarding/api/a.txt", "T-02": "src/onboarding/web/w.txt", "T-03": "tests/unit/onboarding/case.txt",
         "T-04": "tests/e2e/onboarding/flow.txt", "T-05": "src/onboarding/api-b/b.txt", "T-06": "src/onboarding/api-c/c.txt"}
UNIT_OF = {t["id"]: t["unit"] for t in TASKS}
ROLE_OF = {u["id"]: u["role"] for u in UNITS}
TEST_COMMAND = " && ".join(f"test -f {p}" for p in FILES.values())
PLAN = PLAN_BODY.replace("""### T-01 引导页实现

- 执行角色：dev

### T-02 跳转逻辑单测

- 执行角色：test
""", "".join(f"### {t['id']} 任务\n\n- 工作单元：{t['unit']}\n\n" for t in TASKS)).replace(
    "### TS-01 注册后跳转\n\n- 类型：unit\n", "### TS-01 注册后跳转\n\n- 类型：unit\n\n### TS-02 走一遍引导\n\n- 类型：e2e\n")


def split_trace(ws) -> None:
    ws.write_trace(units=copy.deepcopy(UNITS), tasks=copy.deepcopy(TASKS), tests=copy.deepcopy(TESTS))
    ws.write_body("tech-plan.md", PLAN)


@pytest.fixture
def planned_units(dev):
    """architect 写好了按单元分的追溯链，审查过，还在 architect 阶段。"""
    def build():
        split_trace(dev)
        dev.review_clean()
        set_config(dev, json.dumps("test -f src/onboarding/impl.txt && test -f tests/unit/onboarding/case.txt"), json.dumps(TEST_COMMAND))
    cached_state("units-planned", dev.root, build)
    return dev


@pytest.fixture
def split(planned_units):
    """进入了 develop，四个单元的工作区都建好了。"""
    ws = planned_units

    def build():
        ws.commit_all("上游文档")
        code, out = ws.run("submit")
        assert code == 0, out
        if ws.status()["state"] == "awaiting_approval":
            assert ws.run("approve", "--by", "alice")[0] == 0
        code, out = ws.run("develop", "start")
        assert code == 0, out
    cached_state("units-started", ws.root, build)
    return ws


def as_unit(ws, monkeypatch, unit: str | None, role: str | None = None) -> None:
    for var in (*ENV_VARS, "AIPM_UNIT"):
        monkeypatch.delenv(var, raising=False)
    if unit:
        monkeypatch.setenv("AIPM_ROLE", role or ROLE_OF.get(unit, unit))
        monkeypatch.setenv("AIPM_UNIT", unit)
        monkeypatch.setenv("AIPM_CHANGE", CHG)
        monkeypatch.setenv("AIPM_STATE_ROOT", str(ws.root))


def do_task(ws, monkeypatch, task: str, rel: str | None = None, message: str | None = None) -> None:
    unit = UNIT_OF[task]
    commit_file(ws.wt(unit), rel or FILES[task], message or f"{task} 做完")
    as_unit(ws, monkeypatch, unit)
    code, out = ws.run("task", "done", task)
    assert code == 0, out
    as_unit(ws, monkeypatch, None)


def finish_all(ws, monkeypatch) -> None:
    for task in FILES:
        do_task(ws, monkeypatch, task)


def change(ws):
    return Project(ws.root).change(CHG)


def who(ws, unit: str, role: str | None = None) -> guard.Who:
    work = ws.wt(unit)
    return guard.Who(Project(ws.root), role or ROLE_OF[unit], CHG, None, work, work, unit=unit)


# ---------- 方案阶段：单元的写法、种类、范围重叠 ----------

def test_units_come_from_the_trace_in_declared_order(planned_units):
    trace = planned_units.trace()
    assert [(u.id, u.role, u.cls) for u in units.with_tasks(trace)] == [
        ("api", "dev", "impl"), ("web", "dev", "impl"), ("checks", "test", "verify"), ("journeys", "e2e", "verify")]
    checks = planned_units.check()
    assert all(checks[g]["status"] == "pass" for g in ("G0", "A1", "A3")), {g: checks[g] for g in ("G0", "A1", "A3")}


def test_every_unit_is_exactly_one_class():
    """没有“两边都看得到”的单元：每种角色只属于一类，类由引擎决定，不由项目配置。"""
    assert units.CLASS == {"dev": "impl", "test": "verify", "e2e": "verify"}
    assert set(units.CLASS) == set(permissions.TASK_ROLES)


@pytest.mark.parametrize("unit, expected_gate, expected", [
    ({"id": "web", "role": "frontend"}, "G0", "frontend"),                           # 种类写错：schema 只认 dev、test、e2e
    ({"id": "web"}, "G0", "role"),                                              # 种类没写
    ({"id": "test", "role": "dev"}, "A1", "名字是一个角色名"),                     # 拿角色名当名字、换了类：看起来是测试，其实是实现
    ({"id": "change", "role": "dev"}, "A1", "引擎自己的工作区的名字"),
    ({"id": "Web", "role": "dev"}, "G0", "Web"),                                # 名字不合规（大写进不了分支名的约定）
])
def test_a_wrongly_declared_unit_is_caught(planned_units, unit, expected_gate, expected):
    bad = copy.deepcopy(UNITS)
    bad[1] = unit
    tasks = copy.deepcopy(TASKS)
    tasks[1]["unit"] = unit["id"]
    planned_units.write_trace(units=bad, tasks=tasks)
    r = planned_units.check()[expected_gate]
    assert r["status"] == "fail" and expected in "\n".join(r["messages"]), r


def test_a_task_without_unit_or_role_is_caught(planned_units):
    tasks = copy.deepcopy(TASKS)
    tasks[1].pop("unit")
    planned_units.write_trace(tasks=tasks)
    r = planned_units.check()["G0"]
    assert r["status"] == "fail" and "tasks/1" in "\n".join(r["messages"])
    assert "T-02 没有写 unit" in "\n".join(units.problems(planned_units.trace()))  # 写了 role 但没写 unit 时 A1 报告
    tasks[1]["role"] = "dev"
    planned_units.write_trace(tasks=tasks)
    assert "T-02 没有写 unit" in "\n".join(planned_units.check()["A1"]["messages"])


@pytest.mark.parametrize("edit, expected", [
    (lambda ts: ts[1].update(unit="mobile"), "T-02 属于不存在"),
    (lambda ts: ts[1].update(role="test"), "T-02 写的 role 是 test，它的单元 web 是 dev"),
    (lambda ts: ts[1].update(depends_on=["T-01"]), "依赖了别的单元的任务 T-01"),
    (lambda ts: ts.pop(3), "单元 journeys 没有任何任务"),
])
def test_tasks_must_belong_to_a_declared_unit(planned_units, edit, expected):
    tasks = copy.deepcopy(TASKS)
    edit(tasks)
    planned_units.write_trace(tasks=tasks)
    r = planned_units.check()["A1"]
    assert r["status"] == "fail" and expected in "\n".join(r["messages"]), r


def test_overlapping_implementation_units_are_stopped_at_architect_even_with_a_dependency(planned_units):
    tasks = copy.deepcopy(TASKS)
    tasks[1]["scope"] = ["src/onboarding/**"]  # web 的范围盖住了 api 的
    planned_units.write_trace(tasks=tasks)
    r = planned_units.check()["A3"]
    assert r["status"] == "fail" and "属于不同的单元（api、web）" in "\n".join(r["messages"])
    # 声明依赖也不行：单元在各自的工作区里同时工作，依赖错不开它们（跨单元的依赖 A1 也不认）
    tasks[1]["depends_on"] = ["T-01"]
    planned_units.write_trace(tasks=tasks)
    checks = planned_units.check()
    assert checks["A3"]["status"] == "fail" and checks["A1"]["status"] == "fail"
    assert planned_units.run("submit")[0] != 0 and planned_units.status()["stage"] == "architect"


def test_every_acceptance_criterion_needs_an_implementation_unit(planned_units):
    bad = copy.deepcopy(UNITS)
    bad[0]["role"] = bad[1]["role"] = "test"  # 只剩验证类的单元
    planned_units.write_trace(units=bad)
    assert "没有 dev 任务覆盖的验收标准：AC-1" in "\n".join(planned_units.check()["A1"]["messages"])


# ---------- 工作区、分支、写入 ----------

def test_each_unit_gets_its_own_workspace_and_branch(split):
    for u in UNITS:
        assert split.wt(u["id"]).is_dir()
        assert git(split.root, "rev-parse", "--verify", f"refs/heads/wt/{CHG}/{u['id']}")
    assert not split.wt("dev").exists() and not split.wt("test").exists()  # 没有按角色的工作区


def test_a_unit_writes_only_its_own_scope(split):
    project = Project(split.root)
    decide = lambda unit, rel, role=None, task=None: permissions.decide(project, split.wt(unit), role or ROLE_OF[unit], CHG, task,
                                                                        split.wt(unit) / rel, unit)
    assert decide("api", "src/onboarding/api/x.ts").allowed
    assert decide("api", "src/onboarding/api-c/x.ts").allowed  # 自己单元的另一个任务
    assert not decide("web", "src/onboarding/api/x.ts").allowed  # 同一类、别的单元的范围
    assert not decide("checks", "tests/e2e/onboarding/x.spec.ts").allowed  # 别的验证类单元的范围
    assert "不是 web 的任务" in decide("web", "src/onboarding/web/x.ts", task="T-01").reason
    # 角色和单元对不上（会话说自己是 dev、单元却是验证类的 checks）：什么都写不了
    assert not decide("checks", "tests/unit/onboarding/x.ts", role="dev").allowed
    # 没写单元：按旧写法单元就是角色名，这个追溯链里没有叫 dev 的单元，没有范围
    assert not permissions.decide(project, split.wt("api"), "dev", CHG, None, split.wt("api") / "src/onboarding/api/x.ts").allowed


def test_a_unit_cannot_mark_another_units_task_done(split, monkeypatch):
    as_unit(split, monkeypatch, "web")
    code, out = split.run("task", "done", "T-01")
    assert code == 2 and "是 api 的任务" in out and "单元是 web" in out
    as_unit(split, monkeypatch, "checks")
    code, out = split.run("task", "done", "T-04")  # 同是验证类，也不行
    assert code == 2 and "是 journeys 的任务" in out
    as_unit(split, monkeypatch, "checks", role="dev")  # 角色和单元对不上
    assert split.run("task", "done", "T-03")[0] == 2
    as_unit(split, monkeypatch, "web")
    assert split.run("task", "done", "T-02")[0] == 0
    assert split.status()["tasks"]["T-01"]["status"] == "pending"


def test_a_unit_cannot_commit_for_another_unit(split, monkeypatch):
    finish_all(split, monkeypatch)
    # web 的分支上一个提交引用了 api 的任务（文件也在 api 的范围里）；另一个同时引用两个单元的任务
    commit_file(split.wt("web"), "src/onboarding/api/sneak.txt", "T-01 替 api 补一个文件")
    branches, problems = develop.precheck(change(split))
    assert "不属于 web 的任务" in "\n".join(problems["web"]) and set(problems) == {"web"}
    git(split.wt("web"), "reset", "-q", "--hard", "HEAD~1")
    commit_file(split.wt("web"), "src/onboarding/web/both.txt", "T-02 T-01 一起做")
    _, problems = develop.precheck(change(split))
    assert "不属于 web 的任务" in "\n".join(problems["web"])
    code, out = split.run("develop", "merge")
    assert code == 2 and "未做任何合并" in out and not split.status().get("merges")


def test_v4_attributes_each_merged_commit_to_its_unit(split, monkeypatch):
    """合并之后的权威核对：绕过合并前检查、手工把一个替别的单元提交的分支合进来，V4 照样认得出是哪个单元带进来的。"""
    finish_all(split, monkeypatch)
    assert split.run("develop", "merge")[0] == 0
    assert split.check()["V4"]["status"] == "pass"
    commit_file(split.wt("web"), "src/onboarding/api/sneak.txt", "T-01 替 api 补一个文件")  # 文件在 T-01 的范围里，单看范围是合规的
    git(split.work, "merge", "--no-ff", "-q", "-m", "手工合并", f"wt/{CHG}/web")
    with change(split).locked_status() as status:  # 引擎合并时会记下的那一条
        status["merges"].append({"unit": "web", "commit": git(split.work, "rev-parse", "HEAD")})
    r = split.check()["V4"]
    assert r["status"] == "fail" and "不属于 web 的任务" in "\n".join(r["messages"])


def test_outbox_only_runs_commands_for_the_unit_whose_workspace_it_is(split):
    project = Project(split.root)
    path = split.wt("web") / ".aipm" / "outbox.jsonl"
    refuse = lambda entry: agents._outbox_refusal(project, path, entry)
    assert refuse({"role": "dev", "unit": "api", "change": CHG, "argv": ["task", "done", "T-01"]})
    assert refuse({"role": "test", "unit": "web", "change": CHG, "argv": ["task", "done", "T-02"]})
    assert refuse({"role": "dev", "change": CHG, "argv": ["task", "done", "T-02"]})  # 没写单元：按旧写法是 dev，不是 web
    assert refuse({"role": "dev", "unit": "web", "change": CHG, "argv": ["task", "done", "T-02"]}) is None


# ---------- 验证类的单元看不到实现 ----------

@pytest.fixture
def merged_units(split, monkeypatch):
    finish_all(split, monkeypatch)
    code, out = split.run("develop", "merge")
    assert code == 0, out
    return split


@pytest.mark.parametrize("unit", ["checks", "journeys"])
def test_verification_units_cannot_read_the_implementation(merged_units, unit):
    ws = merged_units
    w = who(ws, unit)
    assert (ws.work / FILES["T-01"]).is_file()  # 变更分支上已经合并了实现
    for command in (f"git show wt/{CHG}/api:{FILES['T-01']}", f"git show wt/{CHG}/web:{FILES['T-02']}", f"git log chg/{CHG}",
                    f"git diff chg/{CHG} -- {FILES['T-01']}", f"git show chg/{CHG}:{FILES['T-06']}", f"cd {ws.wt('api')}"):
        assert guard.decide_bash(w, command), f"{unit} 不应该能运行：{command}"
    assert guard.decide_read(w, "Read", {"file_path": str(ws.wt("api") / FILES["T-01"])})
    assert guard.decide_read(w, "Read", {"file_path": str(ws.work / FILES["T-02"])})
    own = next(t for t in TASKS if t["unit"] == unit)
    assert guard.decide_bash(w, f"git diff chg/{CHG} -- {FILES[own['id']]}") is None  # 自己范围里的文件可以对比
    # 同步之后工作区里也没有实现：只拿上游文档和契约
    develop.sync(change(ws))
    assert not any((ws.wt(unit) / FILES[t]).exists() for t in ("T-01", "T-02", "T-05", "T-06"))
    assert all((ws.wt(u) / FILES["T-03"]).is_file() for u in ("api", "web"))  # 实现类的单元合并了变更分支，看得到测试


def test_code_review_words_do_not_reach_verification_units(merged_units):
    ws = merged_units
    c = change(ws)
    review.request(c, None, "engine", "code")
    secret = "实现里 if step > 3 写成了 >="
    review.verdict(c, "reviewer", "rv", "AC-1", "fail", "TS-01", secret, "code", owner="checks")
    review.done(c, "reviewer", "rv", "code")
    msgs, owned = review.gate(c, "code")
    routed = owners.route(c, "develop", [gates.Result("V10", "代码审查", "fail", msgs, owned=owned)])
    assert set(routed.units()) == {"checks"} and secret not in json.dumps(routed.owned, ensure_ascii=False)
    review.request(c, None, "engine", "code")
    review.verdict(c, "reviewer", "rv", "AC-1", "fail", "TS-01", secret, "code", owner="web")
    review.done(c, "reviewer", "rv", "code")
    msgs, owned = review.gate(c, "code")
    routed = owners.route(c, "develop", [gates.Result("V10", "代码审查", "fail", msgs, owned=owned)])
    assert set(routed.units()) == {"web"} and secret in json.dumps(routed.owned, ensure_ascii=False)
    review.request(c, None, "engine", "code")
    with pytest.raises(Exception, match="只能交给被审内容的作者"):
        review.verdict(c, "reviewer", "rv", "AC-1", "fail", "TS-01", "x", "code", owner="mobile")


def test_status_shows_a_verification_unit_only_its_own_rework(merged_units, monkeypatch):
    ws = merged_units
    owners.send_back(change(ws), "api", "tests", ["测试输出：api 的 handler 返回了 500"])
    owners.send_back(change(ws), "journeys", "evidence", ["TS-02：用例不见了"])
    as_unit(ws, monkeypatch, "checks")
    out = ws.run("status")[1]
    assert "500" not in out and "TS-02" not in out
    as_unit(ws, monkeypatch, "journeys")
    out = ws.run("status")[1]
    assert "500" not in out and "journeys 被退回返工" in out
    as_unit(ws, monkeypatch, "web")
    assert "api 被退回返工" in ws.run("status")[1]
    # 验证类的会话报一个实现类单元的名字：对不上，谁的返工原因都看不到
    as_unit(ws, monkeypatch, "checks")
    monkeypatch.setenv("AIPM_UNIT", "api")
    out = ws.run("status")[1]
    assert "500" not in out and "被退回返工" not in out


# ---------- 合并：确定的顺序，冲突时撤销 ----------

def test_merge_follows_the_declared_order(merged_units):
    s = merged_units.status()
    assert [m["unit"] for m in s["merges"]] == ["api", "web", "checks", "journeys"]
    assert set(s["merged"]) == {"api", "web", "checks", "journeys"}


def test_a_conflicting_unit_is_undone_and_handed_to_a_person(split, monkeypatch):
    finish_all(split, monkeypatch)
    # 人在变更的工作区里先提交了 web 要写的同一个文件：合并 web 时冲突
    commit_file(split.work, FILES["T-02"], "T-02 人先改了", "人写的\n")
    code, out = split.run("develop", "merge")
    assert code == 2 and "合并 web 时冲突" in out
    assert git(split.work, "status", "--porcelain") == ""  # 没有留下半合并的状态
    assert not (Path(git(split.work, "rev-parse", "--git-dir")) / "MERGE_HEAD").exists()
    assert [m["unit"] for m in split.status()["merges"]] == ["api"]  # 顺序在前的已经整个合进来，web 和之后的都没合


# ---------- 归属 ----------

def test_failures_land_on_units(merged_units):
    c = change(merged_units)
    R = gates.Result
    routed = owners.route(c, "develop", [
        R("V1", "任务", "fail", ["未完成的任务：T-02、T-06"]),
        R("V7", "证据", "fail", ["TS-02：测试结果里没有名字带 TS-02 的用例"]),
        R("V8", "旧测试", "fail", ["tests/unit/onboarding/old.test.ts：CHG-0000 的 TS-01 的用例不见了"]),
        R("Q1", "构建", "fail", ["构建失败"], owned={"role:dev": ["构建失败"]}),
    ])
    got = {u: sorted(g) for u, g in routed.units().items()}
    assert got == {"api": ["Q1", "V1"], "web": ["Q1", "V1"], "journeys": ["V7"], "checks": ["V8"]}, got
    assert not routed.human


def test_a_stable_test_failure_goes_to_the_implementation_units_covering_it(merged_units):
    c = change(merged_units)
    routed = owners.route(c, "develop", [gates.Result("V2", "测试", "fail", ["测试命令失败"])])
    assert set(routed.units()) == {"api", "web"} and not routed.human  # 认不出是哪个测试：全部实现类的单元
    assert owners.implementers(c, {"AC-1"}) == ["api", "web"] and owners.implementers(c, {"AC-9"}) == ["api", "web"]


def test_send_back_reopens_only_that_units_tasks(merged_units):
    c = change(merged_units)
    ok, note = owners.send_back(c, "api", "tests", ["测试不过"])
    s = merged_units.status()
    assert ok and [t for t, v in s["tasks"].items() if v["status"] == "pending"] == ["T-01", "T-05", "T-06"]
    assert list(s["rework"]) == ["api"]


# ---------- 会话：每个单元一个，任务多时分几次，数量受 max_parallel 限制 ----------

AGENT = r'''
import os, re, subprocess, sys, time
from pathlib import Path
files = {FILES}
unit = os.environ.get("AIPM_UNIT", "")
log = Path(os.environ["AIPM_STATE_ROOT"]) / ".aipm" / "fake" / "units.log"
with log.open("a") as f:
    f.write(f"B {unit}\n")
prompt = os.environ.get("AIPM_PROMPT", "")
lazy = Path(os.environ["AIPM_STATE_ROOT"]) / ".aipm" / "fake" / f"lazy-{unit}"
m = re.search(r"要做的事：完成任务 ([T0-9, -]+)", prompt)
for task in re.findall(r"T-\d+", m.group(1) if m and not lazy.exists() else ""):
    path = Path(files[task])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n")
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", f"{task} 做完"], check=True)
    subprocess.run([sys.executable, "-m", "aipm", "task", "done", task], check=True, env={**os.environ, "PYTHONPATH": "{SRC}"})
time.sleep(0.3)
with log.open("a") as f:
    f.write(f"E {unit}\n")
'''


def fake_units(ws, **settings) -> Path:
    fake = ws.root / ".aipm" / "fake"
    fake.mkdir(parents=True, exist_ok=True)
    (fake / "agent.py").write_text(AGENT.replace("{FILES}", repr(FILES)).replace("{SRC}", SRC), encoding="utf-8")
    run = f'"{sys.executable}" "$AIPM_STATE_ROOT/.aipm/fake/agent.py"'
    review = (f'PYTHONPATH="{SRC}" "{sys.executable}" -m aipm review verdict AC-1 pass --kind code --evidence "TS-01 TS-02"; '
              f'PYTHONPATH="{SRC}" "{sys.executable}" -m aipm review done --kind code')
    use_agents(ws, {"dev": run, "test": run, "e2e": run, "reviewer": review}, **settings)
    set_config(ws, "  max_tasks_per_session: 5", "  max_tasks_per_session: 1")
    return fake / "units.log"


def sessions(log: Path) -> list[tuple[str, str]]:
    return [tuple(line.split()) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []


def most_at_once(log: Path) -> int:
    running = top = 0
    for kind, _ in sessions(log):
        running += 1 if kind == "B" else -1
        top = max(top, running)
    return top


def test_a_unit_with_more_tasks_than_a_session_holds_is_done_over_several_sessions(split):
    fake_units(split)
    jobs = dispatch(split, "--dry-run")[0]["jobs"]
    api = next(j for j in jobs if j.get("unit") == "api")
    assert api["batch"] == ["T-01"] and api["key"] == f"{CHG}:api:tasks" and api["role"] == "dev"
    assert any("还有 2 个任务（T-05、T-06）留给下一次会话" in d for d in api["details"])
    assert {j["unit"] for j in jobs if j.get("unit")} == {"api", "web", "checks", "journeys"}
    dispatch(split)
    jobs = dispatch(split, "--dry-run")[0]["jobs"]
    assert [j["batch"] for j in jobs if j.get("unit") == "api"] == [["T-05"]]  # 依赖 T-01 的排在前面，带上还没做完的
    dispatch(split)
    dispatch(split)
    s = split.status()
    assert all(v["status"] == "done" for v in s["tasks"].values()), s["tasks"]
    log = split.root / ".aipm" / "fake" / "units.log"
    counts = {u: sum(1 for k, x in sessions(log) if k == "B" and x == u) for u in ("api", "web", "checks", "journeys")}
    assert counts == {"api": 3, "web": 1, "checks": 1, "journeys": 1}, counts
    state = agents.load_state(Project(split.root))
    assert state[f"{CHG}:api:tasks"]["batch"] == ["T-06"]


@pytest.mark.parametrize("parallel", [1, 2])
def test_sessions_stay_within_max_parallel(split, parallel):
    log = fake_units(split, max_parallel=parallel)
    dispatch(split)
    assert len([s for s in sessions(log) if s[0] == "B"]) == 4  # 四个单元各一个会话
    assert most_at_once(log) <= parallel


def test_a_unit_that_makes_no_progress_is_handed_over_as_before(split):
    log = fake_units(split)
    (split.root / ".aipm" / "fake" / "lazy-web").write_text("1", encoding="utf-8")
    dispatch(split, "--rounds", "4")
    s = split.status()
    assert s["state"] == "blocked" and "web" in (s.get("paused") or {}).get("quote", "") + s["blocked_reason"]
    assert agents.load_state(Project(split.root))[f"{CHG}:web:tasks"]["no_progress"] >= 2
    assert sum(1 for k, u in sessions(log) if k == "B" and u == "web") == 2


def test_four_units_from_plan_to_release_with_fake_agents(split, monkeypatch):
    """两个实现类加两个验证类的单元，用假 agent 从进入 develop 走到发布。"""
    fake_units(split)
    for _ in range(6):
        dispatch(split)
        if split.status()["stage"] != "develop":
            break
    s = split.status()
    assert s["stage"] == "deploy", (s["stage"], s["state"], s.get("blocked_reason"))
    assert [m["unit"] for m in s["merges"]] == ["api", "web", "checks", "journeys"]
    write_release_plan(split)
    split.commit_all("发布方案")
    assert split.run("submit")[0] == 0
    assert split.run("approve", "--by", "alice")[0] == 0
    code, out = split.run("deploy", "run", "--by", "alice")
    assert code == 0, out
    assert split.status()["stage"] in ("maintain", "deploy") and split.status()["state"] in ("in_progress", "done", "awaiting_evaluation")


# ---------- 配置：按单元的名字或种类 ----------

def test_models_commands_and_prompts_can_be_configured_per_unit(split):
    project = Project(split.root)
    text = (split.root / "aipm.yaml").read_text(encoding="utf-8")
    text = text.replace("    default: fable\n    planner: fable", '    default: fable\n    "unit:web": haiku\n    dev: sonnet\n    planner: fable')
    text = text.replace("    dev: []                      # 例如", '    "unit:web": ["npm test"]\n    dev: []                      # 例如')
    (split.root / "aipm.yaml").write_text(text, encoding="utf-8")
    (split.root / "prompts" / "units").mkdir(parents=True)
    (split.root / "prompts" / "units" / "web.md").write_text("# web 单元专用的提示词\n", encoding="utf-8")
    project = Project(split.root)
    jobs = {j.unit: j for j in agents.plan(project)[0] if j.unit}
    assert agents.model_for(project, jobs["web"]) == "haiku" and agents.model_for(project, jobs["api"]) == "sonnet"
    assert agents.prompt_for(project, jobs["web"]).startswith("# web 单元专用的提示词")
    assert "你是工作单元 api" in agents.prompt_for(project, jobs["api"])
    assert guard.decide_bash(who(split, "web"), "npm test") is None
    assert guard.decide_bash(who(split, "api"), "npm test")  # 只给 web 加的


def test_the_engine_has_no_division_names():
    """单元的名字只来自追溯链：引擎的源码里不出现具体的分工。"""
    words = re.compile(r"前端|后端|frontend|backend", re.I)
    found = [p.name for p in (Path(SRC) / "aipm").glob("*.py") if words.search(p.read_text(encoding="utf-8"))]
    assert found == []


# ---------- 旧写法照旧 ----------

def test_legacy_traces_are_one_unit_per_role(dev):
    trace = dev.trace()
    assert not units.declared(trace)
    assert [(u.id, u.role) for u in units.with_tasks(trace)] == [("dev", "dev"), ("test", "test")]
    assert units.session_unit(trace, "dev", None).id == "dev"  # 会话没写单元：单元就是角色
    assert units.session_unit(trace, "test", "dev") is None  # 角色和单元对不上


def test_a_verification_session_naming_an_implementation_unit_gains_nothing(merged_units):
    """验证类的会话报了一个实现类单元的名字（AIPM_UNIT 对不上 AIPM_ROLE）：读不到那个单元合并进来的实现。"""
    ws = merged_units
    work = ws.wt("checks")
    api_tip = ws.status()["merged"]["api"]
    honest = guard.Who(Project(ws.root), "test", CHG, None, work, work, unit="checks")
    lying = guard.Who(Project(ws.root), "test", CHG, None, work, work, unit="api")
    for w in (honest, lying):
        assert guard.decide_bash(w, f"git show {api_tip}:{FILES['T-01']}"), w.unit
        assert guard.decide_bash(w, f"git log {api_tip}"), w.unit


def test_another_units_progress_is_not_this_units_progress(split, monkeypatch):
    """并行的几个单元共用一份 status.yaml：别的单元把自己的任务标成完成，不算这个单元的进展（不然什么都没做的会话
    只要和有进展的会话并行，就一直算“有进展”，轮不到交给人，而且结果取决于谁先结束）。"""
    ws = split
    project = Project(ws.root)
    job = lambda unit, role: agents.Job(f"{CHG}:{unit}:tasks", "agent", role, CHG, ws.wt(unit), "x", unit=unit)
    web, api = job("web", "dev"), job("api", "dev")
    before_web, before_api = agents.fingerprint(project, web), agents.fingerprint(project, api)
    as_unit(ws, monkeypatch, "api")
    assert ws.run("task", "start", "T-01")[0] == 0
    assert agents.fingerprint(project, web) == before_web      # api 的任务动了：web 没有进展
    assert agents.fingerprint(project, api) != before_api      # api 自己有进展
    as_unit(ws, monkeypatch, "web")
    assert ws.run("task", "start", "T-02")[0] == 0
    assert agents.fingerprint(project, web) != before_web      # web 自己的任务动了才算
