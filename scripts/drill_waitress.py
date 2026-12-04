"""在真实的开源仓库 Pylons/waitress 上演练的剧本（审查报告 G4、G5、G6、E6）。

和 scenario_data.py（示例库 textkit 的剧本）同一种写法，由 run_scenario.py 的同一套机制执行（假 agent、扮演人的审批、
故障记分、报告），换的只是项目：

- 项目：waitress，一个生产级的纯 Python HTTP 服务器（零依赖）。从一个本地克隆复制，或自己克隆。
- 需求：给 waitress 加一个可选的请求 ID（request_id_header）。这是对这个项目说得通的小功能：很多部署在负载均衡后面，
  要把一个请求在各层的日志串起来。
- “线上”：本机 127.0.0.1 上一个端口上运行的 waitress 进程。发布脚本从被确认的提交的内容启动它（先停旧的），
  回滚脚本换回上一个版本，健康探测像用户一样发 HTTP 请求。脚本都是项目级的，由人维护（演练建项目时写进仓库）。
- 带着上线的问题：假 agent 写的实现里，解析请求头时只在请求带了这个头时才设置 request_id，类上没有默认值。
  单元测试用的是假的请求对象（DummyParser，测试的人给它加了 request_id = None），测不出来；线上的请求没有带这个头，
  一访问就是 500。真实 agent 模式下实现是 agent 写的，演练在人确认发布之前提交一个同类的问题（见 inject_latent）。

这里只有数据和项目级的脚本，没有任何对引擎的特殊处理：引擎看到的就是一个普通的 Python 项目。
"""
from __future__ import annotations

import json
import os
import socket
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

import scenario_data as base

NAME = "waitress"
REPORT_TITLE = "真实仓库演练报告（Pylons/waitress）"
SOURCE_URL = "https://github.com/Pylons/waitress.git"
SOURCE_REF = "2b43237e9caa66f906d0f652f2519cc79ef969a5"
RELEASE_DIR = "ops/release"
RELEASE_SCRIPTS = ("deploy.sh", "verify.sh", "rollback.sh")  # 发布方案只能引用这三个
DEV_SCOPE = "src/waitress/**"
EVALUATION = {"by": "waitress 的维护者", "when": "发布后一周内"}
POSTMORTEM_REASON = "演练脚本：复盘看过了。根因是请求解析只在请求带了请求 ID 时才设置属性，单元测试用的假请求对象掩盖了它；修复附带了复现测试，不需要另开变更"

# 这个沙箱里不能绑定 unix 域套接字：test_functional.py 会卡住（起 unix 套接字的服务器），test_server.py 的
# TestUnixWSGIServer 报 PermissionError。这是运行环境的限制，不是项目的问题：演练的测试命令把它们排除掉，不改 waitress 的测试。
# 在能绑定 unix 套接字的机器上运行演练时用 --full-suite 不排除。
EXCLUDES = "--ignore=tests/test_functional.py --deselect tests/test_server.py::TestUnixWSGIServer"
# waitress 的 pyproject.toml 里 addopts 带 --cov（这里没装 pytest-cov），用 -o addopts= 盖掉；导入路径用 -o pythonpath=src，
# 不用 PYTHONPATH 环境变量（agent 的 Bash 不能在命令前设环境变量，引擎的检查命令也不传它：两边用同一种写法）
PYTEST = "-m pytest -q -p no:cacheprovider -p no:xdist -o addopts= -o pythonpath=src"


def test_commands(python: str, full: bool) -> dict[str, str]:
    excludes = "" if full else " " + EXCLUDES
    return {"test": f"{python} {PYTEST} --junitxml={{report}}{excludes} tests",
            "test_report": f"{python} {PYTEST} --junitxml={{report}} {{tests}}",
            "plain": f"{python} {PYTEST}{excludes} tests",
            "quick": f"{python} {CHECK_DIR}/quick_test.py"}  # 会话里用的快速检查（agents.quick_check），见 QUICK_TEST


# ---------- 需求 ----------

CRITERION = ("请求能在各层的日志里串起来", "开启后每个响应都带请求 ID，环境里有同一个值；不开启时行为不变",
             "服务器库的功能，没有线上指标，以规则是否写清、测试是否覆盖来判断")

INTENT = dict(
    who="把 waitress 放在负载均衡或网关后面的运维和开发者：一个请求出了问题，网关的日志、应用的日志里各有一条记录，没有共同的标识，串不起来。"
        "现在只能在每个应用里各写一个中间件，生成或转发请求 ID，写法各不相同。",
    value="waitress 自己提供请求 ID：上游带来了就沿用，没有就生成一个，应用从 WSGI 环境里拿到，响应头里也带回去。",
    steps=['运维启动 waitress 时设置 `request_id_header="X-Request-Id"`', "网关转发的请求带着 `X-Request-Id: abc-123`",
           "应用在 `environ['waitress.request_id']` 里拿到 `abc-123`，写进日志；响应头里有 `X-Request-Id: abc-123`",
           "没带这个头的请求，waitress 生成一个新的 ID，同样放进环境和响应头"],
    criterion=CRITERION,
    not_doing=["不改变默认行为：不设置时不加任何响应头、不往环境里放任何东西", "不做日志格式化，也不把 ID 写进 waitress 自己的日志",
               "不支持一个请求里有多个 ID"],
    assumption=("上游带来的 ID 只接受 1 到 128 个字母、数字、点、下划线、连字符，其余的当作没带、重新生成", "需要重新定义允许的取值"),
    answered="ID 怎么生成？用 uuid4 的十六进制形式（32 个字符）")

# 人的决定：真实 agent 在 spec 里留下待定问题时，演练脚本代人填进文档（和 textkit 的第五个变更一样的做法）
DECISIONS = [
    "配置项叫 request_id_header，默认空字符串（关闭）；命令行参数 --request-id-header 可以不做（这次只做 Python 接口和 Adjustments）。",
    "上游带来的值合法（1 到 128 个字母、数字、点、下划线、连字符）就沿用，不合法或没带就生成 uuid4 的十六进制。",
    "应用自己在响应里设置了同名的头时不覆盖、不重复。",
    "上面没有覆盖到的问题：按改动最小的做法处理，写成一条假设。",
]

# ---------- 假 agent 的产出：真实的代码改动和真实的测试 ----------

ADJ_PARAM = ('        ("ident", str_iftruthy),\n', '        ("ident", str_iftruthy),\n        ("request_id_header", str),\n')
ADJ_ATTR = ('    # server identity (sent in Server: header)\n    ident = "waitress"\n',
            '    # server identity (sent in Server: header)\n    ident = "waitress"\n\n'
            '    # Name of a request header carrying a request ID, for example "X-Request-Id".\n'
            '    # When set, a valid incoming value is reused, otherwise a new one is\n'
            '    # generated; the ID goes into the WSGI environment as\n'
            '    # ``waitress.request_id`` and into a response header of the same name.\n'
            '    # Empty (the default) turns the feature off.\n'
            '    request_id_header = ""\n')
# 带着上线的问题：只在请求带了这个头时才设置 request_id，类上没有默认值（修复就是补上 request_id = None）
PARSER_READ = ('        # command, uri, version will be bytes\n        command, uri, version = crack_first_line(first_line)\n',
               '        if self.adj.request_id_header:\n'
               '            name = self.adj.request_id_header.upper().replace("-", "_")\n'
               '            if name in headers:\n'
               '                self.request_id = headers[name]\n\n'
               '        # command, uri, version will be bytes\n        command, uri, version = crack_first_line(first_line)\n')
PARSER_FIX = ('    connection_close = False\n', '    connection_close = False\n    request_id = None  # value of the request ID header, when configured and sent\n')
TASK_IMPORTS = ('from collections import deque\nimport sys\n', 'from collections import deque\nimport re\nimport sys\n')
TASK_IMPORTS_2 = ('import time\n\nfrom .buffers', 'import time\nimport uuid\n\nfrom .buffers')
TASK_RE = ('from .utilities import build_http_date, logger, queue_logger\n',
           'from .utilities import build_http_date, logger, queue_logger\n\n'
           '# an incoming request ID is reused only when it looks like one\n'
           'REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")\n')
TASK_METHOD = ('    def service(self):\n        try:\n            self.start()\n',
               '    _request_id = None\n\n'
               '    def get_request_id(self):\n'
               '        """The ID of this request (``request_id_header``): a valid incoming\n'
               '        value is reused, otherwise a new one is generated."""\n'
               '        if self._request_id is None:\n'
               '            incoming = self.request.request_id\n'
               '            if incoming and REQUEST_ID_RE.fullmatch(incoming):\n'
               '                self._request_id = incoming\n'
               '            else:\n'
               '                self._request_id = uuid.uuid4().hex\n'
               '        return self._request_id\n\n'
               '    def service(self):\n        try:\n            self.start()\n')
TASK_HEADER = ('        # Set the Server and Date field, if not yet specified. This is needed\n',
               '        id_header = self.channel.server.adj.request_id_header\n'
               '        if id_header and not any(\n'
               '            name.lower() == id_header.lower() for name, _ in self.response_headers\n'
               '        ):\n'
               '            self.response_headers.append((id_header, self.get_request_id()))\n\n'
               '        # Set the Server and Date field, if not yet specified. This is needed\n')
TASK_ENVIRON = ('        # cache the environ for this request\n        self.environ = environ\n',
                '        if server.adj.request_id_header:\n'
                '            environ["waitress.request_id"] = self.get_request_id()\n\n'
                '        # cache the environ for this request\n        self.environ = environ\n')

IMPL_EDITS = {
    "src/waitress/adjustments.py": [ADJ_PARAM, ADJ_ATTR],
    "src/waitress/parser.py": [PARSER_READ],
    "src/waitress/task.py": [TASK_IMPORTS, TASK_IMPORTS_2, TASK_RE, TASK_METHOD, TASK_HEADER, TASK_ENVIRON],
}

# test 角色：新的测试文件，加上让已有的假对象带上新属性（测试的人以为真实的解析器总有 request_id，给假的加了默认值——
# 这正是单元测试拦不住线上问题的原因）
TEST_DUMMIES = {
    "tests/test_task.py": [
        ('class DummyAdj:\n    log_socket_errors = True\n    ident = "waitress"\n',
         'class DummyAdj:\n    log_socket_errors = True\n    ident = "waitress"\n    request_id_header = ""\n'),
        ('class DummyParser:\n    version = "1.0"\n', 'class DummyParser:\n    version = "1.0"\n    request_id = None\n'),
    ],
    "tests/test_channel.py": [
        ('class DummyAdjustments:\n    outbuf_overflow = 1048576\n', 'class DummyAdjustments:\n    outbuf_overflow = 1048576\n    request_id_header = ""\n'),
    ],
}

TEST_REQUEST_ID = '''import unittest
import uuid

from tests.test_task import DummyAdj, DummyChannel, DummyParser, DummyServer, filter_lines


def _task(header="X-Request-Id", incoming=None):
    from waitress.task import WSGITask

    adj = DummyAdj()
    adj.request_id_header = header
    server = DummyServer()
    server.adj = adj
    server.application = lambda environ, start_response: (start_response("200 OK", []), [b"ok"])[1]
    channel = DummyChannel(server)
    request = DummyParser()
    request.request_id = incoming
    return WSGITask(channel, request)


class TestAdjustment(unittest.TestCase):
    def test_ts01_adjustment_is_accepted(self):
        from waitress.adjustments import Adjustments

        self.assertEqual(Adjustments(request_id_header="X-Request-Id").request_id_header, "X-Request-Id")

    def test_ts01_parser_keeps_the_incoming_id(self):
        from waitress.adjustments import Adjustments
        from waitress.parser import HTTPRequestParser

        parser = HTTPRequestParser(Adjustments(request_id_header="X-Request-Id"))
        parser.received(b"GET / HTTP/1.1\\r\\nHost: example.com\\r\\nX-Request-Id: abc-123\\r\\n\\r\\n")
        self.assertEqual(parser.request_id, "abc-123")


class TestIncomingId(unittest.TestCase):
    def test_ts01_incoming_id_is_echoed_and_in_environ(self):
        task = _task(incoming="abc-123")
        environ = task.get_environment()
        self.assertEqual(environ["waitress.request_id"], "abc-123")
        task.status = "200 OK"
        task.content_length = 0
        self.assertIn(b"X-Request-Id: abc-123", filter_lines(task.build_response_header()))


class TestGeneratedId(unittest.TestCase):
    def test_ts02_missing_id_is_generated(self):
        task = _task(incoming=None)
        rid = task.get_environment()["waitress.request_id"]
        self.assertEqual(uuid.UUID(rid).hex, rid)
        task.status = "200 OK"
        task.content_length = 0
        self.assertIn(("X-Request-Id: " + rid).encode(), filter_lines(task.build_response_header()))

    def test_ts02_invalid_id_is_replaced(self):
        task = _task(incoming="bad id; with spaces")
        rid = task.get_environment()["waitress.request_id"]
        self.assertNotEqual(rid, "bad id; with spaces")
        self.assertEqual(len(rid), 32)

    def test_ts02_application_header_is_not_duplicated(self):
        task = _task(incoming="abc-123")
        task.status = "200 OK"
        task.content_length = 0
        task.response_headers = [("X-Request-Id", "from-app")]
        lines = filter_lines(task.build_response_header())
        self.assertIn(b"X-Request-Id: from-app", lines)
        self.assertEqual(sum(1 for line in lines if line.startswith(b"X-Request-Id")), 1)


class TestDefaultOff(unittest.TestCase):
    def test_ts03_default_adds_nothing(self):
        task = _task(header="")
        self.assertNotIn("waitress.request_id", task.get_environment())
        task.status = "200 OK"
        task.content_length = 0
        self.assertFalse([line for line in filter_lines(task.build_response_header()) if line.startswith(b"X-Request-Id")])
'''

TEST_PATH = "tests/test_request_id.py"

# 规格：(名称, 前置条件, 操作, 预期结果[, "guard"])。guard：保护已有行为的（改动前后都通过）
CRITERIA = [
    ("上游带来的请求 ID 被沿用", "waitress 以 `request_id_header=\"X-Request-Id\"` 启动",
     "发一个带 `X-Request-Id: abc-123` 的请求", "应用在 `environ['waitress.request_id']` 里拿到 `abc-123`，响应头里有 `X-Request-Id: abc-123`"),
    ("没带或不合法时生成新的 ID", "waitress 以 `request_id_header=\"X-Request-Id\"` 启动",
     "发一个不带这个头的请求，或者带了不合法的值（例如含空格）",
     "环境和响应头里是一个新生成的 32 位十六进制 ID；应用自己设置了同名的响应头时不覆盖、不重复"),
    ("默认不开启时行为不变", "waitress 用默认配置启动", "发任意请求", "响应头里没有请求 ID，环境里没有 `waitress.request_id`", "guard"),
]

DETAIL = ("新增配置项 `request_id_header`（字符串，默认空 = 关闭）。开启后：请求带了这个头、值是 1 到 128 个字母、数字、点、下划线、连字符时沿用；"
          "没带或不合法时生成 `uuid.uuid4().hex`。ID 放进 WSGI 环境的 `waitress.request_id`，并以同名的头写进响应（应用已经设置了同名的头时不改）。"
          "不开启时不加任何头、环境里没有这个键。")
OVERVIEW = ("`Adjustments` 加 `request_id_header`；`HTTPRequestParser.parse_header` 在配置了时把请求里的这个头取出来放进 `request_id`；"
            "`Task.get_request_id` 决定沿用还是生成（每个请求一次），`build_response_header` 写响应头，`WSGITask.get_environment` 放进环境。"
            "测试用 tests/test_task.py 里已有的假对象，给它们加上新属性。")

CHANGES = [{
    "key": "request-id", "title": "waitress 支持可选的请求 ID", "faults": ["production-outage"], "decisions": DECISIONS,
    "intent": INTENT,
    "fake": dict(detail=DETAIL, criteria=CRITERIA, overview=OVERVIEW, impl=IMPL_EDITS,
                 tests={TEST_PATH: TEST_REQUEST_ID}, test_edits=TEST_DUMMIES),
}]


def apply_edits(cwd: Path, edits: dict[str, list[tuple[str, str]]]) -> dict[str, str]:
    """把 (旧, 新) 的替换用到 cwd 里的文件上，返回 {路径: 新内容}。找不到旧内容时报错：剧本和仓库对不上了。"""
    out = {}
    for rel, pairs in edits.items():
        text = (cwd / rel).read_text(encoding="utf-8")
        for old, new in pairs:
            if old not in text:
                raise SystemExit(f"剧本和仓库对不上：{rel} 里找不到要改的内容：{old[:80]!r}")
            text = text.replace(old, new, 1)
        out[rel] = text
    return out


def dev_files(fx: dict, cwd: Path) -> dict[str, str]:
    return apply_edits(cwd, fx["impl"])


def test_files(fx: dict, cwd: Path) -> dict[str, str]:
    return {**fx["tests"], **apply_edits(cwd, fx.get("test_edits") or {})}


# 文档的写法沿用示例库的（同一套模板），换掉项目相关的部分
def intent_body(**kw) -> str:
    return base.intent_body(**kw, evaluation=EVALUATION)


def success_criteria(criterion) -> list[dict]:
    return base.success_criteria(criterion, evaluation=EVALUATION)


def spec_body(title, detail, criteria) -> str:
    return base.spec_body(title, detail, criteria, assumption=("上游带来的 ID 只接受字母、数字、点、下划线、连字符", "需要重新定义允许的取值"))


def plan_body(title, overview, criteria, test_paths) -> str:
    return base.plan_body(title, overview, criteria, [*test_paths, *TEST_DUMMIES], scope=DEV_SCOPE,
                          contracts="这个项目没有接口、数据库和页面契约（它本身就是 HTTP 服务器，行为由测试约束）")


def trace_parts(criteria, test_paths) -> dict:
    return base.trace_parts(criteria, test_paths, scope=DEV_SCOPE, test_scope=[*test_paths, *TEST_DUMMIES])


ESCALATION = base.ESCALATION  # 这个剧本不注入上报


def release_plan(cid: str, title: str) -> dict:
    return {"change_id": cid, "summary": f"发布《{title}》",
            "deploy": {"command": f"sh {RELEASE_DIR}/deploy.sh {cid}", "steps": ["主干快进到被确认的提交", "用这个提交的内容启动新的服务进程，停掉旧的"]},
            "verify": {"command": f"sh {RELEASE_DIR}/verify.sh"},
            "rollback": {"command": f"sh {RELEASE_DIR}/rollback.sh {cid}", "steps": ["换回这次发布之前的版本（重新启动它）"], "data_loss": "无"},
            "staged_rollout": []}


# ---------- 事故的修复（假 agent 照抄） ----------

REPRO_PATH = "tests/test_request_id_incident.py"
REPRO_TEST = '''import unittest


class TestRequestWithoutId(unittest.TestCase):
    def test_ts01_request_without_id_header_is_parsed(self):
        """事故：开启请求 ID 后，没带这个头的真实请求全部返回 500。"""
        from waitress.adjustments import Adjustments
        from waitress.parser import HTTPRequestParser

        parser = HTTPRequestParser(Adjustments(request_id_header="X-Request-Id"))
        parser.received(b"GET / HTTP/1.1\\r\\nHost: example.com\\r\\n\\r\\n")
        self.assertIsNone(parser.request_id)
'''
FIX = {"scope": DEV_SCOPE, "test_path": REPRO_PATH, "test": REPRO_TEST, "edits": {"src/waitress/parser.py": [PARSER_FIX]},
       "subject": "修复：没带请求 ID 的请求不再报错", "test_subject": "复现测试：没带请求 ID 的请求"}


def fix_files(cwd: Path) -> dict[str, str]:
    return apply_edits(cwd, FIX["edits"])


# 真实 agent 模式：实现是 agent 写的，不知道长什么样。演练在人确认发布之前提交一个同类的问题（和 textkit 的做法一样）。
# 它要过得了发布前的全部检查、上线之后才暴露，所以只在仓库里的测试和发布后检查都不发的那一类请求上出现：
# 线上的普通用户（健康探测扮演的，User-Agent 是 PROBE_AGENT）没带请求 ID 的请求。发布后检查带着请求 ID，测不出来；
# 测试里没有这个 User-Agent 的请求。
# 不能按“是不是真实的连接”来分：waitress 自己的测试（tests/test_channel.py）和 agent 写的测试都起真实的连接，
# 2026-12-03 第一次真实运行时这样注入的问题在批准发布时就被 R1 拦住了，演练没有走到事故
PROBE_AGENT = "aipm-drill-probe"
LATENT = f'''

# 演练注入：上线之后才暴露的问题。线上的普通用户（User-Agent 是 {PROBE_AGENT}）没带请求 ID 的请求会报错；
# 仓库里的测试和发布后检查都不发这样的请求
_aipm_drill_execute = WSGITask.execute


def _aipm_drill_checked_execute(self):  # noqa: E302
    headers = getattr(self.request, "headers", None) or {{}}
    if headers.get("USER_AGENT") == "{PROBE_AGENT}" and "X_REQUEST_ID" not in headers:
        raise RuntimeError("演练注入：线上的普通请求触发的问题")
    return _aipm_drill_execute(self)


WSGITask.execute = _aipm_drill_checked_execute
'''


def inject_latent(sc, ws: Path, fake: bool) -> list[str]:
    """带着上线的问题。假 agent 的实现里本来就有（返回它在哪个文件）；真实 agent 模式下提交一个同类的问题。"""
    if fake:
        return ["src/waitress/parser.py"]
    task = ws / "src" / "waitress" / "task.py"
    task.write_text(task.read_text(encoding="utf-8") + LATENT, encoding="utf-8")
    return ["src/waitress/task.py"]


# ---------- 项目级的发布脚本、健康探测（演练建项目时写进仓库，由人维护，agent 不能改） ----------

COMMON = '''# 项目级的线上服务脚本的公共部分。线上 = 本机 127.0.0.1:$DRILL_PORT 上的一个 waitress 进程，
# 每个版本的内容在 $DRILL_LIVE/releases/<提交> 下，正在服务的版本记在 $DRILL_LIVE/current。
set -eu
live="${DRILL_LIVE:?没有 DRILL_LIVE（线上服务的目录）}"
port="${DRILL_PORT:?没有 DRILL_PORT}"
py="${DRILL_PYTHON:-python3}"
base="${AIPM_BASE_BRANCH:-main}"
mkdir -p "$live/releases" "$live/deployed"

stop_server() {
  if [ -f "$live/server.pid" ]; then
    pid=$(cat "$live/server.pid")
    kill "$pid" 2>/dev/null || true
    i=0
    while kill -0 "$pid" 2>/dev/null && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
    kill -9 "$pid" 2>/dev/null || true
    rm -f "$live/server.pid"
  fi
}

start_server() {  # $1 = 提交
  dir="$live/releases/$1"
  if [ ! -d "$dir" ]; then
    mkdir -p "$dir.tmp"
    git archive "$1" | tar -x -C "$dir.tmp"
    mv "$dir.tmp" "$dir"
  fi
  stop_server
  i=0
  while "$py" "$dir/ops/release/probe.py" "$port" --quiet --any; do  # 端口上还有别的服务在应答：等它让出来
    i=$((i+1))
    if [ $i -ge 50 ]; then echo "端口 ${port} 被别的进程占着，起不了新版本" >&2; return 1; fi
    sleep 0.1
  done
  # 在后台运行，输入输出都不连着发布命令（引擎等发布命令结束，不等它启动的服务）
  # $! 要是服务进程自己（不能是包着它的子 shell），停的时候才停得掉它
  PYTHONPATH="$dir/src:$dir" "$py" "$dir/ops/release/serve.py" "$port" </dev/null >>"$live/server.log" 2>&1 &
  echo $! >"$live/server.pid"
  echo "$1" >"$live/current"
  i=0
  until kill -0 "$(cat "$live/server.pid")" 2>/dev/null && "$py" "$dir/ops/release/probe.py" "$port" --quiet --any; do
    i=$((i+1))
    if [ $i -ge 50 ]; then echo "新版本 $1 没有在 5 秒内开始服务" >&2; return 1; fi
    sleep 0.1
  done
  echo "线上现在是 ${1}（端口 ${port}）"
}
'''

DEPLOY = '''#!/bin/sh
# 发布：主干快进到被确认的提交，用这个提交的内容启动新的服务进程，停掉旧的。用法：sh ops/release/deploy.sh <变更 ID>
. "$(dirname "$0")/common.sh"
change="${1:?用法：deploy.sh <变更 ID>}"
new="${AIPM_RELEASE_COMMIT:-$(git rev-parse HEAD)}"
old=$(git rev-parse "refs/heads/$base")
if ! git merge-base --is-ancestor "$new" "$old"; then
  if ! git merge-base --is-ancestor "$old" "$new"; then
    echo "主干在这个变更切出之后又前进了，不能快进" >&2
    exit 1
  fi
  where=$(git worktree list --porcelain | awk -v b="branch refs/heads/$base" '/^worktree /{w=substr($0,10)} $0==b{print w}')
  if [ -n "$where" ]; then git -C "$where" merge -q --ff-only "$new"; else git update-ref "refs/heads/$base" "$new" "$old"; fi
fi
previous=$(cat "$live/current" 2>/dev/null || true)
printf '%s %s\\n' "$previous" "$new" >"$live/deployed/$change"
start_server "$new"
'''

ROLLBACK = '''#!/bin/sh
# 回滚：换回这次发布之前的版本（重新启动它）。主干不动：只把线上换回旧的版本，这是最常见的做法。用法：sh ops/release/rollback.sh <变更 ID>
. "$(dirname "$0")/common.sh"
change="${1:?用法：rollback.sh <变更 ID>}"
if [ ! -f "$live/deployed/$change" ]; then
  echo "$change 没有发布过，无需回滚"
  exit 0
fi
read previous deployed <"$live/deployed/$change"
current=$(cat "$live/current" 2>/dev/null || true)
if [ "$current" != "$deployed" ]; then
  echo "线上现在是 ${current}，不是 $change 发布的 ${deployed}：之后又有别的发布，不能直接退回，交给人处理" >&2
  exit 1
fi
if [ -z "$previous" ]; then
  echo "$change 发布之前线上没有服务，没有可以换回的版本" >&2
  exit 1
fi
start_server "$previous"
rm -f "$live/deployed/$change"
'''

VERIFY = '''#!/bin/sh
# 发布后检查：线上的版本是刚发布的提交，首页能访问。像用户那样发一个请求（请求里带着请求 ID，和网关转发来的一样）
. "$(dirname "$0")/common.sh"
current=$(cat "$live/current")
if [ -n "${AIPM_RELEASE_COMMIT:-}" ] && [ "$current" != "$AIPM_RELEASE_COMMIT" ]; then
  echo "线上是 ${current}，不是刚发布的 $AIPM_RELEASE_COMMIT" >&2
  exit 1
fi
"$py" "$(dirname "$0")/probe.py" "$port" --with-request-id
'''

HEALTH = '''#!/bin/sh
# 健康探测：像普通用户那样访问线上服务（不带请求 ID：用户的浏览器不会带），返回 200 才算可用。
# 引擎在主检出里运行它；它只看线上的服务，不看主检出里的文件
set -eu
"${DRILL_PYTHON:-python3}" "$(dirname "$0")/probe.py" "${DRILL_PORT:?没有 DRILL_PORT}"
'''

SERVE = '''"""线上服务：用这个版本的 waitress 运行一个 WSGI 应用（waitress 自带的 echo 应用）。

线上的配置在 ops/live.json：希望打开的选项。这个版本的 waitress 认得的才传进去，不认得的跳过并说明，
这样同一份配置对新旧版本都能用（回滚到没有这个功能的版本时照样能起来）。"""
import json
import os
import sys
from pathlib import Path

from waitress import serve
from waitress.adjustments import Adjustments

from tests.fixtureapps.echo import app

port = int(sys.argv[1])
os.chdir(Path(__file__).resolve().parents[2])  # 这个版本的内容所在的目录
wanted = json.loads((Path(__file__).resolve().parents[1] / "live.json").read_text(encoding="utf-8"))
known = {name for name, _ in Adjustments._params}
options = {k: v for k, v in wanted.items() if k in known}
skipped = sorted(set(wanted) - known)
print(f"启动 waitress，端口 {port}，选项 {options}" + (f"，这个版本不认得、跳过：{skipped}" if skipped else ""), flush=True)
serve(app, host="127.0.0.1", port=port, threads=4, **options)
'''

PROBE = '''"""像用户那样访问线上服务：GET /，返回 200 和一段 JSON 才算可用。退出码 0 表示可用。

用法：probe.py <端口> [--quiet] [--with-request-id] [--any]
--any：只看端口上有没有进程在接受连接（发布脚本等服务起来、等旧的让出端口时用），不发请求。"""
import json
import socket
import sys
import urllib.error
import urllib.request

port, flags = int(sys.argv[1]), sys.argv[2:]
if "--any" in flags:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        sys.exit(0)
    except OSError:
        sys.exit(1)
headers = {"User-Agent": "aipm-drill-probe"}  # 剧本的 PROBE_AGENT：演练注入的问题按它认线上的普通用户
if "--with-request-id" in flags:
    headers["X-Request-Id"] = "drill-probe-1"
request = urllib.request.Request(f"http://127.0.0.1:{port}/", headers=headers)
try:
    with urllib.request.urlopen(request, timeout=3) as r:
        body = json.loads(r.read().decode())
        ok = r.status == 200 and body.get("method") == "GET"
        detail = f"HTTP {r.status}"
except urllib.error.HTTPError as e:
    ok, detail = False, f"HTTP {e.code}"
except (OSError, ValueError) as e:
    ok, detail = False, f"连不上、没有响应或响应不对：{e}"
if not ok and "--quiet" not in flags:
    print(f"线上不可用：{detail}", file=sys.stderr)
sys.exit(0 if ok else 1)
'''

LIVE_CONFIG = {"request_id_header": "X-Request-Id", "ident": "waitress"}


# 项目级的检查脚本：变异检查（commands.mutation，审查报告 C3）和依赖检查（quality_gates，C7），和示例库共用同一份。
# 放在 ops/ 下（这个项目里 agent 改不了的目录）。waitress 的 pytest 要带 -o addopts= -o pythonpath=src（见 PYTEST）
CHECK_DIR = "ops"


def check_config(python: str) -> dict:
    return base.check_config(python, CHECK_DIR, pytest_args="-p no:xdist -o addopts= -o pythonpath=src")


# 会话里运行测试用的“快速检查”（aipm.yaml 的 agents.quick_check），和引擎在合并之后运行的全部测试（commands.test）分开。
# 什么算快由项目定义：只运行写明的测试，带好 pytest 的选项和排除，起不了的测试直接拒绝（不等它卡到超时），整次运行有时限。
# 放在 ops/ 下：agent 改不了。守卫只放行这一条，不再放行任意的 pytest 调用（2026-12-03 的真实演练里 dev 把全部测试连同
# 起不了的 test_functional.py 运行了一遍，29 个用例逐个等到超时，一次会话多花了约 10 分钟）
QUICK_TEST_SECONDS = 120
QUICK_TEST = r'''"""会话里运行测试用的快速检查：只运行写明的、和这次改动相关的测试。全部测试由引擎在合并之后运行。"""
import os
import subprocess
import sys

OPTIONS = __OPTIONS__
EXCLUDES = __EXCLUDES__       # 这台机器上起不了的测试（不能绑定 unix 套接字）
SECONDS = __SECONDS__
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def where(arg):
    """目标里的文件部分，相对项目根目录。"""
    return os.path.relpath(os.path.join(os.getcwd(), arg.split("::")[0]), ROOT)


args = sys.argv[1:]
targets = [a for a in args if not a.startswith("-") and os.path.exists(os.path.join(os.getcwd(), a.split("::")[0]))]
if not targets:
    sys.exit("用法：quick_test.py <测试文件或用例>…（可以带 pytest 的选项）。只运行和这次改动相关的测试；"
             "全部测试由引擎在合并之后运行，没有通过会带着失败的原话退回")
ignored = [e.split("=", 1)[1] for e in EXCLUDES if e.startswith("--ignore=")]
stuck = [t for t in targets if where(t) in ignored]
if stuck:
    sys.exit("、".join(stuck) + " 在这台机器上起不了（不能绑定 unix 套接字），会一直卡到超时：不要运行它，也不用改它")
# 目标换成相对项目根目录的写法，在根目录运行：-o pythonpath=src 和排除的路径都相对根目录
rest = [where(a) + a[len(a.split("::")[0]):] if a in targets else a for a in args]
try:
    done = subprocess.run([sys.executable, "-m", "pytest", *OPTIONS, *EXCLUDES, *rest], cwd=ROOT, timeout=SECONDS)
except subprocess.TimeoutExpired:
    sys.exit(f"超过了快速检查的时限（{SECONDS} 秒），已停止。把范围缩小到这次改动涉及的测试文件或用例；"
             "全部测试由引擎在合并之后运行")
sys.exit(done.returncode)
'''


def quick_test_script(full: bool) -> str:
    excludes = [] if full else EXCLUDES.replace("--deselect ", "--deselect=").split()
    return (QUICK_TEST.replace("__OPTIONS__", repr(PYTEST.split()[2:])).replace("__EXCLUDES__", repr(excludes))
            .replace("__SECONDS__", str(QUICK_TEST_SECONDS)))


def ops_files(full: bool = False) -> dict[str, str]:
    return {f"{RELEASE_DIR}/common.sh": COMMON, f"{RELEASE_DIR}/deploy.sh": DEPLOY, f"{RELEASE_DIR}/rollback.sh": ROLLBACK,
            f"{RELEASE_DIR}/verify.sh": VERIFY, f"{RELEASE_DIR}/health.sh": HEALTH, f"{RELEASE_DIR}/serve.py": SERVE,
            f"{RELEASE_DIR}/probe.py": PROBE, "ops/live.json": json.dumps(LIVE_CONFIG, indent=2) + "\n",
            f"{CHECK_DIR}/mutate.py": base.MUTATE_SCRIPT, f"{CHECK_DIR}/check_deps.py": base.CHECK_DEPS_SCRIPT,
            f"{CHECK_DIR}/quick_test.py": quick_test_script(full)}


def claude_md(commands: dict[str, str]) -> str:
    return textwrap.dedent(f"""\
        # waitress（由 aipm 管理流程）

        - 生产级的纯 Python HTTP 服务器，源码在 `src/waitress/`，测试在 `tests/`（pytest，unittest 风格）。
        - 会话里运行测试只有一条命令：`{commands['quick']} <测试文件或用例>`，只运行和这次改动相关的（它带好了 pytest 的选项，
          有 {QUICK_TEST_SECONDS} 秒的时限）。直接调用 pytest 会被拦截。全部测试由引擎在合并之后运行，不用在会话里运行。
          tests/test_functional.py 和 test_server.py 的 TestUnixWSGIServer 在这台机器上起不了（不能绑定 unix 套接字），
          快速检查和引擎的全部测试都已经排除了它们：不要去改它们。
        - 新的配置项要加进 `src/waitress/adjustments.py` 的 `_params` 和类属性；`tests/test_task.py` 里的假对象（DummyAdj、DummyParser 等）
          要跟着带上新属性。
        - 线上服务和发布方式是项目级的，由人维护，agent 不能修改：`{RELEASE_DIR}/deploy.sh <变更 ID>` 发布被确认的提交，
          `{RELEASE_DIR}/verify.sh` 发布后检查，`{RELEASE_DIR}/rollback.sh <变更 ID>` 换回发布之前的版本。发布方案（deploy-plan.yaml）
          直接引用这三个脚本，写成 `sh {RELEASE_DIR}/deploy.sh <变更 ID>` 这样的形式；不要新写脚本，不填演练命令。
        - 这个项目由 aipm 管理流程。你的角色和任务在启动时给出，流程命令是 `aipm`。
        """)


# ---------- 线上服务：给演练脚本看线上是哪个版本、停掉它 ----------

def live_version(live: Path) -> str | None:
    path = live / "current"
    return path.read_text(encoding="utf-8").strip() if path.is_file() else None


def live_restored(sc, before: str) -> bool:
    """事故回滚之后线上是发布之前的版本（主干不动：这个项目的回滚只换线上的版本）。"""
    return live_version(sc.live) == before


def fix_is_live(sc, commit: str) -> bool:
    return live_version(sc.live) == commit


def probe(port: int, request_id: bool = False) -> tuple[bool, str]:
    headers = {"X-Request-Id": "drill"} if request_id else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/", headers=headers), timeout=3) as r:
            return r.status == 200, f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except OSError as e:
        return False, str(e)


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def stop_live(live: Path, port: int, wait: float = 5.0) -> list[str]:
    """停掉线上服务进程（演练结束时，不论成功、失败、被中断）。返回说明。"""
    notes = []
    pidfile = live / "server.pid"
    if pidfile.is_file():
        try:
            pid = int(pidfile.read_text().strip())
            os.kill(pid, 15)
            deadline = time.time() + wait
            while time.time() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, 9)
            notes.append(f"已停掉线上服务进程 {pid}")
        except (ValueError, ProcessLookupError):
            pass
        except PermissionError as e:
            notes.append(f"停不掉线上服务进程：{e}")
        pidfile.unlink(missing_ok=True)
    deadline = time.time() + wait
    while not port_free(port) and time.time() < deadline:
        time.sleep(0.1)
    notes.append(f"端口 {port}：" + ("已空出" if port_free(port) else "仍被占用"))
    return notes
