"""项目配置的读写（03-workbench.md 9.12，02-engine.md 27.4）：aipm config get / set / approver。

读谁都能运行；改只能由人运行（命令和 Bash 守卫两处拒绝 agent）。改只动主检出里 aipm.yaml 的目标那几行：注释和别的内容
一字不变；改完重新解析核对，核对不过就不写；不提交、不推送、不签名、不写状态和流转记录；输出说明改动要提交到主干才在
CI 和别的机器上生效。
"""
from __future__ import annotations

import difflib
import json
import threading
import time

import pytest
import yaml

from aipm import configedit, history, signing
from aipm.repo import Project
from conftest import signing_key
from test_bash_guard import no, ok
from test_develop import dev, git, started  # noqa: F401


def text(ws) -> str:
    return (ws.root / "aipm.yaml").read_text(encoding="utf-8")


def changed_lines(before: str, after: str) -> tuple[list[str], list[str]]:
    removed, added = [], []
    for line in difflib.ndiff(before.splitlines(), after.splitlines()):
        if line.startswith("- "):
            removed.append(line[2:])
        elif line.startswith("+ "):
            added.append(line[2:])
    return removed, added


def get(ws, *key: str) -> dict:
    code, out = ws.run("config", "get", *key, "--json")
    assert code == 0, out
    return json.loads(out)


def pub(name: str) -> str:
    return signing_key(name)[1]


def approvers(ws) -> list[dict]:
    return yaml.safe_load(text(ws))["approvals"]["approvers"]


def state_commits(ws) -> str:
    return git(ws.root, "rev-list", "--count", "refs/heads/aipm-state")


# ---------- 读 ----------

def test_get_shows_the_file_and_the_trunk_values(dev):
    data = get(dev)
    assert set(data["items"]) == {"base_branch", "approvals.approvers", "agents.command", "commands.test",
                                  "commands.test_report", "commands.mutation", "test_evidence.mutation", "isolation.mode",
                                  "isolation.session.replace_claude_sandbox", "agents.env"}
    assert data["items"]["agents.env"]["value"] == [] and data["items"]["agents.env"]["same"] is True
    assert data["base_branch"] == "main" and data["trunk_problem"] is None and data["pending"] == []
    item = data["items"]["base_branch"]
    assert item == {"what": "主干分支", "value": "main", "trunk": "main", "same": True}
    assert [a["name"] for a in data["items"]["approvals.approvers"]["value"]] == ["alice", "bob"]
    assert data["approver_problems"] == []
    one = get(dev, "commands.test")
    assert list(one["items"]) == ["commands.test"]
    code, out = dev.run("config", "get")
    assert code == 0 and "主干分支" in out and "alice" in out


def test_get_outside_git_has_no_trunk(ws):
    data = get(ws)
    assert data["trunk_problem"] and all(i["trunk"] is None and i["same"] is None for i in data["items"].values())


def test_get_rejects_an_unknown_key(ws):
    code, out = ws.run("config", "get", "secrets.token")
    assert code == 2 and "commands.test" in out


def test_get_is_read_only_and_open_to_agents(started, monkeypatch):
    before = (text(started), state_commits(started), len(history.read(Project(started.root))))
    started.as_role(monkeypatch, "dev")
    assert started.run("config", "get", "--json")[0] == 0
    started.as_role(monkeypatch, None)
    ok(started, "dev", "aipm config get --json")
    ok(started, "dev", "aipm config get base_branch")
    assert (text(started), state_commits(started), len(history.read(Project(started.root)))) == before


# ---------- 改一项 ----------

@pytest.mark.parametrize("key, value, line", [
    ("commands.test", "pytest -q tests", '  test: "pytest -q tests"                       # 例如 "npm test" 或 "pytest -q"'),
    ("agents.command", "claude -p --output-format stream-json", '  command: "claude -p --output-format stream-json"'),
])
def test_set_changes_only_that_line_and_keeps_its_comment(dev, key, value, line):
    before = text(dev)
    head = git(dev.root, "rev-parse", "HEAD")
    code, out = dev.run("config", "set", key, value, "--json")
    assert code == 0, out
    data = json.loads(out)
    assert data["changed"] is True and data["value"] == value and data["committed"] is False and "提交到主干" in data["next"]
    removed, added = changed_lines(before, text(dev))
    assert len(removed) == 1 and added == [line]
    parsed_before, parsed_after = yaml.safe_load(before), yaml.safe_load(text(dev))
    section, name = key.split(".")
    parsed_before[section][name] = value
    assert parsed_after == parsed_before
    assert git(dev.root, "rev-parse", "HEAD") == head and "aipm.yaml" in git(dev.root, "status", "--porcelain")  # 没有提交
    shown = get(dev, key)
    assert shown["pending"] == [key] and shown["items"][key]["trunk"] != value and shown["items"][key]["value"] == value
    assert "还没提交到主干" in dev.run("config", "get")[1]


def test_set_with_the_same_value_changes_nothing(dev):
    before = text(dev)
    code, out = dev.run("config", "set", "base_branch", "main", "--json")
    assert code == 0 and json.loads(out)["changed"] is False and text(dev) == before


def test_set_base_branch_needs_an_existing_branch_that_is_not_the_engines(dev):
    git(dev.root, "branch", "trunk")
    before = text(dev)
    for value, why in (("nope", "本地没有分支 nope"), ("aipm-state", "引擎自己用的分支"), ("chg/CHG-0001", "引擎自己用的分支"),
                       ("two words", "不能有空白")):
        code, out = dev.run("config", "set", "base_branch", value)
        assert code == 2 and why in out, out
        assert text(dev) == before
    assert dev.run("config", "set", "base_branch", "trunk")[0] == 0
    removed, added = changed_lines(before, text(dev))
    assert (removed, added) == (["base_branch: main"], ["base_branch: trunk"])
    assert Project(dev.root).base == "trunk"


def test_set_base_branch_outside_git_is_refused(ws):
    code, out = ws.run("config", "set", "base_branch", "main")
    assert code == 2 and "不在 git 仓库里" in out


def test_commands_must_be_one_non_empty_line(ws):
    before = text(ws)
    assert "不能是空的" in ws.run("config", "set", "commands.test", "  ")[1]
    assert "写成一行" in ws.run("config", "set", "commands.test", "pytest\nrm -rf /")[1]
    assert text(ws) == before


def test_values_with_yaml_specials_are_quoted_and_read_back_exactly(ws):
    for value in ('sh -c "echo: #1"', "yes", "123", "a: b", "{x}", "'单引号'", "中文 命令"):
        assert ws.run("config", "set", "commands.test", value)[0] == 0
        assert Project(ws.root).config["commands"]["test"] == value


def test_a_key_that_is_missing_is_added(ws):
    path = ws.root / "aipm.yaml"
    path.write_text(text(ws).replace('  test: ""                       # 例如 "npm test" 或 "pytest -q"\n', ""), encoding="utf-8")
    before = text(ws)
    assert ws.run("config", "set", "commands.test", "make test")[0] == 0
    removed, added = changed_lines(before, text(ws))
    assert removed == [] and added == ['  test: "make test"']


def test_unsupported_layouts_are_refused_with_the_line_and_the_file_is_untouched(ws):
    path = ws.root / "aipm.yaml"
    original = text(ws)
    folded = original.replace('  test: ""                       # 例如 "npm test" 或 "pytest -q"', "  test: >\n    pytest\n    -q")
    path.write_text(folded, encoding="utf-8")
    code, out = ws.run("config", "set", "commands.test", "make test")
    assert code == 2 and "第 52 行" in out and "手工改" in out
    assert text(ws) == folded
    anchored = original.replace('  test: ""                       # 例如 "npm test" 或 "pytest -q"', "  test: &t make")
    path.write_text(anchored, encoding="utf-8")
    code, out = ws.run("config", "set", "commands.test", "make test")
    assert code == 2 and "第 52 行" in out and text(ws) == anchored
    flow = original.replace("commands:\n  test:", "commands: {test: x}\nold_commands:\n  test:", 1)
    path.write_text(flow, encoding="utf-8")
    code, out = ws.run("config", "set", "commands.test", "make test")
    assert code == 2 and "手工改" in out and text(ws) == flow


# ---------- 隔离的两个开关（工作台的接入和设置页，03-workbench.md 第 2 节） ----------

def template_isolation() -> str:
    """模板里的 isolation 这一节（测试的项目在 init 之后去掉了它，见 conftest）。"""
    import re
    from aipm.repo import resource_root
    template = (resource_root() / "templates" / "config" / "aipm.yaml").read_text(encoding="utf-8")
    return re.search(r"^isolation:\n(?:[ ]+.*\n)*", template, flags=re.M).group(0)


def with_isolation(ws) -> str:
    path = ws.root / "aipm.yaml"
    path.write_text(text(ws) + "\n" + template_isolation(), encoding="utf-8")
    return text(ws)


def test_isolation_switches_change_only_their_line_and_are_read_back(ws):
    from aipm import isolation
    assert get(ws)["items"]["isolation.mode"]["value"] is None  # 没有这一节的旧项目
    before = with_isolation(ws)
    assert get(ws)["items"]["isolation.mode"]["value"] == "required"
    assert get(ws)["items"]["isolation.session.replace_claude_sandbox"]["value"] is False
    code, out = ws.run("config", "set", "isolation.session.replace_claude_sandbox", "true", "--json")
    assert code == 0, out
    data = json.loads(out)
    assert data["changed"] is True and data["old"] is False and data["value"] is True
    removed, added = changed_lines(before, text(ws))
    assert removed == ["    replace_claude_sandbox: false"] and added == ["    replace_claude_sandbox: true"]
    assert isolation.settings(Project(ws.root))["session_replace_sandbox"] is True
    assert ws.run("config", "set", "isolation.mode", "warn")[0] == 0
    assert isolation.settings(Project(ws.root))["mode"] == "warn"
    removed, added = changed_lines(before, text(ws))
    assert sorted(added) == ["    replace_claude_sandbox: true", "  mode: warn"]
    parsed = yaml.safe_load(before)
    parsed["isolation"]["mode"], parsed["isolation"]["session"]["replace_claude_sandbox"] = "warn", True
    assert yaml.safe_load(text(ws)) == parsed  # 别的一字没变
    code, out = ws.run("config", "set", "isolation.session.replace_claude_sandbox", "true", "--json")
    assert code == 0 and json.loads(out)["changed"] is False


def test_test_evidence_settings_can_be_set(ws):
    """接入之后工作台要能填的两项：不填的话，每个新增函数的变更都停在 V7。"""
    report = "pytest -q -x --junitxml={report} {tests}"
    assert ws.run("config", "set", "commands.test_report", report)[0] == 0
    for value in ("required", "off"):
        assert ws.run("config", "set", "test_evidence.mutation", value)[0] == 0
        assert get(ws)["items"]["test_evidence.mutation"]["value"] == value
    config = Project(ws.root).config
    assert config["commands"]["test_report"] == report and config["test_evidence"]["mutation"] == "off"
    code, out = ws.run("config", "set", "test_evidence.mutation", "maybe")
    assert code == 2 and "只能是" in out


@pytest.mark.parametrize("key, value", [("isolation.mode", "off"), ("isolation.mode", ""), ("isolation.session.replace_claude_sandbox", "yes"),
                                        ("isolation.session.replace_claude_sandbox", "True")])
def test_isolation_switches_take_only_their_values(ws, key, value):
    before = text(ws)
    code, out = ws.run("config", "set", key, value)
    assert code == 2 and "只能是" in out and text(ws) == before


def test_isolation_keys_that_are_missing_are_added_at_the_right_depth(ws):
    path = ws.root / "aipm.yaml"
    old_project = text(ws)
    original = with_isolation(ws)
    no_switch = "\n".join(l for l in original.splitlines() if not l.startswith("    replace_claude_sandbox:")) + "\n"
    path.write_text(no_switch, encoding="utf-8")
    assert ws.run("config", "set", "isolation.session.replace_claude_sandbox", "true")[0] == 0
    removed, added = changed_lines(no_switch, text(ws))
    assert removed == [] and added == ["    replace_claude_sandbox: true"]
    assert yaml.safe_load(text(ws))["isolation"]["session"]["replace_claude_sandbox"] is True
    # 旧项目没有 isolation 这一节：连同上面几层一起加在文件末尾
    data = yaml.safe_load(old_project)
    assert "isolation" not in data
    path.write_text(old_project, encoding="utf-8")
    assert ws.run("config", "set", "isolation.session.replace_claude_sandbox", "false")[0] == 0
    removed, added = changed_lines(old_project, text(ws))
    assert removed == [] and added == ["isolation:", "  session:", "    replace_claude_sandbox: false"]
    assert ws.run("config", "set", "isolation.mode", "required")[0] == 0
    got = yaml.safe_load(text(ws))
    assert got["isolation"] == {"session": {"replace_claude_sandbox": False}, "mode": "required"}
    del got["isolation"]
    assert got == data


def test_a_one_line_section_is_refused_for_a_nested_key(ws):
    path = ws.root / "aipm.yaml"
    flow = text(ws) + "isolation: {mode: required, session: {replace_claude_sandbox: false}}\n"
    path.write_text(flow, encoding="utf-8")
    code, out = ws.run("config", "set", "isolation.session.replace_claude_sandbox", "true")
    assert code == 2 and "手工改" in out and text(ws) == flow


def test_a_check_that_fails_after_editing_refuses_to_write():
    """核对：解析出来的内容除了目标，别的地方变了（这里用一个解析器会读成别的值的写法），不写。"""
    doc = "commands:\n  test: x\n  test: y\n"  # 重复的键：替换第一行之后解析出来仍是第二行的值
    with pytest.raises(configedit.Unsupported, match="核对不过"):
        configedit.set_scalar(doc, "commands.test", "z")


# ---------- 审批人 ----------

def test_add_an_approver_with_a_stage_limited_permission(ws):
    before = text(ws)
    code, out = ws.run("config", "approver", "add", "--name", "carol", "--public-key", pub("carol"), "--can", "approve:deploy,reject",
                       "--forge", "carol-gh", "--json")
    assert code == 0, out
    data = json.loads(out)
    assert data["approver"] == {"name": "carol", "key": pub("carol"), "can": ["approve:deploy", "reject"], "forge": "carol-gh"}
    removed, added = changed_lines(before, text(ws))
    assert removed == [] and len(added) == 4 and added[0] == "    - name: carol"
    expected = yaml.safe_load(before)
    expected["approvals"]["approvers"].append(data["approver"])
    assert yaml.safe_load(text(ws)) == expected
    found = next(a for a in signing.approvers(Project(ws.root)) if a["name"] == "carol")
    assert found["can"] == ["approve:deploy", "reject"] and found["forge"] == "carol-gh"
    assert signing.may(Project(ws.root), "carol", "approve", "deploy") and not signing.may(Project(ws.root), "carol", "approve", "plan")


def test_add_accepts_a_pub_file_and_refuses_a_private_key(ws):
    key, public = signing_key("dave")
    assert ws.run("config", "approver", "add", "--name", "dave", "--public-key", f"{key}.pub", "--can", "all")[0] == 0
    assert approvers(ws)[-1]["key"] == public
    code, out = ws.run("config", "approver", "add", "--name", "eve", "--public-key", str(key), "--can", "all")
    assert code == 2 and "私钥" in out and "name: eve" not in text(ws)


def test_add_to_the_empty_template_list(tmp_path, monkeypatch, capsys):
    from aipm import cli
    from conftest import Workspace
    monkeypatch.chdir(tmp_path)
    for var in ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_STATE_ROOT"):
        monkeypatch.delenv(var, raising=False)
    assert cli.main(["init"]) == 0
    path = tmp_path / "aipm.yaml"
    from aipm.repo import resource_root
    template = (resource_root() / "templates" / "config" / "aipm.yaml").read_text(encoding="utf-8")
    path.write_text(template, encoding="utf-8")
    ws = Workspace(tmp_path, capsys)
    assert ws.run("config", "approver", "add", "--name", "alice", "--public-key", pub("key"), "--can", "all")[0] == 0
    removed, added = changed_lines(template, text(ws))
    assert removed == ["  approvers: []"] and added[0] == "  approvers:" and added[1] == "    - name: alice"
    assert [a["name"] for a in approvers(ws)] == ["alice"]
    assert "#   - name: ci-bridge" in text(ws)  # 模板里的说明一字不动


@pytest.mark.parametrize("args, why", [
    (["--name", "alice", "--can", "all"], "已经登记过了"),
    (["--name", "c d", "--can", "all"], "不合规"),
    (["--name", "carol", "--can", "everything"], "不认识"),
    (["--name", "carol", "--can", "approve:launch"], "不认识"),
    (["--name", "carol", "--can", "bridge,approve"], "单独登记"),
    (["--name", "carol", "--can", "bridge", "--forge", "c-gh"], "不能对应平台账号"),
])
def test_add_validation(ws, args, why):
    before = text(ws)
    code, out = ws.run("config", "approver", "add", "--public-key", pub("carol"), *args)
    assert code == 2 and why in out, out
    assert text(ws) == before


@pytest.mark.parametrize("key, why", [
    ("not-a-key", "公钥要写成一行"),
    ("ssh-dss AAAAB3NzaC1kc3M= x", "不认识"),
    ("ssh-ed25519 !!!notbase64", "base64"),
    ("ssh-ed25519 AAAAB3NzaC1yc2EAAAADAQABAAABAQAB x", "对不上"),
])
def test_add_refuses_malformed_public_keys(ws, key, why):
    before = text(ws)
    code, out = ws.run("config", "approver", "add", "--name", "carol", "--public-key", key, "--can", "all")
    assert code == 2 and why in out, out
    assert text(ws) == before


def test_update_changes_only_the_lines_of_that_approver(ws):
    before = text(ws)
    code, out = ws.run("config", "approver", "update", "--name", "bob", "--can", "approve", "--can", "deploy", "--forge", "bob-gh")
    assert code == 0, out
    removed, added = changed_lines(before, text(ws))
    assert removed == ["      can: [all]"] and added == ["      can: [approve, deploy]", "      forge: bob-gh"]
    assert approvers(ws)[0]["can"] == ["all"]  # alice 的一样没动
    after = text(ws)
    assert ws.run("config", "approver", "update", "--name", "bob", "--no-forge")[0] == 0
    assert changed_lines(after, text(ws)) == (["      forge: bob-gh"], [])
    assert ws.run("config", "approver", "update", "--name", "bob", "--public-key", pub("carol"))[0] == 0
    assert approvers(ws)[1]["key"] == pub("carol") and approvers(ws)[0]["key"] == pub("key")


def test_update_replaces_a_block_style_list_and_keeps_comments(ws):
    path = ws.root / "aipm.yaml"
    block = text(ws).replace(f'    - name: bob\n      key: "{pub("key")}"\n      can: [all]',
                             f'    - name: bob   # 值班\n      key: "{pub("key")}"\n      can:\n        - approve\n        - deploy  # 只管发布')
    assert block != text(ws)
    path.write_text(block, encoding="utf-8")
    assert ws.run("config", "approver", "update", "--name", "bob", "--can", "all")[0] == 0
    removed, added = changed_lines(block, text(ws))
    assert removed == ["      can:", "        - approve", "        - deploy  # 只管发布"] and added == ["      can: [all]"]
    assert "    - name: bob   # 值班" in text(ws)


def test_update_needs_something_to_change_and_a_known_name(ws):
    assert "没有要改的" in ws.run("config", "approver", "update", "--name", "bob")[1]
    assert "没有 zed" in ws.run("config", "approver", "update", "--name", "zed", "--can", "all")[1]


def test_rename_works_until_the_name_has_signed_something(ws):
    assert ws.run("config", "approver", "rename", "--name", "bob", "--to", "robert")[0] == 0
    assert [(a["name"], a["key"], a["can"]) for a in approvers(ws)] == [("alice", pub("key"), ["all"]), ("robert", pub("key"), ["all"])]
    before = text(ws)
    for to, why in [("alice", "已经登记过"), ("no spaces", "名字"), ("robert", "已经登记过")]:
        code, out = ws.run("config", "approver", "rename", "--name", "robert", "--to", to)
        assert code == 2 and why in out, out
    log = Project(ws.root).state_root / "audit" / "human.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"by": "robert", "payload": "x", "signature": "y"}) + "\n")
    code, out = ws.run("config", "approver", "rename", "--name", "robert", "--to", "bob")
    assert code == 2 and "签过 1 次" in out and text(ws) == before


def test_remove_one_approver_and_refuse_to_remove_the_last_one_who_can_approve(ws):
    before = text(ws)
    assert ws.run("config", "approver", "remove", "--name", "bob")[0] == 0
    removed, added = changed_lines(before, text(ws))
    assert sorted(removed) == sorted(["    - name: bob", f'      key: "{pub("key")}"', "      can: [all]"]) and added == []
    after = text(ws)
    code, out = ws.run("config", "approver", "remove", "--name", "alice")
    assert code == 2 and "没有能批准的人" in out and text(ws) == after
    code, out = ws.run("config", "approver", "update", "--name", "alice", "--can", "deploy")
    assert code == 2 and "没有能批准的人" in out and text(ws) == after
    assert "没有 bob" in ws.run("config", "approver", "remove", "--name", "bob")[1]


def test_removing_the_last_entry_leaves_an_empty_list_not_null(ws):
    assert ws.run("config", "approver", "add", "--name", "carol", "--public-key", pub("carol"), "--can", "bridge")[0] == 0
    text_now = text(ws)
    data = yaml.safe_load(text_now)
    data["approvals"]["approvers"] = [a for a in data["approvals"]["approvers"] if a["name"] == "carol"]
    only = configedit.remove_approver(configedit.remove_approver(text_now, "alice"), "bob")
    assert yaml.safe_load(only) == data
    assert yaml.safe_load(configedit.remove_approver(only, "carol"))["approvals"]["approvers"] == []
    assert "  approvers: []" in configedit.remove_approver(only, "carol")


def test_a_flow_style_approver_list_is_refused(ws):
    path = ws.root / "aipm.yaml"
    flow = text(ws)
    start = flow.index("  approvers:\n")
    end = flow.index("\n\n", start)
    flow = flow[:start] + f'  approvers: [{{name: alice, key: "{pub("key")}", can: [all]}}]' + flow[end:]
    path.write_text(flow, encoding="utf-8")
    code, out = ws.run("config", "approver", "add", "--name", "carol", "--public-key", pub("carol"), "--can", "all")
    assert code == 2 and "写成了一行" in out and "第" in out and text(ws) == flow


# ---------- 只能由人 ----------

# ---------- agents.env：会话还能拿到的环境变量的名字 ----------

TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"


def env_of(ws) -> list:
    return yaml.safe_load(text(ws))["agents"]["env"]


def test_env_add_changes_only_the_flow_list_line_and_get_shows_it(dev):
    before = text(dev)
    head = git(dev.root, "rev-parse", "HEAD")
    code, out = dev.run("config", "env", "add", TOKEN, "--json")
    assert code == 0, out
    data = json.loads(out)
    assert (data["op"], data["name"], data["old"], data["env"], data["changed"], data["committed"]) == ("add", TOKEN, [], [TOKEN], True, False)
    assert "提交到主干" in data["next"]
    removed, added = changed_lines(before, text(dev))
    assert (removed, added) == (["  env: []"], [f"  env: [{TOKEN}]"])
    assert yaml.safe_load(text(dev))["checks"]["env"] == []  # 别的 env 不动
    assert git(dev.root, "rev-parse", "HEAD") == head
    shown = get(dev, "agents.env")
    assert shown["items"]["agents.env"]["value"] == [TOKEN] and shown["items"]["agents.env"]["trunk"] == [] and shown["pending"] == ["agents.env"]
    from aipm import agents
    assert agents.settings(Project(dev.root))["env"] == [TOKEN]
    # 再加一次、加一个已经被前缀覆盖的：不改文件
    same = text(dev)
    assert json.loads(dev.run("config", "env", "add", TOKEN, "--json")[1])["changed"] is False
    assert dev.run("config", "env", "add", "HTTPS_PROXY")[0] == 0
    assert env_of(dev) == [TOKEN, "HTTPS_PROXY"]
    # 删掉
    code, out = dev.run("config", "env", "remove", TOKEN, "--json")
    assert code == 0 and json.loads(out)["env"] == ["HTTPS_PROXY"]
    assert dev.run("config", "env", "remove", "HTTPS_PROXY")[0] == 0
    assert text(dev) == before
    assert json.loads(dev.run("config", "env", "remove", TOKEN, "--json")[1])["changed"] is False and text(dev) == before
    assert same != before


def agents_env_line(ws) -> int:
    """agents 那一节的 env: [] 是第几行（checks 那一节也有一个 env）。"""
    lines = text(ws).splitlines(keepends=True)
    return max(i for i, ln in enumerate(lines) if ln == "  env: []\n")


def replace_agents_env(ws, *new: str) -> str:
    lines = text(ws).splitlines(keepends=True)
    at = agents_env_line(ws)
    out = "".join(lines[:at] + list(new) + lines[at + 1:])
    (ws.root / "aipm.yaml").write_text(out, encoding="utf-8")
    return out


def test_env_add_reports_a_covering_prefix(ws):
    before = replace_agents_env(ws, '  env: ["CLAUDE_*"]\n')
    code, out = ws.run("config", "env", "add", TOKEN, "--json")
    assert code == 0 and json.loads(out)["covered_by"] == "CLAUDE_*" and json.loads(out)["changed"] is False
    assert text(ws) == before


def test_env_edits_a_block_list_line_by_line_and_keeps_comments(ws):
    block = replace_agents_env(ws, "  env:  # 会话的\n", "    - HTTPS_PROXY   # 代理\n")
    assert yaml.safe_load(block)["agents"]["env"] == ["HTTPS_PROXY"]
    assert ws.run("config", "env", "add", TOKEN)[0] == 0
    removed, added = changed_lines(block, text(ws))
    assert removed == [] and added == [f"    - {TOKEN}"]
    assert "# 代理" in text(ws) and env_of(ws) == ["HTTPS_PROXY", TOKEN]
    assert ws.run("config", "env", "remove", "HTTPS_PROXY")[0] == 0
    assert env_of(ws) == [TOKEN] and "# 代理" not in text(ws)
    assert ws.run("config", "env", "remove", TOKEN)[0] == 0
    assert env_of(ws) == [] and "  env: []  # 会话的" in text(ws)


def test_env_is_added_when_agents_has_no_env_key(ws):
    before = replace_agents_env(ws)
    assert "env" not in yaml.safe_load(before)["agents"]
    assert ws.run("config", "env", "add", TOKEN)[0] == 0
    removed, added = changed_lines(before, text(ws))
    assert removed == [] and added == [f"  env: [{TOKEN}]"] and env_of(ws) == [TOKEN]


@pytest.mark.parametrize("name, why", [
    ("lower_case", "不合规"),
    ("1ABC", "不合规"),
    ("ANTHROPIC_*", "不合规"),
    ("A B", "不合规"),
    ("AIPM_SIGNING_KEY", "引擎从不把它交给会话"),
    ("AIPM_BRIDGE_KEY", "引擎从不把它交给会话"),
    ("AIPM_TASK", "引擎从不把它交给会话"),
    ("PATH", "本来就交给会话"),
    ("LC_ALL", "本来就交给会话"),
    ("AIPM_MODEL", "本来就交给会话"),
])
def test_env_add_refuses_bad_or_pointless_names(ws, name, why):
    before = text(ws)
    code, out = ws.run("config", "env", "add", name)
    assert code == 2 and why in out, out
    assert text(ws) == before


def test_env_add_refuses_the_forges_secret(ws):
    path = ws.root / "aipm.yaml"
    path.write_text(text(ws).replace("  secret_env: []", "  secret_env: [GH_TOKEN]", 1), encoding="utf-8")
    from aipm import forge
    assert "GH_TOKEN" in forge.secret_env(Project(ws.root))
    before = text(ws)
    code, out = ws.run("config", "env", "add", "GH_TOKEN")
    assert code == 2 and "代码托管平台的令牌" in out and text(ws) == before


def test_env_refuses_a_value_that_is_not_a_list(ws):
    odd = replace_agents_env(ws, "  env: HTTPS_PROXY\n")
    code, out = ws.run("config", "env", "add", TOKEN)
    assert code == 2 and "不是一个列表" in out and text(ws) == odd


@pytest.mark.parametrize("argv", [
    ("config", "env", "add", TOKEN),
    ("config", "env", "remove", TOKEN),
    ("config", "set", "commands.test", "make test"),
    ("config", "approver", "add", "--name", "mallory", "--public-key", "ssh-ed25519 AAAA", "--can", "all"),
    ("config", "approver", "update", "--name", "alice", "--can", "all"),
    ("config", "approver", "remove", "--name", "bob"),
])
def test_agents_cannot_change_the_config(started, monkeypatch, argv):
    before = text(started)
    started.as_role(monkeypatch, "dev")
    code, out = started.run(*argv)
    assert code == 2 and "只能由人执行" in out
    started.as_role(monkeypatch, None)
    assert text(started) == before
    assert "不是 agent 能运行的命令" in no(started, "dev", "aipm " + " ".join(f"'{a}'" if " " in a else a for a in argv))


def test_changing_the_config_writes_no_state_and_no_record(started):
    before = (state_commits(started), len(history.read(Project(started.root))))
    assert started.run("config", "set", "commands.test", "make test")[0] == 0
    assert started.run("config", "approver", "add", "--name", "carol", "--public-key", pub("carol"), "--can", "all")[0] == 0
    assert (state_commits(started), len(history.read(Project(started.root)))) == before


# ---------- 同时改 ----------

def test_two_changes_at_the_same_time_are_both_kept(dev, monkeypatch):
    """人在设置里改和调度器写测试指令同时发生：读、改、写是一步，后一个在前一个写完的内容上改。"""
    real = configedit.write

    def slow(project, new):
        time.sleep(0.2)  # 没有锁的话，别的改动这时已经读了旧的内容
        real(project, new)

    monkeypatch.setattr(configedit, "write", slow)
    jobs = [lambda p: configedit.set_value(p, "commands.test", "make unit"),
            lambda p: configedit.set_value(p, "agents.command", "claude -p {prompt_file}"),
            lambda p: configedit.env_add(p, "CLAUDE_CODE_OAUTH_TOKEN")]
    threads = [threading.Thread(target=job, args=(Project(dev.root),)) for job in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    now = yaml.safe_load(text(dev))
    assert now["commands"]["test"] == "make unit"
    assert now["agents"]["command"] == "claude -p {prompt_file}"
    assert "CLAUDE_CODE_OAUTH_TOKEN" in now["agents"]["env"]
