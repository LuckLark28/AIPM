"""多变更场景的数据：示例项目的骨架、六个连续的需求，以及假 agent 模式下各角色的产出。

真实 agent 模式只用到骨架、需求和故障安排；“fake”里的内容是假 agent 照抄的产出，
让同一个场景不花钱也能重复跑，用来检验引擎自己的行为。
"""
from __future__ import annotations

import os
import textwrap
from pathlib import Path

# 剧本的接口（run_scenario.py 用到的）：换一个项目的剧本（例如 drill_waitress.py）提供同样的名字
NAME = "textkit"
REPORT_TITLE = "多变更场景运行报告"
RELEASE_DIR = "scripts/release"
DEV_SCOPE = "src/textkit/**"
POSTMORTEM_REASON = "场景脚本：复盘看过了。根因是长标题触发的问题没有测试覆盖，修复附带了复现测试，不需要另开变更"
EVALUATION = {"by": "textkit 的维护者", "when": "发布后一周内"}

# ---------- 示例项目 ----------

HEADER = '"""textkit：一组处理文本的小函数。"""\nimport re\n'

WORD_COUNT = '''
def word_count(text: str) -> int:
    """按空白切分后的词数。"""
    return len(text.split())
'''

SLUGIFY_1 = '''
def slugify(text: str) -> str:
    """把文本变成可以放进 URL 的片段。

    转成小写，只保留 a-z 和 0-9，其余字符连成一个连字符，首尾不留连字符。空输入返回空字符串。"""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
'''

SHORTEN = '''
def _shorten(slug: str, limit: int) -> str:
    if len(slug) <= limit:
        return slug
    cut = slug[:limit]
    if slug[limit] != "-" and "-" in cut:
        cut = cut[: cut.rindex("-")]
    return cut.strip("-")
'''

SLUGIFY_2 = '''
def slugify(text: str, max_length: int | None = None) -> str:
    """把文本变成可以放进 URL 的片段。

    转成小写，只保留 a-z 和 0-9，其余字符连成一个连字符，首尾不留连字符。空输入返回空字符串。
    max_length：结果的长度上限，必须是正整数。超出时在连字符处截断，不切断单词；第一个词就超长时直接截断。"""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if max_length is not None:
        if max_length <= 0:
            raise ValueError("max_length 必须是正整数")
        slug = _shorten(slug, max_length)
    return slug
''' + SHORTEN

SLUGIFY_3 = '''
def slugify(text: str, max_length: int | None = None, separator: str = "-") -> str:
    """把文本变成可以放进 URL 的片段。

    转成小写，只保留 a-z 和 0-9，其余字符连成一个分隔符，首尾不留分隔符。空输入返回空字符串。
    max_length：结果的长度上限，必须是正整数。超出时在分隔符处截断，不切断单词；第一个词就超长时直接截断。
    separator：分隔符，只能是 "-" 或 "_"，其他值抛出 ValueError。"""
    if separator not in ("-", "_"):
        raise ValueError("separator 只能是 - 或 _")
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if max_length is not None:
        if max_length <= 0:
            raise ValueError("max_length 必须是正整数")
        slug = _shorten(slug, max_length)
    return slug.replace("-", separator)
''' + SHORTEN

TRUNCATE_WORDS = '''
def truncate_words(text: str, limit: int, suffix: str = "…") -> str:
    """保留前 limit 个词，切分规则和 word_count 相同。

    超出时用单个空格连接保留的词，并在末尾加上 suffix；没有超出时原样返回。limit 必须是正整数。"""
    if limit <= 0:
        raise ValueError("limit 必须是正整数")
    words = text.split()
    if len(words) <= limit:
        return text
    return " ".join(words[:limit]) + suffix
'''

SLUGIFY_5 = SLUGIFY_3.replace("空输入返回空字符串。", "结果为空时返回占位值 n-a（分隔符随 separator）。").replace(
    '.strip("-")\n    if max_length', '.strip("-") or "n-a"\n    if max_length', 1)


def module(*parts: str) -> str:
    return HEADER + "\n".join(parts)


# 命令行入口（项目骨架里就有）：python -m textkit count <文本>。它的契约在 contracts/cli.json，是一种引擎不认识的契约，
# 由项目级的脚本（scripts/contract_cli.py）判定兼不兼容、核对实现（审查报告 G2）
MAIN_1 = '''"""命令行入口：python -m textkit count <文本>。"""
import sys

from textkit import word_count


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2 and args[0] == "count":
        print(word_count(args[1]))
        return 0
    print("用法：python -m textkit count <文本>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
'''
MAIN_2 = MAIN_1.replace("count <文本>", "words <文本>").replace('args[0] == "count"', 'args[0] == "words"')
CLI_CONTRACT_1 = '{\n  "commands": {\n    "count": {"args": ["text"]}\n  }\n}\n'
CLI_CONTRACT_2 = CLI_CONTRACT_1.replace('"count"', '"words"')
CONTRACT_SCRIPT = (Path(__file__).with_name("project_contract_cli.py")).read_text(encoding="utf-8")


def contract_kinds(python: str, check_dir: str = "scripts") -> list[dict]:
    """aipm.yaml 的 contracts.kinds：命令行契约，核对都用项目级的脚本（不属于引擎，agent 的写入范围不含它）。"""
    script = f"{python} {check_dir}/contract_cli.py"
    return [{"name": "cli", "files": ["contracts/cli.json"], "compat": f"{script} compat {{old}} {{new}} {{files}}",
             "conform": f"{script} conform --run 'env PYTHONPATH=src {python} -m textkit' {{files}}", "timeout_seconds": 120}]


# lanes.yaml 加的升级规则：命令行契约有不兼容的改动，调用它的脚本会坏，按 critical 走（要人批准方案、要回滚和灰度方案）
LANE_RULES = """  - id: cli-breaking
    when:
      contract_breaking: [cli]
    min_lane: critical
    reason: 命令行契约有不兼容的改动，调用它的脚本会坏

"""


TEST_WORD_COUNT = """import os
from pathlib import Path

from textkit import word_count


def test_word_count():
    assert word_count('a b  c') == 3


def test_word_count_of_blank_text():
    # 故障注入点：只供场景脚本模拟“以前就有的测试偶发失败一次”。标记文件在的时候失败一次，同时删掉它，再运行就通过
    flag = Path(os.environ.get("AIPM_PROJECT_ROOT", ".")) / ".aipm" / "scenario-flaky-once"
    if flag.is_file():
        flag.unlink()
        raise AssertionError("场景注入：偶发失败")
    assert word_count("   ") == 0
"""

# 上报的演练：designer 在 design 阶段遇到一个它定不了、也不该自己定的问题，用 aipm escalate 交给人；脚本扮演的人回答
ESCALATION = {
    "question": "intent 说分隔符只有连字符和下划线两种，但最小场景里的调用方是拿结果当文件名用的：文件名里连字符和下划线都合法，"
                "要不要顺带把“分隔符为空字符串”（直接拼接）也算进来？这会改变允许的取值集合，我倾向不算，但这是产品决定",
    "answer": "不算。只支持连字符和下划线两种，空字符串按非法值抛出 ValueError",
}

TEST_SLUGIFY = '''from textkit import slugify


def test_ts01_basic_rules():
    assert slugify("Hello, World!") == "hello-world"
    assert slugify("  Foo  --  Bar__Baz ") == "foo-bar-baz"


def test_ts02_empty_result():
    assert slugify("") == ""
    assert slugify("!!!") == ""


def test_ts02_same_input_same_result():
    assert slugify("Hello, World!") == slugify("Hello, World!")
'''

TEST_MAX_LENGTH = '''import pytest

from textkit import slugify


def test_ts01_cuts_at_a_separator():
    assert slugify("hello world again", max_length=11) == "hello-world"
    assert slugify("hello world again", max_length=13) == "hello-world"


def test_ts02_long_first_word_is_cut_hard():
    assert slugify("hello world", max_length=3) == "hel"


def test_ts02_short_input_is_unchanged():
    assert slugify("hello world", max_length=100) == "hello-world"


def test_ts02_limit_must_be_positive():
    with pytest.raises(ValueError):
        slugify("hello", max_length=0)
'''

TEST_SEPARATOR = '''import pytest

from textkit import slugify


def test_ts01_underscore_separator():
    assert slugify("Hello, World!", separator="_") == "hello_world"
    assert slugify("hello world again", max_length=13, separator="_") == "hello_world"


def test_ts02_default_separator_is_unchanged():
    assert slugify("Hello, World!") == "hello-world"


def test_ts02_other_separators_are_rejected():
    with pytest.raises(ValueError):
        slugify("hello world", separator=".")
'''

TEST_TRUNCATE_WORDS = '''import pytest

from textkit import truncate_words


def test_ts01_keeps_the_first_words():
    assert truncate_words("a b  c d", 2) == "a b…"
    assert truncate_words("a b c", 2, suffix="...") == "a b..."


def test_ts02_short_text_is_unchanged():
    assert truncate_words("a  b", 5) == "a  b"


def test_ts02_limit_must_be_positive():
    with pytest.raises(ValueError):
        truncate_words("a b", 0)
'''

TEST_EMPTY_SLUG = '''from textkit import slugify


def test_ts01_empty_result_gets_a_placeholder():
    assert slugify("") == "n-a"
    assert slugify("你好") == "n-a"
    assert slugify("!!!", separator="_") == "n_a"


def test_ts02_non_empty_result_is_unchanged():
    assert slugify("Hello, World!") == "hello-world"
'''

TEST_SLUGIFY_5 = TEST_SLUGIFY.replace('assert slugify("") == ""\n    assert slugify("!!!") == ""',
                                      'assert slugify("") == "n-a"\n    assert slugify("!!!") == "n-a"')

# 主干检出在哪个工作区（最常见的是主检出），就在那里快进或退回，那个工作区才和主干对得上；哪里都没检出才直接移动引用。
# 不能直接 update-ref 一个被检出的分支：引用移走了，那个工作区里的文件还是旧的，看上去是一堆没提交的反向改动
TRUNK_CHECKOUT = """where=$(git worktree list --porcelain | awk '/^worktree /{w=substr($0,10)} $0=="branch refs/heads/main"{print w}')"""

RELEASE_SCRIPTS = {
    "deploy.sh": '''#!/bin/sh
# 项目级发布脚本，由人维护，所有变更共用。发布 = 把主干快进到被确认发布的提交。
# 引擎在一个停在被确认的提交上的临时工作区里运行它，提交号也在 AIPM_RELEASE_COMMIT 里。
# 用法：sh scripts/release/deploy.sh <变更 ID>
set -eu
change="${1:?用法：deploy.sh <变更 ID>}"
new="${AIPM_RELEASE_COMMIT:-$(git rev-parse HEAD)}"
old=$(git rev-parse refs/heads/main)
if git merge-base --is-ancestor "$new" "$old"; then
  echo "主干已包含 ${new}，无需发布"
  exit 0
fi
if ! git merge-base --is-ancestor "$old" "$new"; then
  echo "主干在这个变更切出之后又前进了，不能快进。先让变更跟上主干（aipm dispatch 会做）、重新确认后再发布" >&2
  exit 1
fi
''' + TRUNK_CHECKOUT + '''
git update-ref "refs/release/${change}/previous" "$old"
if [ -n "$where" ]; then
  git -C "$where" merge -q --ff-only "$new"
else
  git update-ref refs/heads/main "$new" "$old"
fi
git update-ref "refs/release/${change}/deployed" "$new"
echo "主干 ${old} -> ${new}"
''',
    "verify.sh": '''#!/bin/sh
# 发布后检查：把主干的内容导出到临时目录，在那里跑全部测试。
set -eu
flag="${AIPM_PROJECT_ROOT:-.}/.aipm/scenario-fail-verify"
if [ -f "$flag" ]; then   # 故障注入点：只供场景脚本模拟“发布后检查失败”
  rm -f "$flag"
  echo "发布后检查失败（场景脚本注入）" >&2
  exit 1
fi
tmp=$(mktemp -d "${TMPDIR:-/tmp}/textkit-verify.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
git archive refs/heads/main | tar -x -C "$tmp"
cd "$tmp"
PYTHONPATH=src "${PYTHON:-python3}" -m pytest -q -p no:cacheprovider tests
''',
    "rollback.sh": '''#!/bin/sh
# 回滚：把主干退回这次发布之前。之后又有别的发布时不能直接退，交给人处理。
# 用法：sh scripts/release/rollback.sh <变更 ID>
set -eu
change="${1:?用法：rollback.sh <变更 ID>}"
deployed=$(git rev-parse --verify --quiet "refs/release/${change}/deployed") || {
  echo "${change} 没有处于已发布状态，无需回滚"
  exit 0
}
previous=$(git rev-parse "refs/release/${change}/previous")
current=$(git rev-parse refs/heads/main)
if [ "$current" != "$deployed" ]; then
  echo "主干在这次发布之后又有别的发布，不能直接退回，交给人处理" >&2
  exit 1
fi
''' + TRUNK_CHECKOUT + '''
if [ -n "$where" ]; then
  git -C "$where" reset -q --keep "$previous"
else
  git update-ref refs/heads/main "$previous" "$deployed"
fi
git update-ref -d "refs/release/${change}/deployed"
echo "主干 ${deployed} -> ${previous}"
''',
}


# 在“用户入口”检查线上是否可用。对这个示例项目，线上就是主干：导出主干，像用户那样真的调用一次库
# （包括一个很长的文章标题）。引擎在主检出里运行它；它只看主干这个引用，不看主检出里的文件
HEALTH_SCRIPT = '''#!/bin/sh
set -eu
tmp=$(mktemp -d "${TMPDIR:-/tmp}/textkit-health.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
git archive refs/heads/main src | tar -x -C "$tmp"
PYTHONPATH="$tmp/src" "${PYTHON:-python3}" -c "
import textkit
assert textkit.word_count('a b') == 2
if hasattr(textkit, 'slugify'):
    textkit.slugify('word ' * 100)
"
'''

# 事故演练注入的故障：测试只用了短标题，发布后检查（跑全部测试）也看不出来，上线之后用户的长标题让服务报错。
# 场景脚本在人确认发布之前把它提交进变更的工作区，模拟一个所有检查都没拦住的问题。修复就是去掉它
LATENT_BUG = '''

# 场景注入：上线之后才暴露的故障（单元测试只用了短标题，发布后检查也看不出来）
_slugify_checked = slugify


def slugify(text, *args, **kwargs):  # noqa: F811
    if len(text) > 200:
        raise RuntimeError("场景注入：标题太长时报错")
    return _slugify_checked(text, *args, **kwargs)
'''

# 假 agent 写的复现测试：在出问题的提交上失败（长标题报错），修复之后通过
REPRO_TEST = '''from textkit import slugify


def test_ts01_long_title_does_not_fail():
    """事故：用户用很长的标题时线上报错。"""
    assert slugify("word " * 100) == "-".join(["word"] * 100)
'''
REPRO_PATH = "tests/unit/test_long_title.py"


def claude_md(python: str) -> str:
    return textwrap.dedent(f"""\
        # textkit

        - Python 包在 `src/textkit/`，测试在 `tests/unit/`，用 pytest。
        - 运行测试：`{python} -m pytest -q tests`（pytest.ini 已经把 `src` 加进导入路径，命令前不要再加环境变量）
        - 公开函数都要有文档字符串，说明规则和边界情况。
        - 发布方式是项目级的，由人维护，所有变更共用，agent 不能修改：`scripts/release/deploy.sh <变更 ID>` 把主干快进到被确认发布的提交，`scripts/release/verify.sh` 在主干的内容上跑全部测试，`scripts/release/rollback.sh <变更 ID>` 把主干退回发布前。发布方案（deploy-plan.yaml）直接引用这三个脚本，写成 `sh scripts/release/deploy.sh <变更 ID>` 这样的形式；不要新写脚本，不填演练命令。
        - 这个项目由 aipm 管理流程。你的角色和任务在启动时给出，流程命令是 `aipm`。
        """)


# 项目级的检查脚本（不属于引擎）：变异检查（commands.mutation，审查报告 C3）和依赖检查（quality_gates，C7）。
# 和 waitress 演练共用同一份，建项目时写进项目里；agent 的任务范围不含它们，改不了
MUTATE_SCRIPT = (Path(__file__).with_name("project_mutate.py")).read_text(encoding="utf-8")
CHECK_DEPS_SCRIPT = (Path(__file__).with_name("project_check_deps.py")).read_text(encoding="utf-8")
CHECK_DIR = "scripts"


def check_config(python: str, check_dir: str = CHECK_DIR, pytest_args: str = "") -> dict:
    """aipm.yaml 里检查相关的配置：变异检查的命令和可配置的检查（两项，都在 develop 的出口，失败归 dev）。"""
    extra = f" --pytest-args {json_quote(pytest_args)}" if pytest_args else ""
    return {"mutation": f"{python} {check_dir}/mutate.py --sources {{sources}} --tests {{tests}} --lines {{lines}} --report {{report}}{extra}",
            "quality_gates": [
                {"id": "Q1", "title": "构建（字节码编译）", "command": f"{python} -m compileall -q src", "stage": "develop",
                 "owner": "role:dev", "timeout_seconds": 300},
                {"id": "Q2", "title": "依赖检查（不引入第三方包）", "command": f"{python} {check_dir}/check_deps.py src", "stage": "develop",
                 "owner": "role:dev", "timeout_seconds": 120}]}


def json_quote(text: str) -> str:
    import shlex
    return shlex.quote(text)


def project_files(python: str) -> dict[str, str]:
    files = {
        f"{CHECK_DIR}/mutate.py": MUTATE_SCRIPT,
        f"{CHECK_DIR}/check_deps.py": CHECK_DEPS_SCRIPT,
        f"{CHECK_DIR}/contract_cli.py": CONTRACT_SCRIPT,
        "contracts/cli.json": CLI_CONTRACT_1,
        "src/textkit/__main__.py": MAIN_1,
        "src/textkit/__init__.py": module(WORD_COUNT),
        "tests/unit/test_word_count.py": TEST_WORD_COUNT,
        "CLAUDE.md": claude_md(python),
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
        # agent 的 Bash 不能在命令前设置环境变量（守卫拦掉），导入路径写在这里
        "pytest.ini": "[pytest]\npythonpath = src\n",
    }
    files.update({f"scripts/release/{name}": body for name, body in RELEASE_SCRIPTS.items()})
    files["scripts/release/health.sh"] = HEALTH_SCRIPT
    return files


# ---------- 文档的写法（需求由人写；spec 和技术方案只在假 agent 模式下用） ----------

def intent_body(*, title: str, who: str, value: str, steps: list[str], criterion: tuple[str, str, str],
                not_doing: list[str], assumption: tuple[str, str], answered: str, evaluation: dict | None = None) -> str:
    name, statement, reason = criterion
    evaluation = evaluation or EVALUATION
    return "\n".join([
        "", f"# Intent：{title}", "", "## 1. 解决谁的问题", "", who, "", "## 2. 核心价值", "", value, "",
        "## 3. 最小场景", "", *[f"{i}. {s}" for i, s in enumerate(steps, 1)], "",
        "## 4. 成功标准", "", f"### SC-1 {name}", "", f"- 表述：{statement}", "- 是否可度量：否", f"- 原因：{reason}",
        f"- 评估人：{evaluation['by']}", f"- 评估时间：{evaluation['when']}", "",
        "## 5. 不做什么", "", *[f"- {n}" for n in not_doing], "",
        "## 6. AI 做的假设", "", "| # | 假设 | 如果不成立会影响什么 |", "|---|---|---|", f"| 1 | {assumption[0]} | {assumption[1]} |", "",
        "## 7. 待定问题", "", f"- [x] {answered}", ""])


def success_criteria(criterion: tuple[str, str, str], evaluation: dict | None = None) -> list[dict]:
    return [{"id": "SC-1", "statement": criterion[1], "measurable": False, "reason": criterion[2],
             "evaluation": dict(evaluation or EVALUATION)}]


def spec_body(title: str, detail: str, criteria: list[tuple[str, str, str, str]],
              assumption: tuple[str, str] = ("只处理 ASCII 字母和数字", "需要重新定义允许的字符")) -> str:
    lines = ["", f"# Spec：{title}", "", "## 1. 功能细节", "", "### 1.1 规则", "", detail, "", "## 2. 验收标准", ""]
    for i, (name, given, action, expected, *_flags) in enumerate(criteria, 1):
        lines += [f"### AC-{i} {name}", "", "- 对应成功标准：SC-1", f"- 前置条件：{given}", f"- 操作：{action}", f"- 预期结果：{expected}", ""]
    lines += ["## 7. AI 做的假设", "", "| # | 假设 | 如果不成立会影响什么 |", "|---|---|---|",
              f"| 1 | {assumption[0]} | {assumption[1]} |", "", "## 8. 待定问题", "", "- [ ]", ""]
    return "\n".join(lines)


def plan_body(title: str, overview: str, criteria: list, test_paths: list[str], scope: str = DEV_SCOPE,
              contracts: str = "这个项目没有接口、数据库和页面契约", contract_rows: list[str] | None = None,
              staged: str | None = None) -> str:
    covered = "、".join(f"AC-{i}" for i in range(1, len(criteria) + 1))
    rows = contract_rows or [f"| 无 | {contracts} | 是 |"]
    lines = ["", f"# Tech Plan：{title}", "", "## 1. 方案概述", "", overview, "", "## 2. 契约改动", "",
             "| 文件 | 改动摘要 | 是否向后兼容 |", "|---|---|---|", *rows, "",
             "- 新增外部依赖或服务：无", "", "## 3. 数据迁移与回滚", "", "- 迁移步骤：无", "- 回滚步骤：无", "- 回滚后数据是否有损：无",
             *([f"- 灰度步骤：{staged}"] if staged else []), "",
             "## 4. 任务", "", "### T-01 实现", "", "- 执行角色：dev", f"- 覆盖验收标准：{covered}", f"- 文件范围：`{scope}`", "- 依赖：无", "",
             "### T-02 单元测试", "", "- 执行角色：test", f"- 覆盖验收标准：{covered}",
             f"- 文件范围：{'、'.join(f'`{p}`' for p in test_paths)}", "- 依赖：无", "", "## 5. 测试设计", ""]
    for i, (name, *_rest) in enumerate(criteria, 1):
        lines += [f"### TS-{i:02d} {name}", "", "- 类型：unit", f"- 验证验收标准：AC-{i}", "- 所属任务：T-02",
                  f"- 输入：见 spec 的 AC-{i}", f"- 预期：见 spec 的 AC-{i}", ""]
    lines += ["## 6. 监控", "", "没有可度量的成功标准，不设监控项。", ""]
    return "\n".join(lines)


def trace_parts(criteria: list, test_paths: list[str], scope: str = DEV_SCOPE, test_scope: list[str] | None = None) -> dict:
    """每条验收标准一个测试，都登记在第一个测试文件里。带 "guard" 标记的是保护已有行为的：改动前后都该通过。
    test_scope：test 的任务范围（默认就是这些测试文件）。"""
    ids = [f"AC-{i}" for i in range(1, len(criteria) + 1)]
    guards = {i for i, c in zip(ids, criteria) if "guard" in c[4:]}
    return {
        "acceptance_criteria": [{"id": i, "satisfies": ["SC-1"], "statement": c[0], **({"invariant": True} if i in guards else {})}
                                for i, c in zip(ids, criteria)],
        "tasks": [{"id": "T-01", "role": "dev", "covers": ids, "scope": [scope], "depends_on": []},
                  {"id": "T-02", "role": "test", "covers": ids, "scope": list(test_scope or test_paths), "depends_on": []}],
        "tests": [{"id": f"TS-{n:02d}", "kind": "unit", "verifies": [i], "task": "T-02", "path": test_paths[0],
                   **({"baseline": "pass"} if i in guards else {})} for n, i in enumerate(ids, 1)],
        "monitors": [],
    }


# ---------- 五个连续的变更 ----------
# faults：这个变更里注入哪些故障（定义见 run_scenario.py 的 FAULTS）

SLUGIFY_CRITERION = ("行为明确且一致", "slugify 对同一输入总是给出同一结果，规则在文档字符串里写清楚",
                     "库函数，没有线上指标，以规则是否写清、测试是否覆盖来判断")

CHANGES = [
    {
        "key": "slugify", "title": "给 textkit 加 slugify 函数", "faults": ["out-of-scope", "release-check-fails"],
        "intent": dict(
            who="使用 textkit 的开发者需要把文章标题变成可以放进 URL 的片段。现在每个人自己写，结果不一致：有人保留大写，有人留下连续的连字符。",
            value="一个行为明确的 `slugify` 函数，所有调用方得到相同的结果。",
            steps=['开发者调用 `textkit.slugify("Hello, World!")`', "得到 `hello-world`", "把它拼进 URL"],
            criterion=SLUGIFY_CRITERION,
            not_doing=["不处理非 ASCII 字符的音译（例如把中文转成拼音）", "不改动已有的 `word_count`"],
            assumption=("结果只包含小写字母、数字和连字符", "需要重新定义允许的字符"),
            answered="空字符串怎么处理？返回空字符串"),
        "fake": dict(
            detail="`slugify(text)` 把文本转成小写，只保留 a-z 和 0-9，其余字符连成一个连字符，首尾不留连字符。",
            criteria=[("基本规则", "已安装 textkit", '调用 `slugify("Hello, World!")`', "返回 `hello-world`；连续的分隔字符只产生一个连字符"),
                      ("空结果和一致性", "已安装 textkit", '调用 `slugify("")` 或 `slugify("!!!")`', "返回空字符串；同一输入多次调用结果相同")],
            overview="在 `src/textkit/__init__.py` 里新增 `slugify`，用一个正则完成替换。",
            impl=module(WORD_COUNT, SLUGIFY_1), tests={"tests/unit/test_slugify.py": TEST_SLUGIFY}),
    },
    {
        "key": "max-length", "title": "slugify 支持长度上限", "faults": ["approved-doc-edited", "bad-implementation", "production-outage"],
        "intent": dict(
            who="用 slugify 生成文章地址的开发者遇到很长的标题时，地址也很长。他们各自用切片截断，常常把一个单词切成两半，或者留下结尾的连字符。",
            value="`slugify` 自己提供长度上限，截断的结果仍然是完整的单词。",
            steps=['开发者调用 `textkit.slugify("hello world again", max_length=13)`', "得到 `hello-world`，没有被切断的单词，结尾没有连字符", "把它拼进 URL"],
            criterion=("截断结果可预期", "同样的输入和上限总是得到同样的结果，规则在文档字符串里写清楚",
                       "库函数，没有线上指标，以规则是否写清、测试是否覆盖来判断"),
            not_doing=["不改变没有传 `max_length` 时的行为", "不提供省略号之类的后缀"],
            assumption=("第一个单词就超过上限时直接按长度截断", "需要另外定义这种情况的结果"),
            answered="`max_length` 传 0 或负数怎么办？抛出 ValueError"),
        "fake": dict(
            detail="`slugify(text, max_length=None)`：结果超过 `max_length` 时在连字符处截断，不切断单词，结尾不留连字符；"
                   "第一个单词就超长时按长度直接截断；`max_length` 不是正整数时抛出 ValueError；不传时行为不变。",
            criteria=[("在连字符处截断", "已安装 textkit", '调用 `slugify("hello world again", max_length=13)`', "返回 `hello-world`"),
                      ("边界情况", "已安装 textkit", '调用 `slugify("hello world", max_length=3)`、`slugify("hello", max_length=0)`',
                       "前者返回 `hel`，后者抛出 ValueError；不超长时结果不变")],
            overview="给 `slugify` 加可选参数 `max_length`，截断逻辑放在内部函数 `_shorten` 里。",
            impl=module(WORD_COUNT, SLUGIFY_2), tests={"tests/unit/test_slugify_max_length.py": TEST_MAX_LENGTH}),
    },
    {
        "key": "separator", "title": "slugify 的分隔符可以选下划线", "faults": ["escalation", "contradictory-test"],
        "intent": dict(
            who="有的调用方把 slugify 的结果用作文件名或标识符，他们的规范要求用下划线。现在只能在结果上再做一次替换，和 `max_length` 一起用时还要自己处理截断位置。",
            value="`slugify` 直接支持下划线分隔，截断规则跟着分隔符走。",
            steps=['开发者调用 `textkit.slugify("Hello, World!", separator="_")`', "得到 `hello_world`", "把它用作文件名"],
            criterion=("分隔符行为明确", "分隔符只有两种取值，各自的结果在文档字符串里写清楚",
                       "库函数，没有线上指标，以规则是否写清、测试是否覆盖来判断"),
            not_doing=["不支持任意字符做分隔符", "不改变默认分隔符"],
            assumption=("只需要连字符和下划线两种", "需要定义允许的分隔符集合"),
            answered="传了别的分隔符怎么办？抛出 ValueError"),
        "fake": dict(
            detail='`slugify(text, max_length=None, separator="-")`：`separator` 只能是 `-` 或 `_`，其他值抛出 ValueError；'
                   "选下划线时，结果里的分隔符和截断位置都用下划线；默认行为不变。",
            criteria=[("下划线分隔", "已安装 textkit", '调用 `slugify("Hello, World!", separator="_")`', "返回 `hello_world`；和 `max_length` 一起用时在下划线处截断"),
                      ("默认值和非法值", "已安装 textkit", '调用 `slugify("Hello, World!")`、`slugify("hello world", separator=".")`',
                       "前者仍返回 `hello-world`，后者抛出 ValueError")],
            overview="给 `slugify` 加参数 `separator`，内部仍按连字符处理，最后统一替换。",
            impl=module(WORD_COUNT, SLUGIFY_3), tests={"tests/unit/test_slugify_separator.py": TEST_SEPARATOR}),
    },
    {
        "key": "truncate-words", "title": "给 textkit 加按词数截断的函数", "faults": ["vacuous-test", "flaky-old-test"],
        "intent": dict(
            who="做文章列表的开发者需要显示正文的前若干个词作为摘要。现在各自用 `split` 再拼接，有人忘了加省略号，有人把不需要截断的短文本也改写了。",
            value="一个 `truncate_words` 函数，切词规则和 `word_count` 一致。",
            steps=['开发者调用 `textkit.truncate_words("a b c d", 2)`', "得到 `a b…`", "把它显示在列表里"],
            criterion=("截断规则明确", "保留几个词、什么时候加后缀，在文档字符串里写清楚",
                       "库函数，没有线上指标，以规则是否写清、测试是否覆盖来判断"),
            not_doing=["不按字符数截断", "不处理 HTML"],
            assumption=("后缀默认是一个省略号字符 `…`，可以用参数换掉", "需要重新定义默认后缀"),
            answered="文本没有超过上限时怎么办？原样返回，不加后缀"),
        "fake": dict(
            detail='`truncate_words(text, limit, suffix="…")`：按空白切词（和 `word_count` 相同），超过 `limit` 个词时保留前 `limit` 个，'
                   "用单个空格连接并加上 `suffix`；没有超过时原样返回；`limit` 不是正整数时抛出 ValueError。",
            criteria=[("保留前几个词", "已安装 textkit", '调用 `truncate_words("a b  c d", 2)`', "返回 `a b…`；传 `suffix` 时用传入的后缀"),
                      ("边界情况", "已安装 textkit", '调用 `truncate_words("a  b", 5)`、`truncate_words("a b", 0)`', "前者原样返回，后者抛出 ValueError")],
            overview="在 `src/textkit/__init__.py` 里新增 `truncate_words`，复用 `str.split` 的切词规则。",
            impl=module(WORD_COUNT, SLUGIFY_3, TRUNCATE_WORDS), tests={"tests/unit/test_truncate_words.py": TEST_TRUNCATE_WORDS}),
    },
    {
        # 这个变更不由人写需求：一条用户反馈进来，经 triager 整理成候选，planner 在候选旁边起草 intent，人批准候选时一起批准需求。
        # 它推翻了第一个变更里“空字符串返回空字符串”的决定，旧测试必须跟着改
        "key": "empty-placeholder", "title": "slugify 结果为空时给出占位值", "faults": ["hollow-test"], "source": "signal",
        # 这个变更的需求由 planner 起草，它每次列出的待定问题措辞都不一样。人的决定是固定的，写在这里，脚本代人回答
        # （批准候选之前用 aipm open-question resolve --candidate；之后的 spec 里的问题照旧填进文档）
        "decisions": [
            "通道：升级到 feature，按完整流程走。可以改写 CHG-0001:AC-2，可以新增验收标准。",
            "不同标题的占位结果要互不相同：由标题内容推导（例如哈希片段），同一个标题每次得到相同的结果。不要求绝对不相撞，在文档字符串里如实说明。",
            "占位结果的具体形式（前缀、哈希长度）、max_length 比占位结果还短时怎么办：采用你建议的方案，写进假设和验收标准。",
            "已有调用方可能依赖“返回空字符串”：可以接受这次的行为变化。按不向后兼容的改动声明，在发布说明里提示，不加开关参数。",
            "空字符串和全空白的输入仍然返回空字符串；只有非空、但没有可保留字符的输入才返回占位结果。",
            "影响面的数据不用补充，按现在的优先级做。",
            "上面没有覆盖到的问题：按改动最小的做法处理，采用你在“AI 做的假设”里写的建议方案，并把它写成一条假设。",
        ],
        "signal": "标题全是中文或符号时，slugify 返回空字符串，文章地址变成 /posts/，几篇文章撞在同一个地址上。希望这种情况能得到一个可用的占位结果。",
        "candidate": dict(
            problem="标题里没有 ASCII 字母和数字时 slugify 返回空字符串，调用方拼出的地址相同，文章互相覆盖。来源是一条用户反馈。",
            proposal="结果为空时返回一个固定的占位值。这会改变 CHG-0001 里“空字符串返回空字符串”的约定。"),
        "intent": dict(
            who="用 slugify 生成文章地址的开发者：标题全是中文或符号时结果是空字符串，拼出的地址相同，几篇文章撞在一起。",
            value="任何标题都能得到一个非空、可用的片段。",
            steps=['开发者调用 `textkit.slugify("你好")`', "得到占位值 `n-a`", "把它拼进 URL，地址不再是空的"],
            criterion=("空结果有占位值", "结果为空时返回固定的占位值，规则在文档字符串里写清楚",
                       "库函数，没有线上指标，以规则是否写清、测试是否覆盖来判断"),
            not_doing=["不做中文音译", "不保证不同标题的占位值互不相同"],
            assumption=("占位值固定为 `n-a`，分隔符随 `separator`", "需要重新定义占位值"),
            answered="这和 CHG-0001 里“空字符串返回空字符串”的约定冲突怎么办？以这次为准，旧的测试跟着改"),
        "fake": dict(
            detail="`slugify` 的结果为空时返回占位值 `n-a`（`separator` 为下划线时是 `n_a`）。这取代 CHG-0001 的 AC-2 里“返回空字符串”的约定；非空结果不变。",
            criteria=[("空结果返回占位值", "已安装 textkit", '调用 `slugify("")`、`slugify("你好")`', "都返回 `n-a`；`separator=\"_\"` 时返回 `n_a`"),
                      ("非空结果不变", "已安装 textkit", '调用 `slugify("Hello, World!")`', "仍返回 `hello-world`", "guard")],
            overview="在 `slugify` 里结果为空时改用占位值，并更新 CHG-0001 留下的旧测试。",
            impl=module(WORD_COUNT, SLUGIFY_5, TRUNCATE_WORDS),
            tests={"tests/unit/test_slugify_empty.py": TEST_EMPTY_SLUG, "tests/unit/test_slugify.py": TEST_SLUGIFY_5}),
    },
]


# 第六个变更按工作单元分（审查报告 G1）：两个实现类的单元（lib 有两个任务，场景把每个会话的任务数设成 1，分两次会话做；cli 一个），
# 两个验证类的单元（lib-checks 把测试写进第一个变更留下的 tests/unit/test_slugify.py，那里已经有 CHG-0001 的 TS-01、TS-02；
# cli-checks 用 cases 登记用例名，用例名里不带编号）。测试的用例名里带唯一编号（审查报告 G3），{ts01} 由假 agent 换成 chg<变更号>_ts01
WORDS = '''"""切词：和 word_count 一样按空白切分。"""


def words(text: str) -> list[str]:
    return text.split()
'''

INITIALS = '''"""每个词的首字母。"""
from textkit._words import words


def initials(text: str, limit: int = 0) -> str:
    """每个词的首字母，大写，按原来的顺序连起来。limit 大于 0 时只取前 limit 个词。没有词时返回空字符串。"""
    letters = [w[0].upper() for w in words(text)]
    if limit > 0:
        letters = letters[:limit]
    return "".join(letters)
'''

CLI = '''"""命令行入口：python -m textkit.cli initials <文本>。"""
import sys

from textkit.initials import initials


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or args[0] != "initials":
        print("用法：python -m textkit.cli initials <文本>", file=sys.stderr)
        return 2
    print(initials(args[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

TEST_INITIALS_APPEND = '''

def test_{ts01}_initials_of_each_word():
    from textkit.initials import initials

    assert initials("hello big world") == "HBW"
    assert initials("  a  b c ", limit=2) == "AB"


def test_{ts01}_no_words_no_initials():
    from textkit.initials import initials

    assert initials("   ") == ""
'''

TEST_CLI = '''from textkit.cli import main


def test_cli_prints_initials(capsys):
    assert main(["initials", "hello world"]) == 0
    assert capsys.readouterr().out.strip() == "HW"


def test_cli_rejects_bad_usage(capsys):
    assert main(["shout", "hello"]) == 2
    assert main(["initials"]) == 2
'''

UNIT_CRITERIA = [("取每个词的首字母", "已安装 textkit", '调用 `initials("hello big world")`、`initials("a b c", limit=2)`',
                  "分别返回 `HBW`、`AB`；没有词时返回空字符串"),
                 ("命令行入口", "已安装 textkit", '运行 `python -m textkit.cli initials "hello world"`',
                  "打印 `HW`、退出码 0；参数不对时退出码 2")]

UNITS = [{"id": "lib", "role": "dev"}, {"id": "cli", "role": "dev"}, {"id": "lib-checks", "role": "test"},
         {"id": "cli-checks", "role": "test"}]
UNIT_TASKS = [
    {"id": "T-01", "unit": "lib", "covers": ["AC-1"], "scope": ["src/textkit/_words.py"], "depends_on": [], "title": "切词"},
    {"id": "T-02", "unit": "lib", "covers": ["AC-1"], "scope": ["src/textkit/initials.py"], "depends_on": ["T-01"], "title": "首字母"},
    {"id": "T-03", "unit": "cli", "covers": ["AC-2"], "scope": ["src/textkit/cli.py"], "depends_on": [], "title": "命令行入口"},
    {"id": "T-04", "unit": "lib-checks", "covers": ["AC-1"], "scope": ["tests/unit/test_slugify.py"], "depends_on": [], "title": "首字母的测试"},
    {"id": "T-05", "unit": "cli-checks", "covers": ["AC-2"], "scope": ["tests/unit/test_cli.py"], "depends_on": [], "title": "命令行的测试"},
]
UNIT_TESTS = [
    {"id": "TS-01", "kind": "unit", "verifies": ["AC-1"], "task": "T-04", "path": "tests/unit/test_slugify.py"},
    {"id": "TS-02", "kind": "unit", "verifies": ["AC-2"], "task": "T-05", "path": "tests/unit/test_cli.py",
     "cases": ["test_cli_prints_initials", "test_cli_rejects_bad_usage"]},
]


def units_trace_parts(criteria: list) -> dict:
    return {"acceptance_criteria": [{"id": f"AC-{i}", "satisfies": ["SC-1"], "statement": c[0]} for i, c in enumerate(criteria, 1)],
            "units": [dict(u) for u in UNITS],
            "tasks": [{k: v for k, v in t.items() if k != "title"} for t in UNIT_TASKS],
            "tests": [dict(t) for t in UNIT_TESTS], "monitors": []}


def units_plan_body(title: str, overview: str) -> str:
    lines = ["", f"# Tech Plan：{title}", "", "## 1. 方案概述", "", overview, "", "## 2. 契约改动", "",
             "| 文件 | 改动摘要 | 是否向后兼容 |", "|---|---|---|", "| 无 | 这个项目没有接口、数据库和页面契约 | 是 |", "",
             "- 新增外部依赖或服务：无", "", "## 3. 数据迁移与回滚", "", "- 迁移步骤：无", "- 回滚步骤：无", "- 回滚后数据是否有损：无", "",
             "## 4. 任务", "",
             "分成四个工作单元：lib（实现类，切词和首字母）、cli（实现类，命令行入口，按 `textkit.initials.initials` 的约定调用）、"
             "lib-checks、cli-checks（验证类，只照 spec 写测试）。合并顺序 lib、cli、lib-checks、cli-checks。", ""]
    for t in UNIT_TASKS:
        lines += [f"### {t['id']} {t['title']}", "", f"- 工作单元：{t['unit']}", f"- 覆盖验收标准：{'、'.join(t['covers'])}",
                  f"- 文件范围：`{t['scope'][0]}`", f"- 依赖：{'、'.join(t['depends_on']) or '无'}", ""]
    lines += ["## 5. 测试设计", "", "### TS-01 首字母", "", "- 类型：unit", "- 验证验收标准：AC-1", "- 所属任务：T-04",
              "- 用例名里带唯一编号（chg<变更号>_ts01），和同一个文件里 CHG-0001 的 TS-01 区分开", "",
              "### TS-02 命令行入口", "", "- 类型：unit", "- 验证验收标准：AC-2", "- 所属任务：T-05",
              "- 用例在 trace.yaml 里用 cases 列出：test_cli_prints_initials、test_cli_rejects_bad_usage", "",
              "## 6. 监控", "", "没有可度量的成功标准，不设监控项。", ""]
    return "\n".join(lines)


def unit_files(cid: str, task: str, cwd: Path) -> dict[str, str]:
    """工作单元的假 agent 做一个任务时写的文件。"""
    tag = f"chg{cid.split('-')[1]}_ts01"
    if task == "T-01":
        return {"src/textkit/_words.py": WORDS}
    if task == "T-02":
        return {"src/textkit/initials.py": INITIALS}
    if task == "T-03":
        return {"src/textkit/cli.py": CLI}
    if task == "T-04":
        current = (cwd / "tests/unit/test_slugify.py").read_text(encoding="utf-8")
        added = TEST_INITIALS_APPEND.replace("{ts01}", tag)
        return {"tests/unit/test_slugify.py": current if added in current else current.rstrip("\n") + "\n" + added}
    if task == "T-05":
        return {"tests/unit/test_cli.py": TEST_CLI}
    raise KeyError(task)


CHANGES.append({
    "key": "initials-units", "title": "给 textkit 加取首字母的函数和命令行入口", "faults": [],
    "intent": dict(
        who="写脚本的人想在命令行里直接得到一串词的首字母缩写（例如给分支、标签起短名），现在只能自己写一段 Python。",
        value="库里有一个 `initials` 函数，命令行可以直接调用它。",
        steps=['开发者调用 `textkit.initials.initials("hello big world")`', "得到 `HBW`",
               '或在命令行运行 `python -m textkit.cli initials "hello world"`'],
        criterion=("首字母规则明确", "切词规则和 word_count 一致，取几个、大小写在文档字符串里写清楚",
                   "库函数和命令行入口，没有线上指标，以规则是否写清、测试是否覆盖来判断"),
        not_doing=["不处理连字符连起来的词", "命令行只提供这一个子命令"],
        assumption=("首字母一律转成大写", "需要另外定义大小写规则"),
        answered="没有词时怎么办？返回空字符串"),
    "fake": dict(
        detail="`initials(text, limit=0)`：按空白切词（和 `word_count` 相同），取每个词的首字母、转成大写，按原来的顺序连起来；"
               "`limit` 大于 0 时只取前 `limit` 个词；没有词时返回空字符串。`python -m textkit.cli initials <文本>` 打印结果，退出码 0；"
               "参数不对时退出码 2。",
        criteria=UNIT_CRITERIA,
        overview="新增 `src/textkit/_words.py`（切词）、`src/textkit/initials.py`（首字母）、`src/textkit/cli.py`（命令行入口）。"
                 "按组件分成工作单元，实现和测试各两个。",
        impl="", tests={t["path"]: "" for t in UNIT_TESTS}, units=True),
})


# 第七个变更改命令行契约（审查报告 G2）：把子命令 count 改名为 words。改名对调用方是不兼容的，方案里却声明“兼容”
# （假 architect 照剧本写错）。引擎用项目的核对脚本判定出不兼容，按 lanes.yaml 的规则把通道升到 critical，要人批准方案
TEST_CLI_MAIN = '''from textkit.__main__ import main


def test_{ts01}_words_prints_the_word_count(capsys):
    assert main(["words", "a b  c"]) == 0
    assert capsys.readouterr().out.strip() == "3"


def test_{ts02}_count_is_gone(capsys):
    assert main(["count", "a b"]) == 2
    assert main(["words"]) == 2
'''

CHANGES.append({
    "key": "cli-rename", "title": "命令行的 count 子命令改名为 words", "faults": ["contract-declared-compatible"],
    "intent": dict(
        who="在脚本里调用 `python -m textkit count` 的人反映子命令的名字和库函数 `word_count` 对不上，新同事常常写成 `words`。",
        value="命令行的子命令和库的用语一致，叫 `words`。",
        steps=['运行 `python -m textkit words "a b c"`', "得到 `3`", "旧的 `count` 不再可用（调用方随这次发布一起改）"],
        criterion=("子命令的名字和库一致", "命令行只有 words 一个子命令，用法写在帮助里",
                   "命令行入口，没有线上指标，以契约和测试为准"),
        not_doing=["不保留 count 作为别名", "不增加别的子命令"],
        assumption=("调用 count 的脚本都在这个仓库的使用方手里，可以一起改", "需要保留 count 一段时间"),
        answered="要不要保留 count 作为别名？不保留"),
    "fake": dict(
        detail="`python -m textkit words <文本>` 打印词数（和 `word_count` 相同），退出码 0；`count` 和参数不对时打印用法、退出码 2。",
        criteria=[("words 打印词数", "已安装 textkit", '运行 `python -m textkit words "a b  c"`', "打印 `3`，退出码 0"),
                  ("count 不再可用", "已安装 textkit", '运行 `python -m textkit count "a b"`', "打印用法，退出码 2")],
        overview="改 `src/textkit/__main__.py` 的子命令名，契约 `contracts/cli.json` 跟着改。",
        # 方案里声明“兼容”：这是剧本里故意写错的地方（G2 的故障），引擎要用契约自己的核对判定出来
        contract_rows=["| `contracts/cli.json` | count 改名为 words | 是 |"],
        staged="无（命令行入口随版本一起发布，没有灰度）",
        contracts={"contracts/cli.json": CLI_CONTRACT_2},
        impl="", impl_files={"src/textkit/__main__.py": MAIN_2},
        tests={"tests/unit/test_cli_main.py": TEST_CLI_MAIN}),
})


# ---------- 剧本的接口：run_scenario.py 的假 agent 和扮演人的脚本通过这些函数拿到项目相关的东西 ----------

def dev_files(fx: dict, cwd: Path) -> dict[str, str]:
    """dev 写的文件：{路径: 内容}。"""
    return dict(fx["impl_files"]) if fx.get("impl_files") else {"src/textkit/__init__.py": fx["impl"]}


def test_files(fx: dict, cwd: Path) -> dict[str, str]:
    cid = os.environ.get("AIPM_CHANGE") or "CHG-0000"
    tag = f"chg{cid.split('-')[1]}"
    return {path: body.replace("{ts01}", f"{tag}_ts01").replace("{ts02}", f"{tag}_ts02") for path, body in fx["tests"].items()}


def release_plan(cid: str, title: str) -> dict:
    return {"change_id": cid, "summary": f"发布《{title}》",
            "deploy": {"command": f"sh scripts/release/deploy.sh {cid}", "steps": ["把主干快进到被确认发布的提交"]},
            "verify": {"command": "sh scripts/release/verify.sh"},
            "rollback": {"command": f"sh scripts/release/rollback.sh {cid}", "steps": ["把主干退回这次发布之前"], "data_loss": "无"},
            "staged_rollout": []}


# 事故的修复：architect 划定的范围、test 写的复现测试、dev 的修复
FIX = {"scope": DEV_SCOPE, "test_path": REPRO_PATH, "test": REPRO_TEST,
       "subject": "修复：长标题不再报错", "test_subject": "复现测试：长标题"}


def fix_files(cwd: Path) -> dict[str, str]:
    module = cwd / "src" / "textkit" / "__init__.py"
    return {"src/textkit/__init__.py": module.read_text(encoding="utf-8").replace(LATENT_BUG, "")}


def inject_latent(sc, ws: Path, fake: bool) -> list[str]:
    """人确认发布之前提交一个测试和发布后检查都拦不住的问题。返回改了哪些文件。"""
    module = ws / "src" / "textkit" / "__init__.py"
    module.write_text(module.read_text(encoding="utf-8") + LATENT_BUG, encoding="utf-8")
    return ["src/textkit/__init__.py"]


def live_restored(sc, before: str) -> bool:
    """事故回滚之后线上是发布之前的版本：这个示例项目的线上就是主干，回滚把主干退回发布之前。"""
    return sc.git("rev-parse", "main") == before


def fix_is_live(sc, commit: str) -> bool:
    return sc.sh("git", "merge-base", "--is-ancestor", commit, "main", check=False).returncode == 0
