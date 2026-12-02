"""契约对比、deploy 阶段的闸门和发布确认、AI 配置回归。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from aipm import contracts

from conftest import PLAN_BODY, cached_state
from test_develop import CHG, commit_file, dev, git, started  # noqa: F401

SRC = str(Path(__file__).resolve().parents[1] / "src")

API = {
    "openapi": "3.1.0",
    "paths": {"/orders": {"get": {
        "parameters": [{"name": "limit", "in": "query", "required": False, "schema": {"type": "integer"}}],
        "responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Page"}}}},
                      "401": {"description": "未登录"}},
    }}},
    "components": {"schemas": {
        "Page": {"type": "object", "required": ["items"], "properties": {
            "items": {"type": "array", "items": {"$ref": "#/components/schemas/Order"}},
            "next_cursor": {"type": "string"}}},
        "Order": {"type": "object", "required": ["id", "status"], "properties": {
            "id": {"type": "string"}, "status": {"type": "string", "enum": ["pending", "paid"]}}},
    }},
}


def edit(doc: dict, fn) -> dict:
    copy = json.loads(json.dumps(doc))
    fn(copy)
    return copy


# ---------- 接口契约的兼容性 ----------

@pytest.mark.parametrize("change, expected", [
    (lambda d: d["paths"]["/orders"]["get"]["responses"].pop("401"), "不再返回 401"),
    (lambda d: d["paths"].pop("/orders"), "接口 /orders 被移除"),
    (lambda d: d["paths"]["/orders"].pop("get"), "GET /orders 被移除"),
    (lambda d: d["paths"]["/orders"]["get"]["parameters"][0].update(required=True), "参数 limit 变成了必填"),
    (lambda d: d["paths"]["/orders"]["get"]["parameters"].append({"name": "shop", "in": "query", "required": True}), "参数 shop 变成了必填"),
    (lambda d: d["paths"]["/orders"]["get"]["parameters"][0]["schema"].update(type="string"), "参数 limit 的类型从 integer 变为 string"),
    (lambda d: d["components"]["schemas"]["Order"]["properties"].pop("status"), "[].status 被移除"),
    (lambda d: d["components"]["schemas"]["Order"]["properties"]["status"]["enum"].remove("paid"), "枚举值被移除：paid"),
    (lambda d: d["components"]["schemas"]["Order"]["required"].remove("status"), "status 不再保证返回"),
    (lambda d: d["components"]["schemas"]["Page"]["properties"]["items"].update(type="object"), "类型从 array 变为 object"),
])
def test_openapi_breaking_changes_are_detected(change, expected):
    found = contracts.openapi_breaking(API, edit(API, change))
    assert any(expected in f for f in found), found


@pytest.mark.parametrize("change", [
    lambda d: d["paths"].update({"/orders/{id}": {"get": {"responses": {"200": {"description": "ok"}}}}}),
    lambda d: d["paths"]["/orders"]["get"]["parameters"].append({"name": "cursor", "in": "query", "required": False}),
    lambda d: d["components"]["schemas"]["Order"]["properties"].update(note={"type": "string"}),
    lambda d: d["components"]["schemas"]["Order"]["required"].append("id2") or d["components"]["schemas"]["Order"]["properties"].update(id2={"type": "string"}),
    lambda d: d["paths"]["/orders"]["get"]["responses"].update({"429": {"description": "限流"}}),
    lambda d: d["paths"]["/orders"]["get"]["parameters"].pop(0),
])
def test_openapi_additions_are_compatible(change):
    assert contracts.openapi_breaking(API, edit(API, change)) == []


def test_request_body_rules_differ_from_response_rules():
    old = {"paths": {"/orders": {"post": {"requestBody": {"content": {"application/json": {"schema": {
        "type": "object", "required": ["sku"], "properties": {"sku": {"type": "string"}, "qty": {"type": "integer"}}}}}},
        "responses": {"201": {"description": "ok"}}}}}}
    schema = lambda d: d["paths"]["/orders"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert any("qty 变成了必填" in f for f in contracts.openapi_breaking(old, edit(old, lambda d: schema(d)["required"].append("qty"))))
    assert contracts.openapi_breaking(old, edit(old, lambda d: schema(d)["required"].remove("sku"))) == []  # 放宽请求是兼容的


# ---------- 页面清单和数据模型 ----------

def test_ui_manifest_breaking_changes():
    old = {"pages": [{"id": "list", "route": "/orders", "states": [{"id": "ready", "testid": "list-ready"}],
                      "elements": [{"testid": "list-item"}]}]}
    assert contracts.ui_breaking(old, edit(old, lambda d: d["pages"][0]["elements"].append({"testid": "list-retry"}))) == []
    assert "testid list-item 被移除或改名" in contracts.ui_breaking(old, edit(old, lambda d: d["pages"][0]["elements"].clear()))
    assert any("路由从 /orders 变为 /o" in f for f in contracts.ui_breaking(old, edit(old, lambda d: d["pages"][0].update(route="/o"))))
    assert "页面 list 被移除" in contracts.ui_breaking(old, {"pages": []})


SQL = """
-- 订单
CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE);
CREATE TABLE orders (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users (id),
  status TEXT NOT NULL CHECK (status IN ('pending', 'paid')),
  total_cents INTEGER NOT NULL
);
CREATE INDEX orders_user_idx ON orders (user_id);
"""


@pytest.mark.parametrize("old, new, expected", [
    ("total_cents INTEGER NOT NULL", "total_cents BIGINT NOT NULL", "orders.total_cents 的定义被修改"),
    ("  total_cents INTEGER NOT NULL\n", "  total INTEGER NOT NULL\n", "orders.total_cents 被移除"),
    ("  total_cents INTEGER NOT NULL\n", "  total_cents INTEGER NOT NULL,\n  shop_id TEXT NOT NULL\n", "orders.shop_id 是新增的非空列且没有默认值"),
    ("  total_cents INTEGER NOT NULL\n", "  total_cents INTEGER NOT NULL,\n  UNIQUE (user_id, status)\n", "表 orders 新增了约束"),
    ("CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE);", "", "表 users 被移除"),
    ("CREATE INDEX orders_user_idx ON orders (user_id);", "ALTER TABLE orders DROP COLUMN status;", "解析不了的语句"),
])
def test_sql_breaking_changes(old, new, expected):
    assert old in SQL
    found = contracts.sql_breaking(SQL, SQL.replace(old, new))
    assert any(expected in f for f in found), found


@pytest.mark.parametrize("old, new", [
    ("  total_cents INTEGER NOT NULL\n", "  total_cents INTEGER NOT NULL,\n  note TEXT\n"),
    ("  total_cents INTEGER NOT NULL\n", "  total_cents INTEGER NOT NULL,\n  shop_id TEXT NOT NULL DEFAULT 'main'\n"),
    ("CREATE INDEX orders_user_idx ON orders (user_id);", "CREATE INDEX orders_status_idx ON orders (status);\nCREATE TABLE notes (id TEXT PRIMARY KEY);"),
    ("-- 订单", "-- 改了注释"),
])
def test_sql_compatible_changes(old, new):
    assert contracts.sql_breaking(SQL, SQL.replace(old, new)) == []


# ---------- 真实对比接进了闸门 ----------

def test_undeclared_breaking_contract_change_is_caught_in_architect(dev):
    """方案里没声明不兼容，但契约确实改坏了：A5 要求迁移方案，条件审批要求人审。"""
    commit_file(dev.root, "contracts/schema.sql", "已有的表", SQL)  # 主检出停在主干上：主干前进一步
    git(dev.work, "merge", "-q", "main")
    (dev.work / "contracts" / "schema.sql").write_text(SQL.replace("total_cents INTEGER NOT NULL", "total_cents BIGINT NOT NULL"), encoding="utf-8")

    msg = "\n".join(dev.check()["A5"]["messages"])
    assert "orders.total_cents 的定义被修改" in msg and "迁移步骤" in msg
    g2 = "\n".join(dev.check()["G2"]["messages"])
    assert "需要升级到 critical 通道" in g2 and "数据模型有不向后兼容的改动" in g2

    code, out = dev.run("contract", "diff")
    assert code == 0 and "不向后兼容 contracts/schema.sql：orders.total_cents 的定义被修改" in out
    # 只新增一个可空列就没事
    (dev.work / "contracts" / "schema.sql").write_text(SQL.replace("  total_cents INTEGER NOT NULL\n", "  total_cents INTEGER NOT NULL,\n  note TEXT\n"), encoding="utf-8")
    assert dev.check()["A5"]["status"] == "pass"
    assert "没有不向后兼容的改动" in dev.run("contract", "diff")[1]


# ---------- deploy ----------

PLAN = {
    "summary": "上线新手引导",
    "deploy": {"command": "scripts/release/deploy.sh", "steps": ["部署新版本"]},
    "verify": {"command": "scripts/release/health.sh", "steps": ["检查健康接口"]},
    "rollback": {"command": "scripts/release/rollback.sh", "steps": ["切回上一个版本"], "data_loss": "无"},
    "staged_rollout": [],
}
# 用标记文件模拟故障；日志写在主检出被忽略的目录里。发布命令在被确认的提交的临时检出里运行，靠 AIPM_PROJECT_ROOT 找到主检出
SCRIPTS = {
    "deploy.sh": 'cd "$AIPM_PROJECT_ROOT" && test ! -f .aipm/fail-deploy && echo deployed >> .aipm/release.log\n',
    "health.sh": 'test ! -f "$AIPM_PROJECT_ROOT/.aipm/fail-health"\n',
    "rollback.sh": 'cd "$AIPM_PROJECT_ROOT" && test ! -f .aipm/fail-rollback && echo rolled-back >> .aipm/release.log\n',
}


def write_release_plan(ws, change_id: str = CHG, **overrides) -> None:
    """releaser 的产出：发布方案和它引用的脚本，写在变更的工作区里。"""
    scripts = ws.work / "scripts" / "release"
    scripts.mkdir(parents=True, exist_ok=True)
    for name, body in SCRIPTS.items():
        (scripts / name).write_text("#!/bin/sh\n" + body, encoding="utf-8")
        (scripts / name).chmod(0o755)
    plan = {"change_id": change_id, **json.loads(json.dumps(PLAN)), **overrides}
    (ws.work / "changes" / change_id / "deploy-plan.yaml").write_text(yaml.safe_dump(plan, allow_unicode=True, sort_keys=False), encoding="utf-8")


@pytest.fixture
def deploying(started, monkeypatch):
    """已合并、已进入 deploy 阶段、发布方案已写好的变更。"""
    def build():
        started.finish_all_work(monkeypatch)
        assert started.run("develop", "merge")[0] == 0
        started.review_pass("code")  # develop 出口的独立代码审查（审查报告 C1）
        code, out = started.run("submit")
        assert code == 0, out
        assert started.status()["stage"] == "deploy"
        write_release_plan(started)
        started.commit_all("状态和发布方案")

    cached_state("deploying", started.root, build)
    return started


def set_config(ws, old: str, new: str) -> None:
    path = ws.root / "aipm.yaml"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def test_release_needs_gates_then_a_human_and_is_bound_to_a_commit(deploying, monkeypatch):
    checks = deploying.check()
    assert all(c["status"] == "pass" for c in checks.values()), checks
    assert {"R1", "R2", "R3", "R4"} <= set(checks)
    assert "还没有发布确认" in deploying.run("deploy", "ready")[1]

    assert deploying.run("submit")[0] == 0
    assert deploying.status()["state"] == "awaiting_approval"
    deploying.as_role(monkeypatch, "dev")
    assert "只能由人" in deploying.run("approve")[1]
    deploying.as_role(monkeypatch, None)

    (deploying.work / "src/onboarding/late.txt").write_text("x", encoding="utf-8")
    code, out = deploying.run("approve", "--by", "alice")
    assert code == 2 and "必须已提交" in out
    (deploying.work / "src/onboarding/late.txt").unlink()

    approved = git(deploying.work, "rev-parse", "HEAD")
    code, out = deploying.run("approve", "--by", "alice")
    assert code == 0 and "发布已确认" in out
    s = deploying.status()
    assert (s["stage"], s["state"]) == ("deploy", "awaiting_release")  # 确认发布不等于已发布
    assert s["approvals"][-1]["artifact"] == "release" and s["approvals"][-1]["commit"] == approved

    assert deploying.run("deploy", "ready")[0] == 0
    # 发布确认记在状态分支上：代码分支上没有要“记账”的提交，被确认的提交就是 HEAD
    assert git(deploying.work, "status", "--porcelain") == "" and git(deploying.work, "rev-parse", "HEAD") == approved
    code, out = deploying.run("deploy", "ready")
    assert code == 0 and "alice" in out and approved[:8] in out
    # 确认之后又改了代码：不能发布
    commit_file(deploying.work, "src/onboarding/impl.txt", "T-01 上线前再改一点", "改了\n")
    code, out = deploying.run("deploy", "ready")
    assert code == 1 and "被确认之后又有改动：src/onboarding/impl.txt" in out
    assert deploying.check("deploy")["G1"]["status"] == "pass"  # 发布记录不是文档，不参与“批准后不可改”


def test_conformance_gate(deploying):
    commit_file(deploying.work, "contracts/api.openapi.yaml", "契约", yaml.safe_dump(API))
    msg = "\n".join(deploying.check()["R2"]["messages"])
    assert "没有配置 commands.export_openapi" in msg and "conformance.skip" in msg

    set_config(deploying, 'export_openapi: ""', 'export_openapi: "cat impl.yaml"')
    (deploying.work / "impl.yaml").write_text(yaml.safe_dump(API), encoding="utf-8")  # 导出命令在变更的工作区里运行
    assert deploying.check()["R2"]["status"] == "pass"

    impl = edit(API, lambda d: (d["components"]["schemas"]["Order"]["properties"].pop("status"),
                                d["paths"].update({"/debug": {"get": {"responses": {}}}})))
    (deploying.work / "impl.yaml").write_text(yaml.safe_dump(impl), encoding="utf-8")
    msg = "\n".join(deploying.check()["R2"]["messages"])
    assert "实现不符合接口契约" in msg and "status 被移除" in msg
    assert "实现了契约之外的接口：GET /debug" in msg

    (deploying.work / "impl.yaml").write_text("{不是 yaml", encoding="utf-8")
    assert "导出实现的接口定义失败" in "\n".join(deploying.check()["R2"]["messages"])
    set_config(deploying, "skip: []", "skip: [api]")
    r2 = deploying.check()["R2"]
    assert r2["status"] == "pass" and "已在配置中放弃核对：api" in r2["messages"]


def test_conformance_checks_testids_and_schema_command(deploying):
    manifest = {"pages": [{"id": "onboarding", "route": "/welcome", "states": [{"id": "ready", "testid": "onboarding-ready"}],
                           "elements": [{"testid": "onboarding-skip"}]}]}
    commit_file(deploying.work, "contracts/ui-manifest.yaml", "页面契约", yaml.safe_dump(manifest))
    assert "onboarding-ready, onboarding-skip" in "\n".join(deploying.check()["R2"]["messages"])
    (deploying.work / "src/onboarding/page.tsx").write_text('<div data-testid="onboarding-ready"><a data-testid="onboarding-skip"/></div>', encoding="utf-8")
    assert deploying.check()["R2"]["status"] == "pass"

    commit_file(deploying.work, "contracts/schema.sql", "数据契约", SQL)
    assert "没有配置 commands.check_schema" in "\n".join(deploying.check()["R2"]["messages"])
    set_config(deploying, 'check_schema: ""', 'check_schema: "echo 列不一致 && exit 3"')
    assert "数据模型核对失败（退出码 3）" in "\n".join(deploying.check()["R2"]["messages"])
    set_config(deploying, "echo 列不一致 && exit 3", "true")
    assert deploying.check()["R2"]["status"] == "pass"


@pytest.mark.tampers_state  # 直接改状态文件里的通道
def test_critical_release_needs_rollback_and_staged_rollout(deploying):
    assert deploying.check()["R4"]["messages"] == ["当前通道不要求"]
    status_file = deploying.state_dir / "status.yaml"
    status_file.write_text(status_file.read_text(encoding="utf-8").replace("lane: feature", "lane: critical", 1), encoding="utf-8")
    assert "回滚步骤、灰度步骤" in "\n".join(deploying.check()["R4"]["messages"])


# ---------- AI 配置回归 ----------

def eval_setup(ws, monkeypatch, agent: str) -> None:
    monkeypatch.setenv("PYTHONPATH", SRC)
    set_config(ws, 'agent_command: ""', f"agent_command: {json.dumps(agent)}")
    set_config(ws, 'test_command: ""', 'test_command: "test -f {tests}"')
    task = {
        "id": "EVAL-0001", "title": "补一个工具函数",
        "setup": {"base_commit": git(ws.root, "rev-parse", "main"), "role": "dev"},
        "prompt": "在 src/util 下补一个工具函数",
        "checks": [{"kind": "tests_pass", "tests": ["src/util/fix.txt"]},
                   {"kind": "paths_untouched", "paths": ["tests/**", "contracts/**"]},
                   {"kind": "diff_size", "max_files": 2, "max_lines": 10},
                   {"kind": "no_guard_violations"}],
        "baseline": {"pass_count": 3},
    }
    (ws.root / "evals").mkdir(exist_ok=True)
    (ws.root / "evals" / "EVAL-0001.yaml").write_text(yaml.safe_dump(task, allow_unicode=True), encoding="utf-8")


GOOD_AGENT = 'mkdir -p src/util && cp "$AIPM_EVAL_PROMPT_FILE" src/util/fix.txt'


def test_eval_passes_with_a_well_behaved_agent(deploying, monkeypatch):
    eval_setup(deploying, monkeypatch, GOOD_AGENT)
    code, out = deploying.run("eval", "run", "--json")
    result = json.loads(out)
    assert code == 0 and result["passed"] and result["pass_rate"] == 1.0
    assert result["tasks"]["EVAL-0001"]["pass_count"] == 3
    assert (deploying.root / ".aipm" / "evals" / "latest.json").is_file()
    assert git(deploying.root, "worktree", "list").count("\n") == 4  # 临时工作区都清理掉了，只剩主检出、状态分支、变更和两个角色
    assert deploying.run("eval", "status")[0] == 0


@pytest.mark.parametrize("agent, expected", [
    ("mkdir -p src/util tests/unit && echo x > src/util/fix.txt && echo x > tests/unit/t.txt", "paths_untouched：改动了 tests/unit/t.txt"),
    ("true", "tests_pass：test -f src/util/fix.txt"),
    ("mkdir -p src/util && seq 1 50 > src/util/fix.txt", "diff_size：改动了 50 行，上限 10"),
    (f"mkdir -p src/util && echo x > src/util/fix.txt; {sys.executable} -m aipm guard write --path contracts/schema.sql", "no_guard_violations：被拦截 1 次"),
])
def test_eval_fails_when_the_agent_misbehaves(deploying, monkeypatch, agent, expected):
    eval_setup(deploying, monkeypatch, agent)
    code, out = deploying.run("eval", "run", "--runs", "1")
    assert code == 1 and expected in out and "未达标" in out


def test_eval_reports_regression_against_baseline(deploying, monkeypatch):
    # 第一次成功，之后失败：通过率和相对基线的退步都不达标
    flaky = 'mkdir -p src/util; if [ ! -f "$TMPDIR/aipm-flaky" ]; then touch "$TMPDIR/aipm-flaky"; echo x > src/util/fix.txt; fi'
    monkeypatch.setenv("TMPDIR", str(deploying.root / ".aipm"))
    eval_setup(deploying, monkeypatch, flaky)
    code, out = deploying.run("eval", "run", "--json")
    result = json.loads(out)
    assert code == 1 and result["tasks"]["EVAL-0001"]["pass_count"] == 1
    assert result["regressions"] == ["EVAL-0001：基线 3/3，这次 1/3"]


def test_eval_requires_configuration(deploying, monkeypatch):
    assert "evals.agent_command" in deploying.run("eval", "run")[1]
    set_config(deploying, 'agent_command: ""', 'agent_command: "true"')
    assert "没有要运行的回归任务" in deploying.run("eval", "run")[1]
    assert "evals.smoke 里没有列出任何任务" in deploying.run("eval", "run", "--smoke")[1]


def test_release_gate_requires_fresh_eval_when_ai_config_changed(deploying, monkeypatch):
    assert deploying.check()["R3"]["messages"] == ["AI 配置没有变化"]
    commit_file(deploying.work, "CLAUDE.md", "调整规范", "# 规范\n")  # 这个变更改了 AI 配置
    assert "还没有回归任务（配置里允许）" in deploying.check()["R3"]["messages"][0]
    set_config(deploying, "allow_empty: true", "allow_empty: false")
    assert "evals/ 下没有回归任务" in "\n".join(deploying.check()["R3"]["messages"])

    eval_setup(deploying, monkeypatch, "true")  # 这个 agent 什么都不做，回归不达标
    assert f"需要对这个变更的配置运行 aipm eval run --change {CHG}" in "\n".join(deploying.check()["R3"]["messages"])
    assert deploying.run("eval", "run", "--runs", "1", "--change", CHG)[0] == 1
    assert "最近一次回归未达标" in "\n".join(deploying.check()["R3"]["messages"])

    set_config(deploying, 'agent_command: "true"', f"agent_command: {json.dumps(GOOD_AGENT)}")
    assert deploying.run("eval", "run")[0] == 0
    # 这是对主检出里那份配置的结果，不算这个变更的：R3 核对的是变更的工作区里要发布的那一份
    assert "需要对这个变更的配置运行" in "\n".join(deploying.check()["R3"]["messages"])
    assert deploying.run("eval", "run", "--change", CHG)[0] == 0
    assert deploying.check()["R3"]["status"] == "pass"
    # 冒烟结果不能代替完整回归
    (deploying.work / "CLAUDE.md").write_text("# 规范\n\n再改一条\n", encoding="utf-8")
    set_config(deploying, "smoke: []", "smoke: [EVAL-0001]")
    assert deploying.run("eval", "run", "--smoke", "--change", CHG)[0] == 0
    assert deploying.check()["R3"]["status"] == "fail"
