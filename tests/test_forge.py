"""合并请求和代码托管平台上的批准回流（审查报告 A4；02-engine.md 第 21 节）。平台是 scripts/fake_forge.py（请求和评审存成 JSON），
远端是临时目录里的裸仓库。不变量（编号同第 21.7 节）：

1. 信任根只有一个：平台上的批准经桥接密钥签名记下（via: forge），G3 照旧核对；伪造的、没签名的、桥接密钥没被允许的都过不了。
   角色会话做不了；会话和检查命令拿不到平台的令牌和桥接密钥。
2. 批准绑定到提交：只对评审的那个提交有效，那个提交要是闸门通过的那个；新提交、撤销、不是登记的审批人、没权限、机器人都不算；
   要求修改记成驳回，不悄悄丢掉。
6. 引擎里不为某个平台写特例。
7. 没配置远端和平台时什么都不变。
"""
from __future__ import annotations

import ast
import json
import os
import sys
from pathlib import Path

import pytest
import yaml

from aipm import agents, checks, gates, guard, history, remote
from aipm.repo import Project
from conftest import signing_key
from test_bash_guard import who
from test_deploy import deploying, set_config, write_release_plan  # noqa: F401
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
FAKE = REPO / "scripts" / "fake_forge.py"
sys.path.insert(0, str(REPO / "scripts"))
import fake_forge  # noqa: E402

BRIDGE = "ci-bridge"


def connect(ws, where: Path, monkeypatch, *, bridge_can=("bridge",), forge_on: bool = True) -> Path:
    """给项目接上远端（裸仓库）和假平台：状态分支和代码分支都推到 origin；alice、bob 在平台上的账号是 alice-gh、bob-gh；
    桥接密钥单独登记（ci-bridge），私钥在 AIPM_BRIDGE_KEY。返回假平台的目录。"""
    bare = where / "remote.git"
    git(where, "init", "-q", "--bare", "-b", "main", str(bare))
    git(ws.root, "remote", "add", "origin", str(bare))
    git(ws.root, "push", "-q", "origin", "main")
    config = ws.root / "aipm.yaml"
    c = yaml.safe_load(config.read_text(encoding="utf-8"))
    c["state"]["remote"] = "origin"
    c["remote"] = {"name": "origin", "timeout_seconds": 30}
    if forge_on:
        run = f"{sys.executable} {FAKE}"
        c["forge"] = {"open": f"{run} open", "update": f"{run} update", "reviews": f"{run} reviews",
                      "bots": ["ci-bot"], "secret_env": ["FORGE_TOKEN"]}
    for a in c["approvals"]["approvers"]:
        a["forge"] = f"{a['name']}-gh"
    key, pub = signing_key("bridge")
    c["approvals"]["approvers"].append({"name": BRIDGE, "key": pub, "can": list(bridge_can)})
    config.write_text(yaml.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")
    platform = where / "forge"
    platform.mkdir(exist_ok=True)
    monkeypatch.setenv("FAKE_FORGE_DIR", str(platform))
    monkeypatch.setenv("FAKE_FORGE_REMOTE", str(bare))
    monkeypatch.setenv("AIPM_BRIDGE_KEY", str(key))
    monkeypatch.setenv("FORGE_TOKEN", "forge-secret")
    return platform


def sync(ws) -> tuple[int, dict]:
    code, out = ws.run("forge", "sync", "--json")
    return code, json.loads(out[out.index("{"):]) if "{" in out else {"raw": out}


def notes(result: dict) -> str:
    return "\n".join(n for c in result.get("changes", []) for n in c["notes"])


@pytest.fixture
def remote_deploy(deploying, tmp_path_factory, monkeypatch):
    """deploy 阶段、等人批准的变更，接上了远端和假平台，请求已经开好。返回（工作区，假平台的目录）。"""
    platform = connect(deploying, tmp_path_factory.mktemp("remote"), monkeypatch)
    assert deploying.run("submit")[0] == 0
    assert deploying.status()["state"] == "awaiting_approval"
    code, r = sync(deploying)
    assert code == 0 and "开了请求 1" in notes(r), r
    return deploying, platform


def head(ws) -> str:
    return git(ws.work, "rev-parse", "HEAD")


def processed(ws) -> dict:
    return json.loads((ws.state / "forge" / f"{CHG}.json").read_text(encoding="utf-8"))["processed"]


# ---------- 不变量 1、2：平台上的批准回流、签名、绑定到提交 ----------

def test_platform_approval_is_bridged_signed_and_bound_to_the_reviewed_commit(remote_deploy):
    ws, platform = remote_deploy
    req = fake_forge.requests(platform)["1"]
    assert req["branch"] == f"chg/{CHG}" and req["author"] == "aipm-bot"
    assert head(ws) in req["body"] and "R1" in req["body"] and "怎么批准" in req["body"]  # 人要看的东西：提交、闸门、做法
    rid = fake_forge.review(platform, "1", "alice-gh", "approved")
    code, r = sync(ws)
    assert code == 0 and r["changes"][0]["decision"] == "approved", r
    s = ws.status()
    assert (s["stage"], s["state"]) == ("deploy", "awaiting_release")
    rec = s["approvals"][-1]
    assert rec["artifact"] == "release" and rec["via"] == "forge" and rec["by"] == "alice" and rec["bridge"] == BRIDGE
    assert rec["forge"] == {"request": "1", "url": "https://forge.invalid/requests/1", "reviewer": "alice-gh", "review": rid,
                            "commit": head(ws), "submitted_at": rec["forge"]["submitted_at"]}
    assert rec["commit"] == head(ws) and json.loads(rec["signed"]["payload"])["on_behalf"] == "alice"
    assert gates.approval_problems(Project(ws.root).change(CHG))[0] == []  # G3
    assert ws.run("deploy", "ready")[0] == 0
    code, out = ws.run("verify")
    assert code == 0 and "没有发现问题" in out, out  # 人的动作日志（含桥接签的）也核对得过
    # 流转记录：决定记在 alice 名下，写明经平台、哪把桥接密钥、依据
    events = [e for e in history.read(Project(ws.root)) if e.get("change") == CHG]
    human = [e for e in events if e["type"] == "human" and e.get("via") == "forge"]
    assert human and human[-1]["actor"] == {"kind": "human", "name": "alice"} and human[-1]["bridge"] == BRIDGE
    moved = [e for e in events if e["type"] == "transition" and e["to"]["state"] == "awaiting_release"]
    assert moved[-1]["actor"] == {"kind": "human", "name": "alice"}
    assert processed(ws)[rid]["result"] == "approved"


@pytest.mark.parametrize("kwargs, why", [
    ({"user": "ci-bot"}, "机器人或引擎自己的账号"),                       # forge.bots
    ({"user": "aipm-bot"}, "机器人或引擎自己的账号"),                     # 请求的作者（引擎自己）
    ({"user": "someone-gh", "bot": True}, "机器人或引擎自己的账号"),      # 平台标成机器人的
    ({"user": "mallory"}, "不是登记的审批人"),
    ({"user": "alice-gh", "state": "commented"}, "只是评论"),
    ({"user": "alice-gh", "commit": "0" * 40}, "不是现在要批准的"),
])
def test_reviews_that_are_not_approvals(remote_deploy, kwargs, why):
    ws, platform = remote_deploy
    rid = fake_forge.review(platform, "1", **{"state": "approved", **kwargs})
    code, r = sync(ws)
    assert code == 0 and r["changes"][0]["decision"] is None
    assert ws.status()["state"] == "awaiting_approval" and ws.status()["approvals"][-1].get("via") != "forge"
    assert processed(ws)[rid]["result"] == "ignored" and why in processed(ws)[rid]["why"]
    assert f"评审 {rid}" in notes(r) and why in notes(r)  # 每一条都写明为什么不算，不悄悄丢掉


def test_a_new_commit_after_the_review_needs_a_new_approval(remote_deploy):
    ws, platform = remote_deploy
    old = head(ws)
    rid = fake_forge.review(platform, "1", "alice-gh", "approved")  # 评审的是 old
    commit_file(ws.work, "changes/CHG-0001/notes.md", "发布前又改了一点")  # 之后分支上又有新提交
    # 状态是等审批，但工作区的提交变了：引擎为新提交重新请人批准，之前的评审不算
    code, r = sync(ws)
    assert code == 0 and r["changes"][0]["decision"] is None
    assert ws.status()["state"] == "awaiting_approval"
    assert processed(ws)[rid]["result"] == "ignored" and "之前提交的" in processed(ws)[rid]["why"]
    assert fake_forge.requests(platform)["1"]["updates"] == 1 and head(ws) != old
    # 对新提交的批准才算
    fake_forge.review(platform, "1", "alice-gh", "approved")
    code, r = sync(ws)
    assert r["changes"][0]["decision"] == "approved" and ws.status()["approvals"][-1]["forge"]["commit"] == head(ws)


def test_a_review_submitted_before_the_request_asked_for_this_stage_does_not_count(remote_deploy):
    ws, platform = remote_deploy
    rid = fake_forge.review(platform, "1", "alice-gh", "approved")
    # 别的路径（本机驳回）让阶段回到进行中、再提交：同一个提交，但这是新的一次请人批准
    assert ws.run("reject", "--by", "bob", "--reason", "先别发")[0] == 0
    assert ws.run("submit")[0] == 0
    code, r = sync(ws)
    assert ws.status()["state"] == "awaiting_approval"
    assert processed(ws)[rid]["result"] == "ignored"


def test_a_dismissed_review_does_not_count(remote_deploy):
    ws, platform = remote_deploy
    rid = fake_forge.review(platform, "1", "alice-gh", "approved")
    fake_forge.dismiss(platform, rid)
    code, r = sync(ws)
    assert ws.status()["state"] == "awaiting_approval" and "撤销" in processed(ws)[rid]["why"]


def test_dismissing_the_review_behind_a_release_confirmation_withdraws_it(remote_deploy):
    ws, platform = remote_deploy
    rid = fake_forge.review(platform, "1", "alice-gh", "approved")
    assert sync(ws)[1]["changes"][0]["decision"] == "approved"
    fake_forge.dismiss(platform, rid)
    code, r = sync(ws)
    s = ws.status()
    assert (s["stage"], s["state"]) == ("deploy", "in_progress") and r["changes"][0]["decision"] == "withdrawn"
    assert s["approvals"][-1]["decision"] == "superseded" and s["approvals"][-1]["via"] == "engine"
    assert "不能发布" in ws.run("deploy", "ready")[1]


def test_changes_requested_is_a_signed_rejection_and_wins_over_an_approval(remote_deploy):
    ws, platform = remote_deploy
    fake_forge.review(platform, "1", "alice-gh", "approved")
    rid = fake_forge.review(platform, "1", "bob-gh", "changes_requested", body="回滚步骤没写数据怎么办")
    code, r = sync(ws)
    s = ws.status()
    assert r["changes"][0]["decision"] == "rejected" and (s["stage"], s["state"]) == ("deploy", "in_progress")
    rec = s["approvals"][-1]
    assert rec["decision"] == "rejected" and rec["by"] == "bob" and rec["via"] == "forge" and "回滚步骤没写数据怎么办" in rec["comment"]
    assert gates.approval_problems(Project(ws.root).change(CHG))[0] == []
    assert processed(ws)[rid]["result"] == "rejected"
    assert any(v["result"] == "superseded" for v in processed(ws).values())  # alice 的批准写明了为什么不算


def test_changes_requested_after_confirmation_withdraws_the_release(remote_deploy):
    ws, platform = remote_deploy
    fake_forge.review(platform, "1", "alice-gh", "approved")
    sync(ws)
    fake_forge.review(platform, "1", "bob-gh", "changes_requested", body="先等一下")
    code, r = sync(ws)
    s = ws.status()
    assert r["changes"][0]["decision"] == "withdrawn" and (s["stage"], s["state"]) == ("deploy", "in_progress")
    assert s["approvals"][-1]["decision"] == "rejected" and s["approvals"][-1]["via"] == "forge"


def test_per_stage_permissions_from_can(remote_deploy):
    ws, platform = remote_deploy
    config = ws.root / "aipm.yaml"
    c = yaml.safe_load(config.read_text(encoding="utf-8"))
    for a in c["approvals"]["approvers"]:
        if a["name"] == "bob":
            a["can"] = ["approve:design"]
    config.write_text(yaml.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")
    rid = fake_forge.review(platform, "1", "bob-gh", "approved")
    code, r = sync(ws)
    assert ws.status()["state"] == "awaiting_approval" and "没有被授权" in processed(ws)[rid]["why"]


def test_gates_are_rerun_before_a_platform_approval_counts(remote_deploy):
    ws, platform = remote_deploy
    (ws.root / ".aipm" / "fail-tests").write_text("x", encoding="utf-8")
    config = ws.root / "aipm.yaml"
    c = yaml.safe_load(config.read_text(encoding="utf-8"))
    c["commands"]["test"] = 'test ! -f "$AIPM_PROJECT_ROOT/.aipm/fail-tests" && ' + c["commands"]["test"]
    config.write_text(yaml.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")
    rid = fake_forge.review(platform, "1", "alice-gh", "approved")
    code, r = sync(ws)
    assert ws.status()["state"] == "awaiting_approval" and processed(ws)[rid]["result"] == "not_counted"
    assert "闸门现在不通过" in processed(ws)[rid]["why"]


def test_a_closed_or_merged_request_does_not_approve(remote_deploy):
    ws, platform = remote_deploy
    rid = fake_forge.review(platform, "1", "alice-gh", "approved")
    fake_forge.set_state(platform, "1", "merged")
    code, r = sync(ws)
    assert ws.status()["state"] == "awaiting_approval" and "不要在平台上合并" in notes(r)
    assert processed(ws)[rid]["result"] == "ignored"


def test_platform_down_is_reported_and_nothing_is_recorded(remote_deploy, monkeypatch):
    ws, platform = remote_deploy
    fake_forge.review(platform, "1", "alice-gh", "approved")
    monkeypatch.setenv("FAKE_FORGE_DOWN", "1")
    code, r = sync(ws)
    assert code == 1 and "forge.reviews 失败" in r["changes"][0]["error"]
    assert ws.status()["state"] == "awaiting_approval"
    monkeypatch.delenv("FAKE_FORGE_DOWN")
    assert sync(ws)[1]["changes"][0]["decision"] == "approved"


@pytest.mark.tampers_state
def test_document_stage_approval_binds_the_documents_to_the_reviewed_commit(tmp_path, tmp_path_factory, monkeypatch, capsys):
    """plan 阶段：平台上批准的是一个提交，记录里的 intent.md 的哈希要和那个提交里的一样（G3 从提交里重新算）。"""
    from aipm import cli
    from conftest import Workspace
    for var in ("AIPM_ROLE", "AIPM_CHANGE", "AIPM_TASK", "AIPM_HOME", "AIPM_STATE_ROOT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q", "-b", "main")
    assert cli.main(["init"]) == 0
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    ws = Workspace(tmp_path, capsys)
    platform = connect(ws, tmp_path_factory.mktemp("remote"), monkeypatch)
    assert ws.run("new", "--title", "新手引导", "--by", "alice")[0] == 0
    ws.to_plan_filled()
    intent = ws.dir / "intent.md"
    intent.write_text(intent.read_text(encoding="utf-8").replace("三步引导", "五步引导"), encoding="utf-8")
    git(ws.work, "add", "-A")
    git(ws.work, "commit", "-q", "-m", "intent 初稿")
    first = head(ws)  # intent.md 是另一个版本
    intent.write_text(intent.read_text(encoding="utf-8").replace("五步引导", "三步引导"), encoding="utf-8")
    git(ws.work, "commit", "-qam", "intent")
    assert ws.run("submit")[0] == 0 and ws.status()["state"] == "awaiting_approval"
    assert "开了请求" in notes(sync(ws)[1])
    body = fake_forge.requests(platform)["1"]["body"]
    assert "AI 做的假设" in body and "引导只在首次登录出现" in body and "待定问题" in body  # 假设和待定问题放在描述里
    fake_forge.review(platform, "1", "alice-gh", "approved")
    assert sync(ws)[1]["changes"][0]["decision"] == "approved"
    s = ws.status()
    assert (s["stage"], s["state"]) == ("design", "in_progress") and s["approvals"][-1]["artifact"] == "intent.md"
    assert _g3(ws) == [] and ws.check()["G1"]["status"] == "pass"
    # 把依据换成一个 intent.md 不同的提交（用桥接密钥重新签）：哈希对不上那个提交
    _edit(ws, lambda st: [r.update(signed=_sign_as(signing_key("bridge")[0], r, forge={**r["forge"], "commit": first}),
                                   forge={**r["forge"], "commit": first}) for r in st["approvals"] if r.get("via") == "forge"])
    assert any("不是记录里批准的版本" in p for p in _g3(ws)), _g3(ws)


# ---------- 不变量 1：伪造的、没签名的、桥接密钥没被允许的记录，G3 判失败 ----------

def _approved(remote_deploy) -> tuple:
    ws, platform = remote_deploy
    fake_forge.review(platform, "1", "alice-gh", "approved")
    assert sync(ws)[1]["changes"][0]["decision"] == "approved"
    return ws, platform


def _edit(ws, fn) -> None:
    path = ws.state_dir / "status.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _g3(ws) -> list[str]:
    return gates.approval_problems(Project(ws.root).change(CHG))[0]


def _sign_as(key: Path, record: dict, **changes) -> dict:
    """用 key 重新签一条（内容改过的）记录：伪造者手里有某把密钥时能做到的事。"""
    import subprocess
    payload = json.loads(record["signed"]["payload"])
    payload.update(changes)
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    sig = subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", str(key), "-n", "aipm"], input=data.encode(), capture_output=True).stdout.decode()
    return {"payload": data, "signature": sig}


@pytest.mark.tampers_state
@pytest.mark.parametrize("tamper, expect", [
    (lambda r, k: r.pop("signed"), "没有签名"),
    (lambda r, k: r.update(signed=_sign_as(k["human"], r)), "不是 ci-bridge 登记的密钥签的"),  # 审批人自己的密钥冒充桥接
    (lambda r, k: r.update(bridge="alice", signed=_sign_as(k["human"], r)), "不是登记的桥接密钥"),
    (lambda r, k: r["forge"].update(reviewer="mallory"), "被签的内容里 forge"),
    (lambda r, k: r.update(by="bob"), "被签的内容里 on_behalf"),
    (lambda r, k: r["forge"].update(commit="0" * 40), "被签的内容里 forge"),
    (lambda r, k: r.update(signed=_sign_as(k["bridge"], r, forge={**r["forge"], "reviewer": "mallory"}),
                           forge={**r["forge"], "reviewer": "mallory"}), "不对应审批人"),   # 桥接密钥签了一个非审批人的评审
    (lambda r, k: r.update(signed=_sign_as(k["bridge"], r, forge={**r["forge"], "commit": "1" * 40}, commit="1" * 40),
                           forge={**r["forge"], "commit": "1" * 40}, commit="1" * 40), "1111111111"),
])
def test_forged_platform_records_fail_g3(remote_deploy, tamper, expect):
    ws, _ = _approved(remote_deploy)
    keys = {"human": signing_key()[0], "bridge": signing_key("bridge")[0]}

    def change(s):
        for r in s["approvals"]:
            if r.get("via") == "forge":
                tamper(r, keys)
    _edit(ws, change)
    problems = _g3(ws)
    assert problems and any(expect in p for p in problems), problems
    assert "不能发布" in ws.run("deploy", "ready")[1]


@pytest.mark.tampers_state
def test_records_stop_counting_when_the_config_no_longer_backs_them(remote_deploy):
    ws, _ = _approved(remote_deploy)
    config = ws.root / "aipm.yaml"
    original = config.read_text(encoding="utf-8")
    for edit, expect in (
            (lambda c: [a.update(can=["bridge:design"]) for a in c["approvals"]["approvers"] if a["name"] == BRIDGE], "不是登记的桥接密钥"),
            (lambda c: c["approvals"].update(approvers=[a for a in c["approvals"]["approvers"] if a["name"] != BRIDGE]), "不是登记的桥接密钥"),
            (lambda c: [a.pop("forge") for a in c["approvals"]["approvers"] if a["name"] == "alice"], "不对应审批人"),
            (lambda c: c["forge"].update(bots=["alice-gh"]), "机器人"),
            (lambda c: [a.update(can=["approve:design"]) for a in c["approvals"]["approvers"] if a["name"] == "alice"], "没有被授权")):
        c = yaml.safe_load(original)
        edit(c)
        config.write_text(yaml.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")
        problems = _g3(ws)
        assert any(expect in p for p in problems), (expect, problems)
    config.write_text(original, encoding="utf-8")
    assert _g3(ws) == []


@pytest.mark.tampers_state
def test_one_platform_review_cannot_be_used_for_two_decisions(remote_deploy):
    ws, _ = _approved(remote_deploy)

    def replay(s):
        again = [dict(r, at="2099-01-01T00:00:00Z", stage="deploy") for r in s["approvals"] if r.get("via") == "forge"]
        s["approvals"] += again
    _edit(ws, replay)
    assert any("已经用于另一次决定" in p for p in _g3(ws))


def test_bridge_key_is_only_a_bridge(remote_deploy, monkeypatch):
    ws, _ = remote_deploy
    # 桥接密钥当成人的密钥签批准：它不是审批人
    monkeypatch.setenv("AIPM_SIGNING_KEY", str(signing_key("bridge")[0]))
    code, out = ws.run("approve")
    assert code == 2 and "没有被授权" in out
    # 登记时就拒绝“既是桥接又是审批人”
    config = ws.root / "aipm.yaml"
    c = yaml.safe_load(config.read_text(encoding="utf-8"))
    [a.update(can=["bridge", "approve"]) for a in c["approvals"]["approvers"] if a["name"] == BRIDGE]
    config.write_text(yaml.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")
    code, out = ws.run("status")
    assert code == 2 and "既有 bridge 又有别的权限" in out


def test_without_the_bridge_key_nothing_is_recorded(remote_deploy, monkeypatch):
    ws, platform = remote_deploy
    fake_forge.review(platform, "1", "alice-gh", "approved")
    monkeypatch.delenv("AIPM_BRIDGE_KEY")
    code, r = sync(ws)
    assert ws.status()["state"] == "awaiting_approval" and "没有桥接密钥" in notes(r)
    # 审批人自己的密钥放进 AIPM_BRIDGE_KEY 也不行：它没登记成桥接密钥
    monkeypatch.setenv("AIPM_BRIDGE_KEY", str(signing_key()[0]))
    fake_forge.review(platform, "1", "alice-gh", "approved")
    code, r = sync(ws)
    assert ws.status()["state"] == "awaiting_approval" and "没有登记成桥接密钥" in notes(r)


def test_role_sessions_cannot_bridge(remote_deploy, monkeypatch):
    ws, _ = remote_deploy
    assert guard.decide_bash(who(ws, "releaser"), "aipm forge sync") is not None
    monkeypatch.setenv("AIPM_ROLE", "releaser")
    monkeypatch.setenv("AIPM_CHANGE", CHG)
    monkeypatch.setenv("AIPM_STATE_ROOT", str(ws.root))
    code, out = ws.run("forge", "sync")
    assert code == 2 and "agent 会话不能运行" in out


def test_sessions_and_checks_never_get_the_platform_token_or_the_bridge_key(remote_deploy, monkeypatch):
    ws, _ = remote_deploy
    config = ws.root / "aipm.yaml"
    c = yaml.safe_load(config.read_text(encoding="utf-8"))
    c["agents"]["env"] = ["FORGE_TOKEN", "FORGE_*"]   # 项目误把令牌列进来了
    c["checks"]["env"] = ["FORGE_TOKEN"]
    config.write_text(yaml.safe_dump(c, allow_unicode=True, sort_keys=False), encoding="utf-8")
    project = Project(ws.root)
    for env in (agents.session_env(project), checks.env(project, project.change(CHG))):
        assert "FORGE_TOKEN" not in env and "AIPM_BRIDGE_KEY" not in env and "AIPM_SIGNING_KEY" not in env


def test_platform_commands_get_the_token_but_not_the_keys(remote_deploy, monkeypatch, tmp_path):
    ws, _ = remote_deploy
    dump = tmp_path / "forge-env.json"
    set_config(ws, "reviews: ", f"reviews: {sys.executable} -c \"import json,os; json.dump(dict(os.environ), open('{dump}','w'))\" && ")
    sync(ws)
    env = json.loads(dump.read_text(encoding="utf-8"))
    assert env["FORGE_TOKEN"] == "forge-secret" and "AIPM_BRIDGE_KEY" not in env and "AIPM_SIGNING_KEY" not in env


# ---------- 不变量 6：引擎里不为某个平台写特例 ----------

def test_the_engine_has_no_platform_specific_code():
    """src/aipm 的代码（不算文档字符串）里不出现 github、gitlab、gh 命令：平台的差异都在项目的配置和 templates/forge/ 里。"""
    found = []
    for path in sorted((REPO / "src" / "aipm").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
        for n in ast.walk(tree):
            words = []
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
                words.append(n.value)
            elif isinstance(n, ast.Name):
                words.append(n.id)
            elif isinstance(n, ast.Attribute):
                words.append(n.attr)
            for w in words:
                low = w.lower()
                if "github" in low or "gitlab" in low or low.startswith("gh ") or " gh " in low or low == "gh":
                    found.append(f"{path.name}:{n.lineno} {w[:60]!r}")
    assert not found, found


# ---------- 不变量 7：没配置远端和平台时什么都不变 ----------

def test_without_remote_and_forge_the_engine_never_touches_the_network(deploying, monkeypatch):
    calls = []
    monkeypatch.setattr(remote, "_net", lambda *a, **k: calls.append(a) or "不该被调用")
    assert deploying.run("submit")[0] == 0
    assert deploying.run("approve", "--by", "alice")[0] == 0
    assert deploying.run("deploy", "run", "--by", "alice")[0] == 0
    assert calls == []
    code, out = deploying.run("forge", "sync")
    assert code == 2 and "没有配置代码托管平台" in out


# ---------- 顺带：AI 配置回归启动的会话用会话的白名单 ----------

def test_eval_agent_sessions_get_the_session_whitelist(deploying, monkeypatch, tmp_path):
    """evals._run_once 原来几乎原样传了调度器的全部环境（签名密钥、发布凭据都在里面）。现在和 agents.launch 同一份白名单。"""
    from test_deploy import eval_setup
    dump = tmp_path / "eval-env.json"
    for name, value in (("DEPLOY_TOKEN", "deploy-secret"), ("AIPM_BRIDGE_KEY", "/k/bridge"), ("AWS_SECRET_ACCESS_KEY", "s3cr3t")):
        monkeypatch.setenv(name, value)
    agent = (f"mkdir -p src/util && echo x > src/util/fix.txt && {sys.executable} -c "
             f"\"import json,os; json.dump(dict(os.environ), open('{dump}','w'))\"")
    eval_setup(deploying, monkeypatch, agent)
    deploying.run("eval", "run", "--runs", "1")
    env = json.loads(dump.read_text(encoding="utf-8"))
    for secret in ("DEPLOY_TOKEN", "AIPM_SIGNING_KEY", "AIPM_BRIDGE_KEY", "AWS_SECRET_ACCESS_KEY", "AIPM_STATE_ROOT"):
        assert secret not in env, secret
    assert env["AIPM_ROLE"] == "dev" and env["AIPM_EVAL_PROMPT"] and env["HOME"] and env["PATH"]
