"""代码分支和主干的远端同步（审查报告 A4；规则见 docs/design/02-engine.md 第 21 节）。

引擎往远端推的只有三样：
  - 状态分支（state.py，原来就有）；
  - 变更分支 chg/<id>：人、CI、定时任务的每条命令结束时，本地比远端新就推；
  - 主干：只推被成功发布过的提交，只能快进（发布命令成功之后，以及之后每条命令重试没推上去的那一次）。
角色的分支 wt/<id>/<角色>、取消了的变更分支都只在本机。

绝不强推：推送不带 --force，引用规格不以 + 开头（_refspec 核对，tests/test_remote.py 扫描源码里每一处 push）。
远端拒绝时取回、重新判断：远端是本地的祖先就再推；本地是远端的祖先就让本地快进；两边分叉就停下交给人（暂停变更），
谁的提交都不动。判断不了（git 超时、出错）也不动，写明原因。

远端连不上（网络、平台、凭据）：所有远端操作都有超时（remote.timeout_seconds）、不等凭据输入（GIT_TERMINAL_PROMPT=0），
失败了照常用本地的继续，说明“没推上去”，下一条命令再试。同一条命令里一次连不上，之后的远端操作跳过，不在每一步都等一次超时。
健康探测、事故判定、回滚、事故记录都不经过这里的任何一步（第 21.5 节）。

没有配置 remote.name 时这里什么都不做，和以前完全一样。
"""
from __future__ import annotations

import subprocess

from . import repo
from .repo import Change, GitFailure, Project, git_run

PUSH_ATTEMPTS = 3
GATE = "远端"  # 暂停时写的“哪件事”
_down: set[str] = set()  # 这条命令里已经连不上的远端：之后的远端操作跳过
_unpushed: list[str] = []  # 这条命令里没推上去的（变更分支、主干）：命令结束时退出码加 4（第 25.6 节）


def settings(project: Project) -> dict:
    conf = project.config.get("remote") or {}
    try:
        timeout = max(1.0, float(conf.get("timeout_seconds") or 60))
    except (TypeError, ValueError):
        timeout = 60.0
    return {"name": str(conf.get("name") or "").strip(), "timeout": timeout}


def enabled(project: Project) -> bool:
    return bool(settings(project)["name"]) and project.uses_git


def reset() -> None:
    """一条命令开始：之前连不上的远端再试一次。"""
    _down.clear()
    _unpushed.clear()


def unpushed() -> list[str]:
    """这条命令最后一次推送时没推上去的（finish 重新推之前会清空，补推成功就不算）。"""
    return list(_unpushed)


def mark_down(name: str) -> None:
    _down.add(name)


def is_down(name: str) -> bool:
    return name in _down


def tracking(project: Project, branch: str) -> str:
    return f"refs/remotes/{settings(project)['name']}/{branch}"


def _refspec(src: str, dst: str) -> str:
    """推送用的引用规格。永远不带 +（强推）。"""
    spec = f"{src}:{dst}"
    if spec.startswith("+") or src.startswith("+"):
        raise ValueError(f"引擎不强推：{spec}")
    return spec


def _net(project: Project, *args: str, name: str | None = None) -> subprocess.CompletedProcess | str:
    """一次远端操作。超时、git 起不来时返回说明（字符串）：判定不了，不是任何一种回答。name：哪个远端（默认 remote.name）。"""
    name, limit = name or settings(project)["name"], settings(project)["timeout"]
    if is_down(name):
        return f"这条命令里 {name} 已经连不上，跳过"
    try:
        return git_run(project.root, *args, timeout=limit, retries=0)  # 远端的超时不重试：连不上时不多等一倍
    except GitFailure as e:
        mark_down(name)
        if e.kind == "timeout":  # 这里的超时是 remote.timeout_seconds，不是 git.timeout_seconds
            return f"git {args[0]} {name} 超过 {limit:g} 秒没有结束（aipm.yaml 的 remote.timeout_seconds）"
        return str(e)


def _push(project: Project, src: str, dst: str, *more: tuple[str, str], name: str | None = None,
          atomic: bool = False) -> subprocess.CompletedProcess | str:
    """引擎唯一的代码推送（和编号的占用）：不强推、不跑本机的 pre-push 钩子。more：再推几个引用（atomic 时要么都成、要么都不成）。"""
    target = name or settings(project)["name"]
    specs = [_refspec(src, dst), *(_refspec(a, b) for a, b in more)]
    return _net(project, "push", "-q", "--no-verify", *(["--atomic"] if atomic else []), target, *specs, name=target)


def _ref(project: Project, ref: str) -> str | None:
    return repo.git(project.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def _contains(project: Project, ancestor: str, descendant: str) -> bool:
    return repo.git(project.root, "merge-base", "--is-ancestor", ancestor, descendant) is not None


def relation(project: Project, mine: str | None, theirs: str | None) -> str:
    """本地和远端的关系：same、ahead（本地新）、behind（远端新）、diverged、remote_missing、local_missing。"""
    if theirs is None:
        return "remote_missing" if mine else "same"
    if mine is None:
        return "local_missing"
    if mine == theirs:
        return "same"
    if _contains(project, theirs, mine):
        return "ahead"
    if _contains(project, mine, theirs):
        return "behind"
    return "diverged"


# ---------- 取回 ----------

def fetch(project: Project) -> str | None:
    """取回远端的主干和全部变更分支（到 refs/remotes/<远端>/ 下，那是远端的镜像）。失败返回说明。"""
    name, base = settings(project)["name"], project.base
    if not enabled(project):
        return "没有配置 remote.name"
    specs = [f"+refs/heads/chg/*:refs/remotes/{name}/chg/*", f"+refs/heads/{base}:refs/remotes/{name}/{base}"]
    r = _net(project, "fetch", "-q", "--no-tags", name, *specs)
    if not isinstance(r, str) and r.returncode != 0 and "couldn't find remote ref" in r.stderr:
        r = _net(project, "fetch", "-q", "--no-tags", name, specs[0])  # 远端还没有主干（刚建的空仓库）
    if isinstance(r, str):
        return r
    if r.returncode != 0:
        mark_down(name)
        return (r.stderr or r.stdout).strip()[-300:] or f"退出码 {r.returncode}"
    return None


def start(project: Project) -> list[str]:
    """命令开始（人、CI、定时任务的命令；agent 会话不碰网络）：取回，让本地的主干和变更分支跟上远端。返回给人看的说明。"""
    if not enabled(project):
        return []
    # 不在这里 reset()：这条命令开始时已经清过（state.begin），状态分支刚才连不上的话这里就不再等一次超时
    name = settings(project)["name"]
    failed = fetch(project)
    if failed:
        return [f"提示：从 {name} 取回变更分支和主干失败，先用本地的继续（没有和别处同步）：{failed[-300:]}"]
    notes = []
    for step in (_follow_trunk, _follow_changes):
        try:
            notes += step(project)
        except GitFailure as e:  # 判定不了：什么都不动
            notes.append(f"提示：和 {name} 对比时 git 判定不了，什么都没有动：{e}")
    return notes


def _checked_out(project: Project, branch: str) -> str | None:
    """branch 检出在哪个工作区（git worktree list）。"""
    r = git_run(project.root, "worktree", "list", "--porcelain")
    path = None
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}":
            return path
    return None


def _fast_forward(project: Project, branch: str, mine: str, theirs: str) -> str | None:
    """让本地分支快进到 theirs。检出着它的工作区有未提交的改动时不动，返回原因。"""
    where = _checked_out(project, branch)
    if where:
        dirty = git_run(project.root, "-C", where, "status", "--porcelain", "--untracked-files=no").stdout.strip()
        if dirty:
            return f"{where} 里有没提交的改动"
        r = git_run(project.root, "-C", where, "merge", "-q", "--ff-only", theirs)
    else:
        r = git_run(project.root, "update-ref", f"refs/heads/{branch}", theirs, mine)
    return None if r.returncode == 0 else (r.stderr or r.stdout).strip()[-300:]


def _follow_trunk(project: Project) -> list[str]:
    """远端的主干比本地新（别处发布了）：本地主干快进。引擎判断“是否落后主干”“是否包含主干”都看本地的主干。"""
    base, name = project.base, settings(project)["name"]
    mine, theirs = _ref(project, f"refs/heads/{base}"), _ref(project, tracking(project, base))
    rel = relation(project, mine, theirs)
    if rel == "behind":
        why = _fast_forward(project, base, mine, theirs)
        return [f"主干 {base} 已从 {name} 快进到 {theirs[:10]}（别处发布过）"] if why is None else \
            [f"提示：{name} 上的主干 {base} 比本地新（{theirs[:10]}），本地没有快进：{why}。发布之前会核对被确认的提交包含远端的主干"]
    if rel == "diverged":
        return [f"提示：本地主干 {base}（{mine[:10]}）和 {name} 上的（{theirs[:10]}）分叉了，引擎不动任何一边，需要人处理"]
    return []


def _live(project: Project) -> list[Change]:
    return [c for c in (project.change(cid) for cid in project.change_ids()) if c.live]


def _follow_changes(project: Project) -> list[str]:
    """每个进行中的变更：远端的变更分支比本地新（别的机器推进过）就快进；两边都有对方没有的提交就停下交给人。
    这台机器上还没有它的工作区（换了机器、CI 的新检出）：从远端的分支建出来。"""
    from . import workspace  # 避免循环导入

    notes = []
    for change in _live(project):
        notes += _follow(project, change)
        workspace.ensure(change)
    return notes


def _follow(project: Project, change: Change) -> list[str]:
    branch, name = change.status["branch"], settings(project)["name"]
    mine, theirs = _ref(project, f"refs/heads/{branch}"), _ref(project, tracking(project, branch))
    rel = relation(project, mine, theirs)
    if rel == "behind":
        why = _fast_forward(project, branch, mine, theirs)
        if why is None:
            return [f"{change.id}：变更分支 {branch} 已从 {name} 快进到 {theirs[:10]}（别处推进过）"]
        return [_stop(project, change, f"{name} 上的 {branch}（{theirs[:10]}）比本地新，但本地没法快进：{why}。"
                                       "可能有两处同时在推进这个变更")]
    if rel == "diverged":
        return [_stop(project, change, f"本地的 {branch}（{mine[:10]}）和 {name} 上的（{theirs[:10]}）各有对方没有的提交："
                                       "两处同时推进了这个变更")]
    return []


def _stop(project: Project, change: Change, why: str) -> str:
    """停下交给人：谁的提交都不动。"""
    from . import handoff  # 避免循环导入

    branch, name = change.status["branch"], settings(project)["name"]
    if change.status["state"] == "blocked":
        return f"{change.id}：{why}。变更已经暂停着，没有再改"
    commands = [f"在 {change.workspace} 里看清两边：git log --oneline --graph {branch} {tracking(project, branch)}",
                f"决定保留哪些提交，在那里合并或变基后由人推送（git push {name} {branch}，不要强推别人的提交），"
                f"然后 aipm resume --change {change.id} --reason \"<怎么处理的>\""]
    handoff.pause(project, change.id, f"变更分支和远端合不上：{why}。引擎没有动任何一边", gate=GATE, quote=why, commands=commands)
    return f"{change.id}：{why}。已暂停，交给人"


# ---------- 推送 ----------

def finish(project: Project) -> list[str]:
    """命令结束（不论成败，agent 会话除外）：推送本地比远端新的变更分支，以及发布过、还没推上去的主干。返回说明。"""
    if not enabled(project):
        return []
    _unpushed.clear()  # 这里把该推的都再推一次：之前没推上去、这次推上去了的不算
    notes = []
    for step in (push_changes, push_trunk):
        try:
            notes += step(project)
        except GitFailure as e:
            notes.append(f"提示：推送之前 git 判定不了，没有推：{e}")
    return notes


def push_changes(project: Project) -> list[str]:
    notes = []
    for change in _live(project):
        notes += push_change(project, change)
    return notes


def push_change(project: Project, change: Change) -> list[str]:
    """把变更分支推到远端。本地比远端新才推；被拒绝时取回、重新判断。"""
    branch, name = change.status["branch"], settings(project)["name"]
    if not enabled(project):
        return []
    for _ in range(PUSH_ATTEMPTS):
        mine, theirs = _ref(project, f"refs/heads/{branch}"), _ref(project, tracking(project, branch))
        rel = relation(project, mine, theirs)
        if rel in ("same", "local_missing"):
            return []
        if rel == "behind":
            return _follow(project, change)
        if rel == "diverged":
            return [_stop(project, change, f"推送 {branch} 时发现 {name} 上有本地没有的提交（{theirs[:10]}），本地也有远端没有的（{mine[:10]}）")]
        r = _push(project, f"refs/heads/{branch}", f"refs/heads/{branch}")
        if isinstance(r, str):
            return [_not_pushed(change.id, branch, name, r)]
        if r.returncode == 0:
            git_run(project.root, "update-ref", tracking(project, branch), mine)
            return []
        failed = fetch(project)  # 被拒绝（别处先推了）：取回，重新判断
        if failed:
            return [_not_pushed(change.id, branch, name, (r.stderr or "").strip() + "；" + failed)]
    return [_not_pushed(change.id, branch, name, f"试了 {PUSH_ATTEMPTS} 次都被拒绝")]


def _not_pushed(cid: str | None, branch: str, name: str, why: str) -> str:
    _unpushed.append(branch)
    return (f"没推上去：{(cid + ' 的') if cid else ''}{branch} 没有推到 {name}（{why[-300:]}）。"
            "本地的提交还在，下一条人或 CI 的引擎命令会再推")


def _released(project: Project) -> list[str]:
    commits = []
    for cid in project.change_ids():
        for r in project.change(cid).status.get("releases") or []:
            if r.get("action") == "deploy" and r.get("ok") and r.get("commit") not in commits:
                commits.append(r["commit"])
    return commits


def push_trunk(project: Project) -> list[str]:
    """把主干推到远端：只推被成功发布过、本地主干包含、远端还没有的那个提交，只能快进。
    本地主干上没发布过的提交（人自己在主干上的提交）不推；回滚命令把本地主干退回去了的，被退掉的发布不推。"""
    if not enabled(project):
        return []
    base, name = project.base, settings(project)["name"]
    mine, theirs = _ref(project, f"refs/heads/{base}"), _ref(project, tracking(project, base))
    if mine is None or relation(project, mine, theirs) in ("same", "behind"):
        return []
    waiting = [c for c in _released(project) if _ref(project, c) and _contains(project, c, mine)
               and (theirs is None or not _contains(project, c, theirs))]
    if not waiting:
        return []
    # 都在本地主干上：最新的那个包含其余的（分不出时取最后发布的那个）
    target = next((c for c in waiting if all(_contains(project, o, c) for o in waiting)), waiting[-1])
    if theirs and not _contains(project, theirs, target):
        _unpushed.append(base)
        return [f"主干没推上去：{name} 上的主干 {base}（{theirs[:10]}）不在要推的发布 {target[:10]} 的历史里。"
                "引擎不强推，需要人决定（可能别处直接改了远端的主干）"]
    for _ in range(PUSH_ATTEMPTS):
        r = _push(project, target, f"refs/heads/{base}")
        if isinstance(r, str):
            return [_not_pushed(None, f"主干 {base}（发布过的 {target[:10]}）", name, r)]
        if r.returncode == 0:
            git_run(project.root, "update-ref", tracking(project, base), target)
            return [f"主干 {base} 已推到 {name}：{(theirs or '（远端没有）')[:10]} → {target[:10]}"]
        failed = fetch(project)
        if failed:
            return [_not_pushed(None, f"主干 {base}", name, (r.stderr or "").strip() + "；" + failed)]
        theirs = _ref(project, tracking(project, base))
        if theirs and _contains(project, target, theirs):
            return []  # 别处已经推了同一个（或更新的）发布
        if theirs and not _contains(project, theirs, target):
            _unpushed.append(base)
            return [f"主干没推上去：{name} 上的主干 {base} 在这期间前进到了 {theirs[:10]}，不在要推的发布 {target[:10]} 的历史里。"
                    "引擎不强推，需要人决定"]
    return [_not_pushed(None, f"主干 {base}", name, f"试了 {PUSH_ATTEMPTS} 次都被拒绝")]


def trunk_problem(project: Project, commit: str) -> str | None:
    """发布之前：被确认的提交要包含远端的主干（本地的主干没能快进时，别处发布的内容只在远端）。"""
    if not enabled(project):
        return None
    base = project.base
    theirs = _ref(project, tracking(project, base))
    if theirs is None or _contains(project, theirs, commit):
        return None
    return (f"被确认的提交 {commit[:8]} 不包含 {settings(project)['name']} 上的主干 {base}（{theirs[:8]}）：别处先发布了，"
            "照原样发布会把它们盖掉。这次确认作废，变更要跟上主干、重新过 deploy 闸门并重新确认")
