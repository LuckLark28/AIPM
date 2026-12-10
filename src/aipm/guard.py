"""agent 会话里 Bash 命令和读文件工具的判定（PreToolUse hook：aipm guard bash、aipm guard read）。写文件的判定在 permissions.py。

默认拒绝：解析不了的、判定不了的、不在放行清单里的一律拒绝，拒绝信息里说明能用什么。放行的只有：

- 引擎命令 aipm 里 agent 该用的子命令（AGENT_AIPM）；只允许人运行的那些在这里就拦掉。--change 只能是自己的变更。
- git 的一份有限的子命令，每个子命令一份参数白名单（GIT），只认写全的参数名。全局参数（-c、-C、--git-dir、--exec-path……）、别名、配置、钩子、推送拉取、
  动分支和 worktree 的都不行。版本：命令里出现的每个提交必须在这个角色自己分支的历史上（或是它已经合并进变更分支的提交）；
  唯一的例外是 diff、show 读变更分支上自己任务范围内的文件（引擎在退回说明里让 test 这样核对合并后的测试文件）。
  写工作区文件的（checkout -- 、restore、rm、mv）每个文件还要过写入守卫。
- 项目在 aipm.yaml 的 agents.bash 里给这个角色列出的命令（按词匹配前缀，例如 "python -m pytest"），和 cd、pwd、echo、true、false。
- 项目在 agents.quick_check 里写的“快速检查”测试命令（只给 dev、test、e2e）：同样按词匹配前缀，后面必须写明运行哪些测试。
  全部测试由引擎在合并之后运行（commands.test），不在会话里运行。
- 语法只认简单命令和 &&、||、;、|、换行；不认命令替换、反引号、变量展开、子 shell、花括号、后台运行、输入重定向和 here-doc、
  环境变量赋值、写文件的重定向（只能重定向到 /dev/null 或复制文件描述符）、未加引号的 ~ 和 zsh 的 =命令。
- 路径：命令里出现的路径（符号链接解开之后）必须在这个角色自己的工作区或系统临时目录里。主检出、别的工作区、.aipm/state/ 都不行。

这是命令执行之前的判定，不是操作系统级的沙箱：放行的程序自己做什么（例如测试命令执行 agent 写的测试代码），这里管不到。
挡得住什么、挡不住什么，以及需要更强的隔离时怎么配，见 docs/design/02-engine.md 第 14 节。
"""
from __future__ import annotations

import fnmatch
import glob as globlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import permissions, units
from .repo import AipmError, Project, git, spawn_fast

# agent 能用的引擎命令。没列出的（approve、reject、resume、suspend、regress、cancel、lane set、deploy run、rollback run、outcome set、
# candidate approve/reject、answer、open-question resolve、config set、config approver、config env、dispatch、onboard、new（含 new --draft）、draft new/discard、
# init、develop、eval run、health、monitor、verify、guard……）
# 只能由人或引擎运行
AGENT_AIPM = {
    ("status",), ("check",), ("submit",), ("stats",), ("task", "start"), ("task", "done"), ("test", "result"),
    ("cr", "new"), ("cr", "list"), ("cr", "show"), ("cr", "arbitrate"), ("cr", "resolve"), ("cr", "apply"),
    ("review", "show"), ("review", "request"), ("review", "comment"), ("review", "respond"), ("review", "resolve"),
    ("review", "reopen"), ("review", "done"), ("review", "verdict"),
    ("candidate", "brief"), ("candidate", "new"), ("candidate", "list"), ("candidate", "show"), ("candidate", "merge"),
    ("candidate", "draft"),  # 只有为这个候选启动的 planner（AIPM_CANDIDATE）：见 _aipm
    ("draft", "list"), ("draft", "show"), ("draft", "check"),  # 人的草稿：只读的这几个谁都能运行；new、discard 只能由人
    ("signal", "list"), ("signal", "dismiss"), ("signal", "report"), ("contract", "diff"), ("lane", "verify"),
    ("hotfix", "scope"), ("outcome", "show"), ("deploy", "ready"), ("escalate",), ("open-question", "list"),
    ("inbox",), ("metrics",), ("config", "get"),  # 只读的汇总（第 27 节）；config set、config approver、config env 只能由人运行
}
# 讨论的会话（AIPM_DISCUSSION，02-engine.md 第 30 节）能运行的：只读的这些。讨论不能改引擎的状态（提交阶段、任务、变更请求、审查、
# 上报……都不行），候选的讨论另外能交这条候选的文档（candidate draft，和起草它的 planner 一样核对）。aipm discuss 不在 AGENT_AIPM 里：
# 任何 agent 会话（包括讨论的会话）都不能开讨论
DISCUSSION_AIPM = {
    ("status",), ("check",), ("stats",), ("cr", "list"), ("cr", "show"), ("review", "show"), ("candidate", "list"),
    ("candidate", "show"), ("draft", "list"), ("draft", "show"), ("draft", "check"), ("signal", "list"), ("signal", "report"),
    ("contract", "diff"), ("outcome", "show"), ("open-question", "list"), ("inbox",), ("metrics",), ("config", "get"),
}


def discussion_allows(positional: list[str], candidate: str | None) -> bool:
    """讨论的会话能不能运行这条 aipm 命令（守卫和命令入口两处都用它）。"""
    head = tuple(positional[:2])
    if any(head[:len(k)] == k for k in DISCUSSION_AIPM):
        return True
    return bool(candidate) and positional[:3] == ["candidate", "draft", candidate]


# 只有审查的角色能运行的：给结论、结束一轮、确认意见解决没有。角色不能给自己的产出下审查结论（引擎这边 review.py 也核对）
REVIEWER_ONLY = {("review", "verdict"), ("review", "done"), ("review", "resolve"), ("review", "reopen")}
# 审查的角色不运行项目配置的程序（agents.bash）：那些程序执行被审的代码，被审的代码不该在审查者的会话里运行（第 22 节）
# 项目初始化的 surveyor 也一样：它提议的指令由引擎在干净副本里运行
NO_CONFIGURED_COMMANDS = {"reviewer", permissions.SURVEYOR}
# ---------- git：每个子命令一份参数白名单 ----------
# 参数的形态：flags 不带值；stuck 的值只能贴着写（--x=值、-x值），不会吃掉下一个词；value 必须带值，可以是下一个词。
# 值的类型：int 只能是数字，plain 不核对，rev 是提交（按版本规则核对），path 是工作区里的文件。
# 只认写全的参数名：git 接受无歧义的缩写（--exe 就是 --exec），清单之外的写法一律拒绝。
# 逐个确认过：不读别的引用（--all、--branches、引用日志……），不从标准输入或文件读提交和对象（--stdin、--batch、-f、
# --pathspec-from-file……），不写文件（--output、-O……），不调用外部程序（--exec、--ext-diff、--textconv、编辑器、分页器……）。
_DIFF_FLAGS = {"-p", "--patch", "-s", "--no-patch", "-u", "--raw", "--numstat", "--shortstat", "--summary", "--name-only",
               "--name-status", "--check", "-z", "--full-index", "--binary", "-R", "-a", "--text", "-b", "-w",
               "--ignore-space-change", "--ignore-all-space", "--ignore-space-at-eol", "--ignore-blank-lines", "--minimal",
               "--patience", "--histogram", "--no-color", "--no-renames", "-W", "--function-context", "--exit-code", "--quiet",
               "--no-ext-diff", "--no-textconv", "--no-prefix", "--compact-summary", "--pickaxe-all", "--pickaxe-regex"}
_DIFF_STUCK = {"--stat": "plain", "--dirstat": "plain", "--abbrev": "int", "-U": "int", "--unified": "int", "-M": "plain",
               "--find-renames": "plain", "-B": "plain", "--diff-filter": "plain", "--color": "plain", "--word-diff": "plain",
               "--color-words": "plain", "--relative": "plain", "--inter-hunk-context": "int", "-S": "plain", "-G": "plain"}
_LOG_FLAGS = _DIFF_FLAGS | {"--oneline", "--graph", "--reverse", "--first-parent", "--merges", "--no-merges", "--follow",
                           "--abbrev-commit", "--no-abbrev-commit", "--no-decorate", "--all-match", "--invert-grep", "-i",
                           "--regexp-ignore-case", "-E", "--extended-regexp", "-F", "--fixed-strings", "-m", "-c", "--cc",
                           "--left-right", "--topo-order", "--date-order", "--parents", "--full-diff", "--no-walk"}
_LOG_STUCK = _DIFF_STUCK | {"--max-count": "int", "--skip": "int", "--since": "plain", "--after": "plain", "--until": "plain",
                            "--before": "plain", "--author": "plain", "--committer": "plain", "--grep": "plain",
                            "--format": "plain", "--pretty": "plain", "--date": "plain", "--decorate": "plain"}
GIT = {
    "status": {"flags": {"-s", "--short", "-b", "--branch", "--long", "-v", "--verbose", "-z", "--renames", "--no-renames",
                         "--ahead-behind", "--no-ahead-behind"},
               "stuck": {"--porcelain": "plain", "-u": "plain", "--untracked-files": "plain", "--ignored": "plain"},
               "positional": "path"},
    "diff": {"flags": _DIFF_FLAGS | {"--cached", "--staged", "--merge-base"}, "stuck": _DIFF_STUCK, "positional": "maybe"},
    "log": {"flags": _LOG_FLAGS, "stuck": _LOG_STUCK, "value": {"-n": "int"}, "count": True, "positional": "maybe"},
    "show": {"flags": _LOG_FLAGS, "stuck": _LOG_STUCK, "value": {"-n": "int"}, "count": True, "positional": "maybe"},
    "rev-parse": {"flags": {"--verify", "--quiet", "-q", "--show-toplevel", "--show-prefix", "--show-cdup", "--git-dir",
                            "--absolute-git-dir", "--is-inside-work-tree"},
                  "stuck": {"--short": "int", "--abbrev-ref": "plain"}, "positional": "rev"},
    "ls-files": {"flags": {"-c", "--cached", "-d", "--deleted", "-m", "--modified", "-o", "--others", "--exclude-standard",
                           "-s", "--stage", "-u", "--unmerged", "-z", "--full-name", "--error-unmatch", "-t", "-v", "--directory",
                           "--no-empty-directory", "--eol", "--deduplicate"}, "positional": "path"},
    "ls-tree": {"flags": {"-d", "-r", "-t", "-l", "--long", "-z", "--name-only", "--name-status", "--full-name", "--full-tree"},
                "stuck": {"--abbrev": "int"}, "positional": "maybe"},
    "cat-file": {"flags": {"-t", "-s", "-p", "-e"}, "positional": "rev"},
    "blame": {"flags": {"-l", "-t", "-s", "-e", "-w", "-p", "--porcelain", "--line-porcelain", "-f", "--show-name", "-n",
                        "--show-number", "-c", "--root", "--show-stats"},
              "stuck": {"-M": "plain", "-C": "plain", "--abbrev": "int"}, "value": {"-L": "plain"}, "positional": "maybe"},
    "grep": {"flags": {"-i", "--ignore-case", "-I", "-w", "--word-regexp", "-v", "--invert-match", "-h", "-H", "--full-name",
                       "-E", "--extended-regexp", "-G", "--basic-regexp", "-F", "--fixed-strings", "-n", "--line-number",
                       "--column", "-l", "--files-with-matches", "-L", "--files-without-match", "-c", "--count", "--no-color",
                       "-z", "--null", "-o", "--only-matching", "-q", "--quiet", "--cached", "--untracked", "-a", "--text",
                       "-p", "--show-function", "-W", "--function-context", "--break", "--heading", "--all-match"},
             "stuck": {"--color": "plain", "--max-depth": "int"},
             "value": {"-e": "pattern", "-A": "int", "-B": "int", "-C": "int", "-m": "int", "--max-count": "int"},
             "count": True, "positional": "grep"},
    "merge-base": {"flags": {"--is-ancestor", "--octopus", "--independent"}, "positional": "rev"},
    "version": {"flags": set(), "positional": "none"},
    "add": {"flags": {"-A", "--all", "-u", "--update", "-v", "--verbose", "-f", "--force", "-n", "--dry-run", "-N",
                      "--intent-to-add", "--ignore-removal", "--no-ignore-removal", "--renormalize", "--ignore-errors", "--refresh"},
            "positional": "path"},
    "commit": {"flags": {"-a", "--all", "-q", "--quiet", "-v", "--verbose", "--amend", "--no-edit", "--allow-empty",
                         "--allow-empty-message", "-s", "--signoff", "--no-signoff", "--reset-author", "--short", "--porcelain",
                         "-z", "--dry-run", "-o", "--only", "-i", "--include"},
               "stuck": {"--untracked-files": "plain", "--cleanup": "plain", "--author": "plain", "--date": "plain",
                         "--trailer": "plain"},
               "value": {"-m": "plain", "--message": "plain", "-F": "path", "--file": "path"}, "positional": "path"},
    "rm": {"flags": {"--cached", "-f", "--force", "-r", "-q", "--quiet", "-n", "--dry-run", "--ignore-unmatch"}, "positional": "path"},
    "mv": {"flags": {"-f", "--force", "-k", "-n", "--dry-run", "-v", "--verbose"}, "positional": "path"},
    "restore": {"flags": {"-W", "--worktree", "-S", "--staged", "-q", "--quiet", "--ours", "--theirs", "-m", "--merge",
                          "--ignore-unmerged", "--overlay", "--no-overlay"},
                "value": {"-s": "rev", "--source": "rev"}, "positional": "path"},
    "checkout": {"flags": {"-q", "--quiet", "-f", "--force", "--ours", "--theirs"}, "positional": "rev"},
    "reset": {"flags": {"--soft", "--mixed", "--hard", "--keep", "--merge", "-q", "--quiet", "--no-refresh"}, "positional": "maybe"},
    "rebase": {"flags": {"--continue", "--abort", "--skip", "--quit", "-q", "--quiet", "-v", "--verbose", "--keep-empty",
                         "--no-keep-empty", "--no-autosquash", "--committer-date-is-author-date", "--ignore-date",
                         "--reset-author-date", "--signoff", "--no-ff", "-f", "--force-rebase", "--root", "--apply", "--merge"},
               "value": {"--onto": "rev"}, "positional": "rev"},
    "revert": {"flags": {"--no-edit", "-n", "--no-commit", "--continue", "--abort", "--skip", "--quit", "--signoff"},
               "value": {"-m": "int", "--mainline": "int"}, "positional": "rev"},
}
GIT_WRITE = {"add", "commit", "rm", "mv", "restore", "checkout", "reset", "rebase", "revert"}


ENDED = "这次讨论已经结束或过期了（02-engine.md 第 30 节），讨论的会话不能再做任何事。人要接着讨论就重新打开。"


class Refused(Exception):
    """命令判定为不放行。消息要告诉 agent 正确的做法。"""


@dataclass
class Who:
    project: Project
    role: str
    change_id: str | None
    task: str | None
    work_root: Path
    cwd: Path
    extra_roots: list[Path] = field(default_factory=list)
    unit: str | None = None  # develop 的会话属于哪个工作单元（AIPM_UNIT）；没有时按旧写法就是角色
    candidate: str | None = None  # 起草候选需求文档的 planner：哪个候选（AIPM_CANDIDATE，02-engine.md 第 28 节）
    draft: str | None = None      # 讨论人的草稿的 planner：哪份草稿（AIPM_DRAFT，第 30 节）
    # 讨论的会话（第 30 节）：None 不是讨论；True 讨论开着；False 讨论已经结束或过期（一律拒绝）
    discussion: bool | None = None

    def __post_init__(self) -> None:
        real = lambda p: Path(os.path.realpath(p))
        self.work_root, self.cwd = real(self.work_root), real(self.cwd)
        self.temp = [real(tempfile.gettempdir()), real("/tmp"), *(real(p) for p in self.extra_roots)]
        # 项目的地盘：主检出和各变更的工作区。工作区之外的这些地方不因为碰巧在临时目录下面就能读
        self.project_area = [real(self.project.root), real(self.project.worktrees_root)]
        # 在主检出里工作的角色（triager）：引擎的本机文件、状态和各变更的工作区都不算它的
        self.excluded = [x for x in (real(self.project.state_root), real(self.project.root / ".aipm"), real(self.project.worktrees_root))
                         if not _under(self.work_root, x)]
        # 起草候选需求文档的 planner 在主检出里只读（03-workbench.md 第 5 节）：能读主检出的代码和文档，读不到引擎的本机文件、
        # 状态、各变更的工作区、草稿和别的候选的起草目录；写和运行命令仍只在自己的起草目录里
        # 讨论草稿的 planner、项目初始化的 surveyor 一样：主检出只读，写和运行命令只在自己的目录里
        self.read_roots = [real(self.project.root)] if self.candidate or self.draft or self.role == permissions.SURVEYOR else []
        self.read_excluded = [real(self.project.root / ".aipm"), real(self.project.state_root), real(self.project.worktrees_root)]

    @property
    def read_only(self) -> bool:
        """develop、deploy 暂停时的讨论（第 30 节）：只读，不能提交、不能改文件，也不能运行项目配置的命令（判断不了它们写不写）。"""
        return permissions.read_only_discussion(self.project, self.change_id, self.discussion)

    def readable(self, path: Path) -> bool:
        if self.inside(path):
            return True
        p = Path(os.path.realpath(path))
        return any(_under(p, r) for r in self.read_roots) and not any(_under(p, x) for x in self.read_excluded)

    def inside(self, path: Path) -> bool:
        p = Path(os.path.realpath(path))
        if str(p) == "/dev/null":
            return True
        if any(_under(p, x) for x in self.excluded):
            return False
        if _under(p, self.work_root):
            return True
        if any(_under(p, x) for x in self.project_area):
            return False
        return any(_under(p, r) for r in self.temp)


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def outside_message(who: Who, raw: str) -> str:
    return (f"{raw} 在你的工作区 {who.work_root} 之外（符号链接按解开之后算）。你只能读写自己的工作区和系统临时目录；"
            "别的工作区、主检出、.aipm/state/ 都不行。引擎的状态用 aipm 命令查看（aipm status、aipm cr list、aipm review show……）")


# ---------- 切分命令 ----------

def split(command: str) -> list[list[tuple[str, bool]]]:
    """把命令切成简单命令。每个简单命令是一串词：(文本, 是否有未加引号的通配符)。认不了的写法直接拒绝。"""
    segments: list[list[tuple[str, bool]]] = []
    words: list[tuple[str, bool]] = []
    cur: list[str] = []
    state = {"word": False, "glob": False, "quoted": False}
    i, n = 0, len(command)

    def end_word() -> None:
        if state["word"]:
            words.append(("".join(cur), state["glob"]))
        cur.clear()
        state.update(word=False, glob=False, quoted=False)

    def end_segment(op: str) -> None:
        end_word()
        if not words:
            if op == ";":  # 空行、多余的分号
                return
            raise Refused(f"命令不完整：{op} 前面没有命令。")
        segments.append(list(words))
        words.clear()

    while i < n:
        ch = command[i]
        if ch == "'":
            j = command.find("'", i + 1)
            if j < 0:
                raise Refused("单引号没有配对。")
            cur.append(command[i + 1:j])
            state.update(word=True, quoted=True)
            i = j + 1
        elif ch == '"':
            j, buf = i + 1, []
            while True:
                if j >= n:
                    raise Refused("双引号没有配对。")
                c = command[j]
                if c == '"':
                    break
                if c in "$`":
                    raise Refused(f"双引号里的 {c} 会被 shell 展开（变量或命令替换），不允许。字面的内容请用单引号。")
                if c == "\\" and j + 1 < n and command[j + 1] in '"\\$`\n':
                    if command[j + 1] != "\n":
                        buf.append(command[j + 1])
                    j += 2
                    continue
                buf.append(c)
                j += 1
            cur.append("".join(buf))
            state.update(word=True, quoted=True)
            i = j + 1
        elif ch == "\\":
            if i + 1 >= n:
                raise Refused("命令以反斜杠结尾。")
            if command[i + 1] != "\n":
                cur.append(command[i + 1])
                state.update(word=True, quoted=True)
            i += 2
        elif ch in " \t":
            end_word()
            i += 1
        elif ch in "\n;":
            end_segment(";")
            i += 1
        elif command.startswith("&&", i) or command.startswith("||", i):
            end_segment(command[i:i + 2])
            i += 2
        elif command.startswith("&>", i):
            end_word()
            i = _redirect(command, i + 2)
        elif ch == "&":
            raise Refused("不允许后台运行（&）。需要长时间运行的命令，用 Bash 工具的后台运行参数。")
        elif ch == "|":
            if command.startswith("|&", i):
                raise Refused("不允许 |&。")
            end_segment("|")
            i += 1
        elif ch == ">":
            fd = "".join(cur)
            if state["word"] and not (fd.isdigit() and not state["quoted"]):
                end_word()
            else:
                cur.clear()
                state.update(word=False, glob=False, quoted=False)
            i = _redirect(command, i + 1)
        elif ch == "<":
            raise Refused("不允许输入重定向和 here-doc（<、<<、<(...)）。要读文件请用 Read 工具，或把文件路径作为参数传给命令。")
        elif ch in "$`":
            raise Refused("不允许命令替换和变量展开（$、反引号）。把值直接写进命令里。")
        elif ch in "(){}":
            raise Refused("不允许子 shell、命令分组和花括号展开（( ) { }）。拆成几条简单命令。")
        elif ch == "#" and not state["word"]:
            # shell 是否把它当注释取决于怎么运行（zsh 交互式默认不认），守卫不赌
            raise Refused("不允许注释（以 # 开头的词）。去掉注释再运行；需要字面的 # 请加引号。")
        elif ch == "~" and not state["word"]:
            raise Refused("不允许 ~（会展开成主目录）。用工作区里的相对路径。")
        elif ch == "=" and not state["word"]:
            raise Refused("不允许以 = 开头的词（zsh 会把 =命令 展开成程序的路径）。需要的话加上引号。")
        else:
            if ch in "*?[" :
                state["glob"] = True
            cur.append(ch)
            state["word"] = True
            i += 1
    end_segment(";")
    if not segments:
        raise Refused("空命令。")
    return segments


def _redirect(command: str, i: int) -> int:
    """> 之后：只认 >/dev/null、>>/dev/null、>&数字。返回读到哪里。"""
    n = len(command)
    if i < n and command[i] in ">|!":
        i += 1
    if i < n and command[i] == "&":
        # 只认 >&数字 和 >&-，而且后面紧跟分隔符或结尾：>&1x、>&-x 在 shell 里是把输出写进文件
        j = i + 1
        if j < n and command[j] == "-":
            j += 1
        else:
            while j < n and command[j].isdigit():
                j += 1
        if j == i + 1 or (j < n and command[j] not in " \t\n;&|"):
            raise Refused("认不出这个重定向。只认 >/dev/null、2>&1 这样复制文件描述符的写法；写文件用 Edit / Write 工具。")
        return j
    while i < n and command[i] in " \t":
        i += 1
    j = i
    while j < n and command[j] not in " \t\n;&|<>()":
        j += 1
    if command[i:j] != "/dev/null":
        raise Refused(f"不允许用重定向写文件（> {command[i:j] or '?'}）。写文件用 Edit / Write 工具，那边有写入守卫；"
                      "不想看输出可以重定向到 /dev/null。")
    return j


# ---------- 判定 ----------

def decide_bash(who: Who, command: str) -> str | None:
    """放行返回 None，否则返回拒绝的原因和正确的做法。"""
    if who.discussion is False:
        return ENDED
    try:
        bad = next((c for c in command if (ord(c) < 32 and c not in "\n\t") or ord(c) == 127), None)
        if bad is not None:
            raise Refused(f"命令里有控制字符（{bad!r}），不允许。")
        segments = split(command)
        cwds = [who.cwd]
        if not who.inside(who.cwd):
            raise Refused(f"当前目录 {who.cwd} 不在你的工作区里。先 cd {who.work_root}。")
        for words in segments:
            cwds = _segment(who, words, cwds)
    except Refused as e:
        return str(e)
    except (AipmError, OSError, subprocess.SubprocessError, ValueError) as e:
        return f"判定不了这条命令（{e}），按拒绝处理。"
    return None


def _allowed_text(who: Who) -> str:
    if who.role == permissions.SURVEYOR:
        return "你用不着 Bash：读主检出用 Read、Glob、Grep 工具，写 proposal.json 用 Write、Edit 工具，测试指令由引擎来运行"
    extra, quick = configured(who.project, who.role, who.unit), quick_check(who.project, who.role)
    return ("能运行的命令：aipm 里给 agent 用的子命令（aipm status、aipm check、aipm submit、aipm task、aipm cr、aipm review、"
            "aipm test result 等）；git 在自己工作区里的日常操作（status、diff、log、show、add、commit、restore、"
            "checkout <提交> -- <文件>、reset、rebase --onto、revert）；cd、pwd、echo" +
            (f"；项目为 {who.role} 配置的：{'、'.join(extra)}" if extra else "") +
            (f"；运行测试用 {quick} <要运行的测试文件或用例>（只运行和这次改动相关的，全部测试由引擎在合并之后运行）" if quick else "") +
            "。读文件用 Read、Glob、Grep 工具，写文件用 Edit、Write 工具。需要别的程序，请在任务说明里写明原因，由人在 aipm.yaml 的 agents.bash 里配置")


def configured(project: Project, role: str, unit: str | None = None) -> list[str]:
    """项目在 agents.bash 里给这个角色列出的（按角色，也就是单元的种类），加上给这个工作单元单独列出的（键 unit:<单元>），加上 all。"""
    if role in NO_CONFIGURED_COMMANDS:
        return []
    table = (project.config.get("agents") or {}).get("bash") or {}
    mine = table.get(f"unit:{unit}") if unit and unit != role else None
    return [str(x) for x in (table.get(role) or [])] + [str(x) for x in (mine or [])] + [str(x) for x in (table.get("all") or [])]


def quick_check(project: Project, role: str) -> str:
    """项目给会话运行测试用的“快速检查”命令（agents.quick_check），和引擎在合并之后运行的全量命令（commands.test）分开。
    只给做 develop 任务的角色（dev、test、e2e）；没配是空串。它后面必须写明要运行哪些测试：不带目标就是把全部测试运行一遍，
    那是引擎在合并之后做的事，项目大的时候一次要几十分钟，会话里不做。"""
    if role not in units.TASK_ROLES:
        return ""
    return " ".join(str((project.config.get("agents") or {}).get("quick_check") or "").split())


def _matches(argv: list[str], pattern: list[str]) -> bool:
    return len(argv) >= len(pattern) and all(fnmatch.fnmatchcase(a, p) for a, p in zip(argv, pattern))


def _expand(word: str, globby: bool, cwd: Path) -> list[str]:
    if not globby:
        return [word]
    found = sorted(globlib.glob(word, root_dir=str(cwd)))
    return found or [word]


def _segment(who: Who, words: list[tuple[str, bool]], cwds: list[Path]) -> list[Path]:
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0][0]):
        raise Refused(f"不允许在命令前设置环境变量（{words[0][0]}）。" + _allowed_text(who))
    if words[0][1]:
        raise Refused("程序名里不能有通配符。")
    prog = words[0][0]
    args = [w for word, g in words[1:] for w in _expand(word, g, cwds[-1])]
    for raw, g in words[1:]:  # 通配符本身的固定部分也要在工作区里
        if g:
            _paths(who, [raw.split("*")[0].split("?")[0].split("[")[0] or "."], cwds)
    if prog == "cd":
        if len(args) != 1 or args[0] == "-":
            raise Refused("cd 只接受一个目录参数。")
        if not (args[0].startswith(("/", "./", "../")) or args[0] in (".", "..")):
            # 不带 ./ 的相对路径会按 CDPATH 去别处找
            raise Refused(f"cd 的目录请写成绝对路径或以 ./ 开头（cd ./{args[0]}）。")
        target = Path(args[0])
        new = [Path(os.path.realpath(target if target.is_absolute() else c / target)) for c in cwds]
        for p in new:
            if not who.inside(p):
                raise Refused(outside_message(who, args[0]))
            if not p.is_dir():
                raise Refused(f"目录 {args[0]} 不存在。")
        return cwds + new  # 后面的路径对所有可能的当前目录都要成立：cd 失败时 shell 会停在原地
    if prog in ("pwd", "true", "false"):
        return cwds
    if prog == "echo":
        return cwds
    if prog == "aipm":
        _aipm(who, args)
        return cwds
    if prog == "git":
        _git(who, args, cwds)
        return cwds
    argv = [prog, *args]
    if who.read_only:  # 项目配置的命令（测试、构建……）会不会写文件判断不了：只读的讨论里一律不运行
        raise Refused(f"{prog}：这次讨论只读（02-engine.md 30.5），只能运行 aipm 的只读命令、git 的只读子命令（status、diff、log、show……）"
                      "和 cd、pwd、echo。项目配置的命令可能写文件，不运行。读文件用 Read、Glob、Grep 工具")
    # 配置里的通配符也会匹配 ../：匹配上的词和后面的参数一样要在工作区里
    in_workspace = lambda rest: _paths(who, [a for a in rest if not a.startswith("-")] + [a.split("=", 1)[1] for a in rest if "=" in a], cwds)
    quick = quick_check(who.project, who.role).split()
    if quick and _matches(argv, quick):
        # 快速检查命令先判定：agents.bash 里即使也列了同一条，不写明运行哪些测试照样不行
        if not [a for a in argv[len(quick):] if not a.startswith("-")]:
            raise Refused(f"{' '.join(quick)} 后面要写明运行哪些测试（文件、目录或用例），只运行和这次改动相关的。"
                          "全部测试由引擎在任务都完成、合并之后运行，没有通过会带着原话退回给你，不用在会话里运行。")
        in_workspace(argv[1:])
        return cwds
    for entry in configured(who.project, who.role, who.unit):
        if _matches(argv, entry.split()):
            in_workspace(argv[1:])
            return cwds
    hint = {"env": "不允许用 env 设置环境变量或间接运行程序。", "sh": "不允许 sh -c。", "bash": "不允许 bash -c 或运行脚本。",
            "zsh": "不允许 zsh -c。", "xargs": "不允许 xargs。", "find": "不允许 find（-exec 能运行任意程序）。用 Glob 工具找文件。",
            "cat": "读文件用 Read 工具。", "ls": "列目录用 Glob 工具。", "grep": "搜索用 Grep 工具。", "rg": "搜索用 Grep 工具。"}
    raise Refused(f"{prog} 不在 {who.role} 能运行的程序清单里。{hint.get(prog, '')}" + _allowed_text(who))


def _paths(who: Who, raws: list[str], cwds: list[Path]) -> None:
    for raw in raws:
        if raw in ("", "-"):
            continue
        for c in cwds:
            p = Path(raw) if os.path.isabs(raw) else c / raw
            if not who.inside(p):
                raise Refused(outside_message(who, raw))


# ---------- aipm ----------

def _aipm(who: Who, args: list[str]) -> None:
    if who.role == permissions.SURVEYOR:
        raise Refused("了解项目的会话不运行 aipm 命令，要人知道的事写进 proposal.json 的 notes。" + _allowed_text(who))
    positional = [a for a in args if not a.startswith("-")]
    head = tuple(positional[:2])
    if not any(head[:len(k)] == k for k in AGENT_AIPM):
        name = " ".join(head) or "（没有子命令）"
        raise Refused(f"aipm {name} 不是 agent 能运行的命令：审批、驳回、回答待定问题、恢复、退回、取消、指定通道、发布、回滚、评估成功标准、"
                      "批准或否决候选、调度这些只能由人执行（要用审批人的密钥签名）。需要人决定的事，写进你的产出或提审查意见、变更请求。"
                      + _allowed_text(who))
    if who.discussion is not None and not discussion_allows(positional, who.candidate):
        raise Refused(f"aipm {' '.join(head)}：讨论的会话只能运行只读的 aipm 命令（status、check、open-question list、candidate show、"
                      "draft show……）" + ("和 aipm candidate draft <这条候选>" if who.candidate else "") +
                      "。讨论不能改引擎的状态：提交阶段、任务、变更请求、审查、上报都不行；批准、驳回只能由人用签名的命令做")
    if head == ("candidate", "draft"):
        wanted = positional[2] if len(positional) > 2 else None
        if who.role != "planner" or not who.candidate or who.change_id:
            raise Refused("aipm candidate draft 只由引擎为一个候选启动的 planner 运行（起草这个候选的需求文档）。" + _allowed_text(who))
        if wanted != who.candidate:
            raise Refused(f"你在起草 {who.candidate} 的需求文档，只能交它的：aipm candidate draft {who.candidate} --lane <通道> --reason <理由>")
    if head in REVIEWER_ONLY and who.role != "reviewer":
        raise Refused(f"aipm {' '.join(head)} 只有审查的角色（reviewer）能运行：{who.role} 不能给审查下结论、结束审查或确认意见解决了没有，"
                      "更不能给自己的产出下结论。对审查意见有不同看法，用 aipm review respond 回应。")
    for i, a in enumerate(args):
        name = a.split("=", 1)[0]
        if name.startswith("--") and len(name) > 2 and "--change".startswith(name) and name != "--change":
            raise Refused(f"参数要写全（{name} → --change）。")
        value = a.split("=", 1)[1] if a.startswith("--change=") else (args[i + 1] if a == "--change" and i + 1 < len(args) else None)
        if value is not None and value != who.change_id:
            raise Refused(f"你在处理 {who.change_id or '项目级的事'}，不能对 {value} 运行 aipm 命令。去掉 --change。")


# ---------- git ----------

class _Git:
    def __init__(self, who: Who, cwd: Path):
        self.who, self.cwd = who, cwd
        self._tips: list[str] | None = None

    def run(self, *args: str) -> subprocess.CompletedProcess:
        argv, fast = spawn_fast(["git", "-C", str(self.cwd), *args])
        return subprocess.run(argv, capture_output=True, text=True, timeout=20, **fast)

    def commit(self, rev: str) -> str | None:
        r = self.run("rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}")
        return r.stdout.strip() if r.returncode == 0 else None

    def is_object(self, rev: str) -> bool:
        return self.run("rev-parse", "--verify", "--quiet", "--end-of-options", rev).returncode == 0

    def tips(self) -> list[str]:
        """这个角色自己的历史：工作区的 HEAD，和它上次合并进变更分支的提交（拿掉之后要能用 reset --hard 恢复）。"""
        if self._tips is None:
            self._tips = [x for x in [self.commit("HEAD")] if x]
            if self.who.change_id and self.who.role in permissions.TASK_ROLES:
                change = self.who.project.change(self.who.change_id)
                status = change.status
                key = self.who.unit or self.who.role
                if self.who.unit:  # 单元和会话的角色对不上（例如验证类的会话报了一个实现类单元的名字）：只认工作区自己的 HEAD
                    from . import units  # 避免循环导入
                    if units.session_unit(change.trace, self.who.role, self.who.unit) is None:
                        key = None
                merged = (status.get("merged") or {}).get(key) if key else None
                if merged:
                    self._tips.append(merged)
        return self._tips

    def own(self, sha: str) -> bool:
        return any(self.run("merge-base", "--is-ancestor", sha, tip).returncode == 0 for tip in self.tips())

    def on_change_branch(self, sha: str) -> bool:
        if not self.who.change_id:
            return False
        branch = self.who.project.change(self.who.change_id).status["branch"]
        return self.run("merge-base", "--is-ancestor", sha, f"refs/heads/{branch}").returncode == 0


def _scope(who: Who) -> list[str]:
    if not who.change_id or who.role not in permissions.TASK_ROLES:
        return []
    return permissions.task_scopes(who.project.change(who.change_id).trace or {}, who.role, unit=who.unit) or []


def _in_scope(who: Who, raw: str, base: Path) -> bool:
    """raw（相对 base）是不是这个角色任务范围内的文件。先把 .. 化掉：git 的路径参数会化掉它，只看字面会被 a/../../src 骗过。"""
    scope = _scope(who)
    rel = os.path.relpath(os.path.normpath(raw if os.path.isabs(raw) else base / raw), who.work_root)
    if rel == "." or rel.startswith(".."):
        return False
    return permissions.matches(rel, scope) or permissions.matches(rel + "/x", scope)


def _git(who: Who, args: list[str], cwds: list[Path]) -> None:
    if not (who.work_root / ".git").exists() or who.work_root == Path(os.path.realpath(who.project.root)):
        raise Refused(f"{who.work_root} 不是你自己的 git 工作区（主检出、仲裁材料目录），这里不能用 git。")
    while args and args[0] in ("--no-pager", "-P"):
        args = args[1:]
    if not args:
        raise Refused("git 后面要跟子命令。")
    sub, rest = args[0], args[1:]
    if sub.startswith("-"):
        if sub == "--version" and not rest:
            return
        raise Refused(f"不允许 git 的全局参数 {sub}（-c、-C、--git-dir、--work-tree、--exec-path 等能改配置、换仓库或执行任意程序）。"
                      "在你的工作区里直接运行 git <子命令>。")
    if sub == "branch":
        if rest != ["--show-current"]:
            raise Refused("git branch 只能用 --show-current。不能建、删、切换分支，也不能列出别的分支。")
        return
    if sub not in GIT:
        raise Refused(f"git {sub} 不在放行的清单里：不能改配置、动别的分支和工作区、推送、拉取、暂存（stash）、合并、动 worktree、"
                      "执行钩子或外部程序。" + _allowed_text(who))
    if sub in GIT_WRITE and who.read_only:
        raise Refused(f"git {sub}：这次讨论只读（02-engine.md 30.5），不能提交、改历史或改文件。只能用 git 的只读子命令（status、diff、log、show……）")
    if sub in GIT_WRITE and not ((who.project.config.get("roles") or {}).get(who.role) or {}).get("write"):
        # 不写文件的角色（reviewer、arbiter、triager）也不提交、不改历史：它们的结论走 aipm 命令
        raise Refused(f"{who.role} 不写文件，也不能用 git {sub}。你的结论用 aipm 命令提交（aipm review、aipm cr、aipm candidate）。")
    for c in cwds:
        _git_in(who, sub, rest, _Git(who, c))


def _unknown(sub: str, opt: str) -> Refused:
    spec = GIT[sub]
    known = sorted({*spec.get("flags", ()), *spec.get("stuck", ()), *spec.get("value", ())})
    return Refused(f"git {sub} 不认 {opt}。只认写全了的、清单里的参数（{' '.join(known) or '没有参数'}）；"
                   "读到别的引用、从标准输入或文件读提交、写文件、调用外部程序的参数都不放行。带值的参数写成 --参数=值。")


def _git_in(who: Who, sub: str, rest: list[str], g: _Git) -> None:
    spec = GIT[sub]
    flags, stuck, value = spec.get("flags", set()), spec.get("stuck", {}), spec.get("value", {})
    revs: list[str] = []
    paths: list[str] = []
    positional: list[str] = []
    state = {"i": 0, "pattern": False, "dashes": False}

    def take(kind: str, val: str | None, opt: str) -> None:
        if val is None:  # 值在下一个词里
            if state["i"] >= len(rest):
                raise Refused(f"git {sub} 的 {opt} 少了值。")
            val = rest[state["i"]]
            state["i"] += 1
        if kind == "int" and not re.fullmatch(r"\d+", val):
            raise Refused(f"git {sub} 的 {opt} 的值只能是数字，收到的是 {val}。")
        if kind == "rev":
            revs.append(val)
        elif kind == "path":
            paths.append(val)
        elif kind == "pattern":
            state["pattern"] = True

    while state["i"] < len(rest):
        a = rest[state["i"]]
        state["i"] += 1
        if state["dashes"]:
            paths.append(a)
        elif a == "--":
            state["dashes"] = True
        elif spec.get("count") and re.fullmatch(r"-\d+", a):
            continue
        elif a.startswith("--"):
            name, eq, val = a.partition("=")
            if name in flags and not eq:
                continue
            if name in stuck:
                if eq:
                    take(stuck[name], val, name)
                continue
            if name in value:
                take(value[name], val if eq else None, name)
                continue
            raise _unknown(sub, name)
        elif a.startswith("-") and len(a) > 1:
            for k, letter in enumerate(a[1:], 1):
                opt, remainder = "-" + letter, a[k + 1:]
                if opt in value:
                    take(value[opt], remainder or None, opt)
                    break
                if opt in stuck:
                    if remainder:
                        take(stuck[opt], remainder, opt)
                    break
                if opt not in flags:
                    raise _unknown(sub, opt)
        else:
            positional.append(a)
    kind = spec["positional"]
    if kind == "grep" and not state["pattern"] and positional:
        positional = positional[1:]  # git grep 的第一个参数是要搜的内容
    if kind == "none" and positional:
        raise Refused(f"git {sub} 不接受参数。")
    if kind == "path":
        paths += positional
    elif kind == "rev":
        revs += positional
    else:
        for tok in positional:
            (revs if _classify(g, sub, tok) == "rev" else paths).append(tok)
    if sub == "checkout" and (not state["dashes"] or len(revs) > 1):
        raise Refused("git checkout 只能用来从某个提交取回文件：git checkout <提交> -- <文件>（要写 --）。不能切换分支；"
                      "要回到某个提交，用 git reset --hard <你分支历史上的提交>。")
    if any(p.startswith(":") for p in paths):
        raise Refused("不允许 git 的 pathspec 魔法（以 : 开头的路径）。直接写文件路径。")
    _paths(who, paths, [g.cwd])
    foreign = [tok for tok in revs if _check_rev(g, sub, tok)]
    if foreign:
        # 唯一的例外：diff、show 读变更分支上自己任务范围内的文件
        # 路径参数相对当前目录；<提交>:<文件> 相对仓库根，以 ./ 或 ../ 开头时才相对当前目录
        listed = [(x, g.cwd) for x in paths] + [
            (f, g.cwd if f.startswith(("./", "../")) else who.work_root) for f in (x.split(":", 1)[1] for x in foreign if ":" in x)]
        if sub not in ("diff", "show") or not listed or not all(_in_scope(who, f, base) for f, base in listed) or \
                not all(g.on_change_branch(_base_commit(g, x)) for x in foreign):
            raise Refused(f"{'、'.join(foreign)} 不在你自己分支的历史上，读不了。你只能看自己的提交和它们的祖先"
                          + ("；变更分支上你任务范围内的文件可以用 git diff <变更分支> -- <文件> 或 git show <变更分支>:<文件> 对比"
                             if who.role in permissions.TASK_ROLES else "") + "。")
    if sub == "rebase" and len(revs) - len([a for a in rest if a == "--onto" or a.startswith("--onto=")]) > 1:
        raise Refused("git rebase 最多写一个提交（外加 --onto 的值）：第二个位置参数是要切换过去的分支，不能切换分支。")
    given = set(rest[:rest.index("--")] if "--" in rest else rest)  # “--” 之后的都是路径，叫 --cached 也不是参数
    writes = sub in ("checkout", "mv") or (sub == "rm" and "--cached" not in given) or \
        (sub == "restore" and (not ({"--staged", "-S"} & given) or bool({"--worktree", "-W"} & given)))
    if writes:
        if not paths:
            raise Refused(f"git {sub} 要写明具体的文件。")
        for raw in paths:
            d = permissions.decide(who.project, who.work_root, who.role, who.change_id, who.task,
                                   Path(raw) if os.path.isabs(raw) else g.cwd / raw, who.unit, who.candidate,
                                   draft=who.draft, discussion=who.discussion)
            if not d.allowed:
                raise Refused(f"git {sub} 会改写 {raw}：{d.reason}")


_SUFFIX = re.compile(r"\^!$|\^@$|\^-\d*$")  # rev-parse --verify 不认、log/show/diff 认的写法：X^!、X^@、X^-n，都只涉及 X 和它的父提交


def _rev_parts(tok: str) -> list[str]:
    """一个提交写法里的各个提交：范围的两端（空的一端是 HEAD）、<提交>:<文件> 的提交部分，去掉 ^ 前缀和上面那几种后缀。"""
    rev = tok.split(":", 1)[0]
    parts = re.split(r"\.\.\.?", rev) if ".." in rev else [rev]
    return [_SUFFIX.sub("", p.lstrip("^")) or "HEAD" for p in parts]


def _base_commit(g: _Git, tok: str) -> str:
    return g.commit(_rev_parts(tok)[0]) or ""


def _classify(g: _Git, sub: str, tok: str) -> str:
    """-- 之前的位置参数：能解析成提交就按提交核对；不是提交、但在工作区里真实存在的是路径；两样都不是就拒绝，不猜。"""
    if tok.startswith(":") or "@{" in tok or "^{/" in tok:
        return "rev"  # 交给 _check_rev 给出拒绝的原因
    if all(g.commit(p) for p in _rev_parts(tok)):
        return "rev"
    if os.path.lexists(tok if os.path.isabs(tok) else g.cwd / tok):
        return "path"
    raise Refused(f"git {sub} 认不出 {tok}：它既不是提交，也不是工作区里存在的路径。路径请写在 -- 后面；"
                  "它是某个参数的值的话，写成 --参数=值。")


def _check_rev(g: _Git, sub: str, tok: str) -> bool:
    """核对一个提交的写法。返回它是否有不在自己历史上的部分；认不了的直接拒绝。"""
    if not tok:
        raise Refused(f"git {sub} 的参数不完整。")
    if tok.startswith(":") or "@{" in tok or "^{/" in tok:
        raise Refused(f"不允许 {tok}：暂存区写法（:…）、引用日志（@{{...}}）和按提交信息搜索（:/、^{{/...}}）会读到别的东西。直接写提交号。")
    foreign = False
    for part in _rev_parts(tok):
        sha = g.commit(part)
        if sha is None:
            if g.is_object(part):
                raise Refused(f"{part} 不是一个提交。只能用提交（以及 <提交>:<文件>）。")
            raise Refused(f"认不出 {part}：它不是提交。")
        foreign = foreign or not g.own(sha)
    return foreign


# ---------- 读文件的工具 ----------

def decide_read(who: Who, tool: str, tool_input: dict) -> str | None:
    if who.discussion is False:
        return ENDED
    raws = [v for k in ("file_path", "notebook_path", "path") if (v := tool_input.get(k))]
    if tool in ("Glob", "Grep", "LS") and not tool_input.get("path"):
        raws.append(str(who.cwd))
    base = Path(tool_input.get("path") or who.cwd)
    for key in ("pattern", "glob"):
        pattern = tool_input.get(key)
        if tool == "Grep" and key == "pattern":
            continue  # Grep 的 pattern 是要搜的内容
        if isinstance(pattern, str) and pattern:
            fixed = re.split(r"[*?\[{]", pattern, 1)[0]
            raws.append(str(base / (fixed.rsplit("/", 1)[0] if "/" in fixed else "")) if not os.path.isabs(fixed) else fixed.rsplit("/", 1)[0] or "/")
    for raw in raws:
        p = Path(raw) if os.path.isabs(raw) else who.cwd / raw
        if not who.readable(p):
            return outside_message(who, raw)
    return None
