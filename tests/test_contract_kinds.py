"""契约的种类（审查报告 G2；02-engine.md 第 24 节）：在临时目录的真实 git 仓库里，用一种引擎不认识的契约（命令行接口，
项目级的小脚本做核对）核对第 24 节的不变量：

1. 判定不了不等于兼容：没有配置兼容性核对的种类、不属于任何种类的契约文件，任何改动都按不兼容处理（通道升级、要迁移和回滚方案）；
   核对命令超时、出错、输出读不懂，按不兼容处理并归人；核对命令只经过 checks.run（白名单环境变量）。
2. 契约的三件事都跟着种类走：改动兼不兼容（G2、A5）、实现和契约一不一致（R2）、谁能改契约文件（写入守卫、V5、审查的指纹、
   通道的 @contracts、变更请求的级别）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from aipm import cli, contracts, cr, gates, lanes, owners, review
from aipm.repo import Project

from conftest import cached_state
from test_develop import CHG, ENV_VARS, TEST_COMMAND, DevWorkspace, commit_file, git

SCRIPT = (Path(__file__).resolve().parents[1] / "scripts" / "project_contract_cli.py").read_text(encoding="utf-8")
PY = json.dumps(sys.executable)[1:-1]
CLI_V1 = {"commands": {"count": {"args": ["text"], "options": ["--unique"]}}}
CLI_SH = ('#!/bin/sh\ncase "$1" in\n  count) [ $# -eq 2 ] && echo 1 && exit 0 ;;\n  words) [ $# -eq 2 ] && echo w && exit 0 ;;\n'
          'esac\necho "用法" >&2\nexit 2\n')
COMPAT = f"{PY} scripts/contract_cli.py compat {{old}} {{new}} {{files}}"
CONFORM = f"{PY} scripts/contract_cli.py conform --run 'sh src/onboarding/cli.sh' {{files}}"


def configure(root: Path, kinds: list[dict], extra_rules: str = "") -> None:
    """主检出的 aipm.yaml 写上契约的种类（agent 改不了主检出），lanes.yaml 加一条按种类升级的规则。"""
    config = root / "aipm.yaml"
    text = config.read_text(encoding="utf-8")
    start = text.index("contracts:\n  kinds:")
    end = text.index("\n\n", start)
    config.write_text(text[:start] + "contracts:\n  kinds: " + json.dumps(kinds, ensure_ascii=False) + text[end:], encoding="utf-8")
    if extra_rules:
        lanes_file = root / "lanes.yaml"
        lanes_file.write_text(lanes_file.read_text(encoding="utf-8").replace("escalation_rules:\n", "escalation_rules:\n" + extra_rules, 1),
                              encoding="utf-8")


CLI_RULE = """  - id: cli-breaking
    when:
      contract_breaking: [cli]
    min_lane: critical
    reason: 命令行契约有不兼容的改动，调用方的脚本会坏

"""


@pytest.fixture
def kinds(tmp_path, monkeypatch, capsys) -> DevWorkspace:
    """主干上已经有一份命令行契约和它的核对脚本；变更在 architect 阶段，方案写好、审过（方案里声明“契约改动兼容”）。"""
    monkeypatch.chdir(tmp_path)
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    ws = DevWorkspace(tmp_path, capsys)

    def build():
        git(tmp_path, "init", "-q", "-b", "main")
        assert cli.main(["init"]) == 0
        config = tmp_path / "aipm.yaml"
        config.write_text(config.read_text(encoding="utf-8").replace('test: ""', f"test: {json.dumps(TEST_COMMAND)}")
                          .replace("  skip: false", "  skip: true"), encoding="utf-8")
        configure(tmp_path, [{"name": "cli", "files": ["contracts/cli.json"], "compat": COMPAT, "conform": CONFORM}], CLI_RULE)
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "contract_cli.py").write_text(SCRIPT, encoding="utf-8")
        commit_file(tmp_path, "contracts/cli.json", "init", json.dumps(CLI_V1, ensure_ascii=False, indent=2))
        assert cli.main(["new", "--title", "新手引导", "--by", "alice"]) == 0
        ws.to_architect_filled()

    cached_state("contract-kinds", tmp_path, build)
    return ws


def change(ws) -> "contracts.Change":
    return Project(ws.root).change(CHG)


def write_cli(ws, commands: dict) -> None:
    (ws.work / "contracts" / "cli.json").write_text(json.dumps({"commands": commands}, ensure_ascii=False), encoding="utf-8")


def failed(results, gid: str) -> str:
    r = next(x for x in results if x.id == gid)
    return "\n".join(r.messages) if r.status == "fail" else ""


# ---------- 改动兼不兼容（G2、A5） ----------

def test_a_compatible_change_of_a_configured_kind_passes(kinds):
    write_cli(kinds, {**CLI_V1["commands"], "words": {"args": ["text"]}})  # 新增子命令：兼容
    c = change(kinds)
    assert contracts.compare(c, lanes.fork_point(c)) == []
    v = lanes.verify(c)
    assert v["required"] == "feature" and not v["violations"]
    results = gates.run(c, "architect")
    assert not failed(results, "G2") and not failed(results, "A5")


def test_an_incompatible_change_is_caught_even_when_the_plan_declares_it_compatible(kinds):
    """方案里写“兼容”（PLAN_BODY 只声明了页面清单），实际删了一个子命令：项目的核对脚本判定不兼容，按种类升级通道，A5 要迁移和回滚方案。"""
    write_cli(kinds, {"words": {"args": ["text"]}})
    c = change(kinds)
    found = contracts.compare(c, lanes.fork_point(c))
    assert [(f.kind, f.files, f.undetermined) for f in found] == [("cli", ["contracts/cli.json"], False)]
    assert "子命令 count 被移除" in found[0].problems
    v = lanes.verify(c)
    assert v["required"] == "critical" and "cli-breaking" in [e["id"] for e in v["escalations"]]
    results = gates.run(c, "architect")
    assert "需要升级到 critical 通道" in failed(results, "G2")
    assert "子命令 count 被移除" in failed(results, "A5") and "回滚步骤" in failed(results, "A5")
    # 通道由引擎升级：critical 要人批准技术方案
    code, out = kinds.run("lane", "verify", "--apply")
    assert kinds.status()["lane"] == "critical", out
    code, out = kinds.run("contract", "diff", "--json")
    data = json.loads(out)
    assert "cli" in data["kinds"] and any("count" in x for items in data["breaking"].values() for x in items)


@pytest.mark.parametrize("files, where", [(["contracts/events.avsc"], "contracts/events.avsc"),
                                          (["proto/**/*.proto"], "proto/orders/v1.proto")])
def test_a_kind_without_a_compat_check_treats_any_change_as_incompatible(kinds, files, where):
    """不变量 1：没有配置核对方式的种类，引擎看不懂，任何改动（含新增文件）都按不兼容处理，不当成没变。文件不在 contracts/ 下也一样。"""
    configure(kinds.root, [{"name": "cli", "files": ["contracts/cli.json"], "compat": COMPAT, "conform": CONFORM},
                           {"name": "events", "files": files}])
    path = kinds.work / where
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    c = change(kinds)
    found = contracts.compare(c, lanes.fork_point(c))
    assert [(f.kind, f.files) for f in found] == [("events", [where])]
    assert "没有配置兼容性的核对方式" in found[0].problems[0]
    v = lanes.verify(c)
    assert v["required"] == "critical"  # 模板的规则：判定不了的契约改动（unchecked）进 critical
    assert "没有配置兼容性的核对方式" in failed(gates.run(c, "architect"), "A5")


def test_a_contract_file_that_belongs_to_no_kind_is_incompatible_when_it_changes(kinds):
    (kinds.work / "contracts" / "notes.proto").write_text("syntax = \"proto3\";\n", encoding="utf-8")
    c = change(kinds)
    found = contracts.compare(c, lanes.fork_point(c))
    assert [(f.kind, f.files) for f in found] == [(contracts.UNCLASSIFIED, ["contracts/notes.proto"])]
    assert lanes.verify(c)["required"] == "critical"
    assert "不属于任何契约种类" in failed(gates.run(c, "architect"), "A5")
    # 一致性也核对不了：R2 不放行，除非明确放弃
    problems, _ = contracts.conformance(c)
    assert any("不属于任何契约种类" in p for p in problems)


BROKEN = {
    "timeout": ("sleep 5", 1, "超过 1 秒没有结束"),
    "error": ("exit 3", 60, "退出码 3"),
    "garbage": ("echo 兼容", 60, "输出读不懂"),
    "not-an-object": ("echo '[true]'", 60, "输出读不懂"),
    "wrong-type": ("echo '{\"compatible\": \"yes\"}'", 60, "输出读不懂"),
    "contradiction": ("echo '{\"compatible\": true, \"problems\": [\"删了一个子命令\"]}'", 60, "说兼容，却列了不兼容的问题"),
    "extra-field": ("echo '{\"compatible\": true, \"ok\": 1}'", 60, "输出读不懂"),
}


@pytest.mark.parametrize("case", sorted(BROKEN))
def test_a_compat_check_that_cannot_decide_is_incompatible_and_goes_to_a_human(kinds, case):
    """不变量 1：核对命令超时、出错、输出读不懂（含自相矛盾），按不兼容处理（升级、A5），G2 失败并归人。"""
    command, timeout, said = BROKEN[case]
    configure(kinds.root, [{"name": "cli", "files": ["contracts/cli.json"], "compat": command, "timeout_seconds": timeout}])
    write_cli(kinds, {**CLI_V1["commands"], "words": {"args": ["text"]}})  # 其实兼容：但引擎判定不了
    c = change(kinds)
    found = contracts.compare(c, lanes.fork_point(c))
    assert len(found) == 1 and found[0].undetermined and said in found[0].problems[0]
    v = lanes.verify(c)
    assert v["required"] == "critical" and any("判定不了" in x for x in v["violations"])
    results = gates.run(c, "architect")
    assert "判定不了" in failed(results, "G2") and failed(results, "A5")
    routed = owners.route(c, "architect", results)
    assert any("判定不了" in m for m in routed.human.get("G2", []))   # 归人，不归 architect、不归引擎


def test_a_broken_kind_configuration_is_undeterminable_not_ignored(kinds):
    configure(kinds.root, [{"name": "cli", "files": ["contracts/cli.json"], "compat": COMPAT, "compatible": "typo"},
                           {"name": "schema", "files": ["db/*.sql"]}])
    known, problems = contracts.kinds(Project(kinds.root))
    assert [k.name for k in known] == ["api", "ui", "schema"] and len(problems) == 2
    c = change(kinds)
    found = contracts.compare(c, lanes.fork_point(c))
    assert any(f.kind == "config" and f.undetermined for f in found)
    assert any("契约的配置写错了" in x for x in lanes.verify(c)["violations"])
    assert any("契约的配置写错了" in p for p in contracts.conformance(c)[0])


def test_the_compat_and_conform_commands_go_through_the_single_entry_with_a_whitelist(kinds, monkeypatch):
    monkeypatch.setenv("DEPLOY_TOKEN", "deploy-secret")
    dump = 'env > "$AIPM_PROJECT_ROOT/.aipm/env-{}.txt" && '
    configure(kinds.root, [{"name": "cli", "files": ["contracts/cli.json"], "compat": dump.format("compat") + COMPAT,
                            "conform": dump.format("conform") + CONFORM}])
    write_cli(kinds, {"words": {"args": ["text"]}})
    (kinds.work / "src" / "onboarding").mkdir(parents=True, exist_ok=True)
    (kinds.work / "src" / "onboarding" / "cli.sh").write_text(CLI_SH, encoding="utf-8")
    c = change(kinds)
    contracts.compare(c, lanes.fork_point(c))
    contracts.conformance(c)
    for name in ("compat", "conform"):
        lines = (kinds.root / ".aipm" / f"env-{name}.txt").read_text(encoding="utf-8").splitlines()
        env = dict(line.split("=", 1) for line in lines if "=" in line)
        assert "DEPLOY_TOKEN" not in env and "AIPM_SIGNING_KEY" not in env and env["AIPM_CHANGE"] == CHG
    rows = [json.loads(l) for l in (kinds.root / ".aipm" / "timings.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r.get("check") for r in rows if r.get("kind") == "check"} >= {"contract_compat", "contract_conform"}


# ---------- 实现和契约一不一致（R2） ----------

def test_conformance_runs_the_kinds_own_check(kinds):
    c = change(kinds)
    (kinds.work / "src" / "onboarding").mkdir(parents=True, exist_ok=True)
    script = kinds.work / "src" / "onboarding" / "cli.sh"
    script.write_text(CLI_SH, encoding="utf-8")
    problems, notes = contracts.conformance(c)
    assert problems == [] and "cli：一致性核对通过" in notes
    script.write_text(CLI_SH.replace("count)", "counted)"), encoding="utf-8")  # 实现里没有契约的子命令了
    problems, _ = contracts.conformance(c)
    assert any("cli 契约的一致性核对失败" in p for p in problems)


def test_a_kind_without_a_conform_check_fails_r2_unless_explicitly_skipped(kinds):
    configure(kinds.root, [{"name": "cli", "files": ["contracts/cli.json"], "compat": COMPAT}])
    c = change(kinds)
    problems, _ = contracts.conformance(c)
    assert any("没有配置它的一致性核对" in p for p in problems)
    config = kinds.root / "aipm.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("  skip: []                       # 可选", "  skip: [cli]   # 可选"),
                      encoding="utf-8")
    problems, notes = contracts.conformance(c)
    assert problems == [] and "已在配置中放弃核对：cli" in notes


# ---------- 谁能改契约文件 ----------

@pytest.fixture
def proto(kinds):
    """一种契约的文件在实现目录里（src/onboarding/*.proto 落在 dev 的 @src 里）：仍然只有 architect 能改。"""
    configure(kinds.root, [{"name": "cli", "files": ["contracts/cli.json"], "compat": COMPAT, "conform": CONFORM},
                           {"name": "rpc", "files": ["src/onboarding/*.proto"], "compat": COMPAT}])
    return kinds


def test_kind_files_join_paths_contracts(proto):
    config = Project(proto.root).config
    assert "src/onboarding/*.proto" in config["paths"]["contracts"] and "contracts/**" in config["paths"]["contracts"]
    c = change(proto)
    assert cr.classify(c, "src/onboarding/api.proto") == "contract"     # 变更请求按契约定级（L2）
    assert cr.classify(c, "src/onboarding/impl.ts") is None


def test_only_the_architect_may_write_a_kinds_files(proto, monkeypatch):
    from aipm import permissions
    project = Project(proto.root)
    target = proto.work / "src" / "onboarding" / "api.proto"
    allowed = permissions.decide(project, proto.work, "architect", CHG, None, target)
    assert allowed.allowed, allowed.reason
    proto.commit_all("上游文档")
    assert proto.run("submit")[0] == 0 and proto.status()["stage"] == "develop", proto.status()
    assert proto.run("develop", "start")[0] == 0
    wt = proto.wt("dev")
    decision = permissions.decide(project, wt, "dev", CHG, None, wt / "src" / "onboarding" / "api.proto")
    assert not decision.allowed and "契约" in decision.reason and "aipm cr new" in decision.reason
    # 写入守卫拦不住的（例如 hook 不在）：提交之后 V5 照样发现
    commit_file(proto.work, "src/onboarding/api.proto", "T-01 改契约")
    proto.as_role(monkeypatch, None)
    checks = proto.check("develop")
    assert "src/onboarding/api.proto" in "\n".join(checks["V5"]["messages"])


def test_the_plan_review_is_bound_to_every_kinds_files(proto):
    c = change(proto)
    before = review.fingerprint(c, "plan")
    path = proto.work / "src" / "onboarding" / "api.proto"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("service A {}\n", encoding="utf-8")
    assert review.fingerprint(c, "plan") != before
    assert review.stale(c, kind="plan")  # 审查之后契约改了：要重新审才能出 architect


def test_the_minor_lane_forbids_every_kinds_files(proto):
    c = change(proto)
    with c.locked_status() as status:
        status["lane"] = "minor"
    path = proto.work / "src" / "onboarding" / "api.proto"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("service A {}\n", encoding="utf-8")
    v = lanes.verify(c)
    hit = next(e for e in v["escalations"] if e["id"] == "contracts-changed")  # @contracts 的升级规则认得它
    assert v["required"] == "feature" and "src/onboarding/api.proto" in hit["reason"]
    with lanes.memoized():
        assert any("minor 通道不允许改动：src/onboarding/api.proto" in x for x in lanes.limit_violations(c))


def test_projects_without_kinds_keep_the_three_builtin_kinds():
    project_config = {"paths": {"contracts": ["contracts/**"]}}
    from aipm.repo import with_contract_files
    assert with_contract_files(project_config) == project_config   # 旧的配置原样（三种内置的都在 contracts/** 里）
    assert [k.name for k in contracts.kinds(type("P", (), {"config": {}})())[0]] == ["api", "ui", "schema"]
