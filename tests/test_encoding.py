"""项目命令和 agent 会话的输出不一定是合法的 UTF-8（例如 shell 把多字节字符截断了）。引擎不能因此崩溃。"""
from __future__ import annotations

from aipm import develop
from aipm.repo import Project
from test_deploy import PLAN, deploying, eval_setup, set_config, write_release_plan  # noqa: F401
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401
from test_dispatch import dispatch, use_agents
from test_maintain import live, monitor  # noqa: F401
from test_release import release

BAD = r"printf '\377\n' >&2; printf '\377\n'"  # 标准输出和标准错误各写一个非法字节
SQL = "create table orders (id text);\n"


def test_rehearsal_output(deploying):
    write_release_plan(deploying, rollback=dict(PLAN["rollback"], rehearsal_command=f"{BAD}; echo 回不去; exit 4"))
    messages = "\n".join(deploying.check("deploy")["R5"]["messages"])
    assert "回滚演练失败（退出码 4）" in messages and "回不去" in messages


def test_release_command_output(deploying):
    write_release_plan(deploying, verify={"command": f"{BAD}; echo 不健康; exit 1", "steps": ["检查"]})
    deploying.commit_all("发布后检查会失败")
    release(deploying)
    code, out = deploying.run("deploy", "run", "--by", "alice")
    assert code == 1 and "发布后检查失败" in out and "不健康" in out


def test_test_command_output(started):
    set_config(started, "  test: ", f'  test: "printf \'\\\\377\'; echo 断言失败; exit 1"  # ')
    ok, message, _ = develop.run_tests(Project(started.root).change(CHG))
    assert not ok and "断言失败" in message


def test_conformance_command_output(deploying):
    commit_file(deploying.work, "contracts/schema.sql", "数据契约", SQL)
    set_config(deploying, 'check_schema: ""', "check_schema: \"printf '\\\\377'; echo 列不一致; exit 3\"")
    messages = "\n".join(deploying.check()["R2"]["messages"])
    assert "数据模型核对失败（退出码 3）" in messages and "列不一致" in messages


def test_eval_agent_and_test_output(deploying, monkeypatch):
    eval_setup(deploying, monkeypatch, f'{BAD}; mkdir -p src/util && echo x > src/util/fix.txt')
    set_config(deploying, 'test_command: "test -f {tests}"', "test_command: \"printf '\\\\377'; test -f {tests}\"")
    code, out = deploying.run("eval", "run", "--runs", "3")
    assert code == 0, out


def test_metric_command_output(live):
    set_config(live, 'command: "cat metrics/{query}"', "command: \"printf '\\\\377\\\\n' >&2; printf '\\\\377\\\\n'; echo 0.31\"")
    code, report = monitor(live, "2026-03-10T00:00:00Z")
    assert code == 0 and report["monitors"][0]["value"] == 0.31


def test_agent_session_output(started):
    use_agents(started, {"dev": BAD, "test": BAD})
    results = dispatch(started)[0]["results"]
    assert results and all(r["ok"] for r in results)
    assert all("�" in open(r["log"], encoding="utf-8").read() for r in results)
