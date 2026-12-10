"""每个变更一个工作区：变更分支 chg/<id> 的 git worktree，在 <worktrees_dir>/<id>/change。

引擎对一个变更的一切判断都在它自己的工作区里做，主检出在哪个分支、有什么未提交的改动都和引擎无关。
这里管工作区的一生：从主干建出来、丢了找回来、主干前进后跟上主干、关闭或取消时清理。
发布和回滚的命令在一个临时的、停在被确认的提交上的工作区里执行（release_tree）。
规则见 docs/design/02-engine.md 第 13 节。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from . import repo
from .repo import AipmError, Change, Project, git, git_run

CATCH_UP_STAGES = ("plan", "design", "architect", "deploy")  # develop 期间不动基线，离开 develop 后再跟上


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    """退出码由调用方看；超时、git 起不来时抛 GitFailure（审查报告 H3、G6）。"""
    return git_run(cwd, *args, timeout=max(300.0, repo.GIT_TIMEOUT))


def _ref(project: Project, ref: str) -> str | None:
    return git(project.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")


def _contains(project: Project, ancestor: str, descendant: str) -> bool:
    """出错（不是“不是祖先”）时抛 GitFailure，不当成“不包含”。"""
    return git(project.root, "merge-base", "--is-ancestor", ancestor, descendant) is not None


# ---------- 建立和找回 ----------

def create(project: Project, change_id: str, start: str | None = None) -> Path:
    """从主干切出变更分支，检出成这个变更的工作区。主检出不动。

    start：从这个提交切出，而不是主干。只有事故的修复用它：回滚命令把主干退回了发布之前时，修复从出问题的提交开始（第 17 节）。"""
    base, branch = project.base, f"chg/{change_id}"
    if _ref(project, f"refs/heads/{base}") is None:
        raise AipmError(f"主干分支 {base} 不存在（或还没有任何提交），建不了变更的工作区。"
                        "先提交一次（git add -A && git commit），或在 aipm.yaml 的 base_branch 里写实际的主干")
    if start and _ref(project, start) is None:
        raise AipmError(f"找不到提交 {start}，建不了 {change_id} 的工作区")
    path = project.worktrees_root / change_id / "change"
    path.parent.mkdir(parents=True, exist_ok=True)
    r = _git(project.root, "worktree", "add", "-q", "-b", branch, str(path), start or f"refs/heads/{base}")
    if r.returncode != 0:
        raise AipmError(f"建立 {change_id} 的工作区失败：{r.stderr.strip()}\n"
                        f"  如果分支 {branch} 已经存在，说明这个编号被用过：用 git branch --list 'chg/*' 查看")
    return path


def ensure(change: Change) -> None:
    """进行中的变更的工作区不在了（.aipm/ 被删、换了一台机器）：从变更分支重新检出。分支也找不到时只提示。"""
    project, path = change.project, change.workspace
    if not project.uses_git or (path / ".git").exists():
        return
    branch = change.status["branch"]
    if _ref(project, f"refs/heads/{branch}") is None:
        found = git(project.root, "for-each-ref", "--format=%(refname)", f"refs/remotes/*/{branch}")
        start = (found or "").split()
        if not start or _git(project.root, "branch", branch, start[0]).returncode != 0:
            print(f"提示：{change.id} 的工作区 {path} 不在了，变更分支 {branch} 在本地和远端都找不到，没法重建。"
                  f"它的文档和代码只在建它的那台机器上：在那里推送 {branch}，或用 aipm cancel 取消这个变更", file=sys.stderr)
            return
    _git(project.root, "worktree", "prune")
    path.parent.mkdir(parents=True, exist_ok=True)
    r = _git(project.root, "worktree", "add", "-q", str(path), branch)
    if r.returncode != 0:
        print(f"提示：重建 {change.id} 的工作区失败：{r.stderr.strip()}。如果 {branch} 正检出在别处（git worktree list 能看到，"
              f"旧版本的做法是检出在主检出里），先在那里切回主干（git switch {project.base}），再运行一次带 --change {change.id} 的命令",
              file=sys.stderr)
    else:
        print(f"提示：{change.id} 的工作区不在了，已从分支 {branch} 重新检出到 {path}", file=sys.stderr)


def head(change: Change) -> str | None:
    return git(change.workspace, "rev-parse", "HEAD")


# ---------- 跟上主干 ----------

def behind(change: Change) -> bool:
    """主干上有变更分支还没有的提交。"""
    project = change.project
    if not project.uses_git or not (change.workspace / ".git").exists():
        return False
    trunk, tip = _ref(project, f"refs/heads/{project.base}"), head(change)
    return bool(trunk and tip) and not _contains(project, trunk, tip)


def follow_trunk(change: Change, status: dict) -> str | None:
    """起点（status.origin_commit）跟上合进变更分支的主干。返回给人看的说明；不用移时返回 None。

    变更分支和主干的分叉点（变更分支上合进来的最新的主干提交）不在起点里，说明起点之后又合进了主干：引擎跟上主干，
    或者人解决冲突时自己合并的。起点移到这个主干提交：“没有这次变更的代码”于是含主干新来的实现（别人的改动不算成这次变更的），
    又不含这次变更自己的实现（它还没发布，主干上没有）。起点只用来取实现代码、看改过哪些文件，不含这次变更的文档没有关系。
    主干已经有这次变更自己的提交（这个变更发布过、被回滚之后重新打开）时不移：那个分叉点上有这次变更自己的实现。
    “自己的提交”按变更分支自己这条线认（起点之后的 first-parent：合进来的主干提交是合并提交的第二个父提交，不在这条线上），
    不按“主干包含起点”认：直接从 develop 开始的通道，起点本身就是一个主干提交，主干当然包含它，那不说明变更发布过。
    读不出来时不移（宁可把改动之前的代码算窄，多核对，不能把这次变更的实现算进去）。"""
    origin = status.get("origin_commit")
    project = change.project
    if not origin or not project.uses_git or not (change.workspace / ".git").exists():
        return None
    trunk = _ref(project, f"refs/heads/{project.base}")
    fork = git(change.workspace, "merge-base", "HEAD", trunk) if trunk else None
    if not fork or fork == origin or _contains(project, fork, origin):
        return None  # 起点之后没有合进新的主干
    own = git(change.workspace, "rev-list", "--first-parent", f"{origin}..HEAD")
    theirs = git(change.workspace, "rev-list", f"{origin}..{fork}")
    if own is None or theirs is None or set(own.split()) & set(theirs.split()):
        return None
    status["origin_commit"] = fork
    return f"改动之前的代码的起点随合进来的主干移到 {fork[:10]}（原来是 {origin[:10]}）"


def catch_up(change: Change) -> str:
    """把主干合进变更的工作区。冲突时撤销这次合并，报告冲突的文件：这不是哪个角色能修的，交给人。"""
    project, ws = change.project, change.workspace
    trunk = _ref(project, f"refs/heads/{project.base}")
    r = _git(ws, *repo.ENGINE_COMMIT, "merge", "--no-verify", "--no-ff", "--no-edit", "-m",
             f"aipm: {change.id} 跟上主干 {project.base}（{trunk[:10]}）", trunk)
    if r.returncode == 0:
        return f"已把主干 {project.base}（{trunk[:10]}）合进 {change.status['branch']}"
    conflicts = _git(ws, "diff", "--name-only", "--diff-filter=U").stdout.split()
    _git(ws, "merge", "--abort")
    what = f"这些文件冲突：{'、'.join(conflicts)}" if conflicts else (r.stderr or r.stdout).strip()[-400:]
    raise AipmError(f"把主干 {project.base}（{trunk[:10]}）合进 {change.status['branch']} 时{what}。已撤销这次合并。"
                    f"在变更的工作区里 git merge {project.base}，解决冲突并提交，然后 aipm resume --change {change.id}（工作区：{ws}）")


# ---------- 发布用的临时工作区 ----------

@contextmanager
def release_tree(change: Change, commit: str):
    """停在被确认的提交上的临时工作区。发布和回滚命令在这里执行，用的是被确认的那一版脚本，不管变更的工作区和主检出里有什么。"""
    project = change.project
    path = project.worktrees_root / change.id / "release"
    _git(project.root, "worktree", "remove", "--force", str(path))
    _git(project.root, "worktree", "prune")
    shutil.rmtree(path, ignore_errors=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    r = _git(project.root, "worktree", "add", "-q", "--detach", str(path), commit)
    if r.returncode != 0:
        raise AipmError(f"检出被确认的提交 {commit[:10]} 失败：{r.stderr.strip()}")
    try:
        yield path
    finally:
        try:
            _git(project.root, "worktree", "remove", "--force", str(path))
        except repo.GitFailure:
            pass  # 清理不掉不能改变命令的结果（发布、回滚已经执行过了）：下次用之前会再清一遍
        shutil.rmtree(path, ignore_errors=True)
        _rmdir(path.parent)


def _rmdir(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


# ---------- 清理 ----------

def close(change: Change) -> list[str]:
    """变更完成或取消后：删掉它的各个工作区和 wt/<id>/* 分支。返回给人看的说明。

    完成的变更要等变更分支进了主干（发布之后）才清理，那之前它的文档只在变更分支上。
    变更分支进了主干就删掉；没进的（取消的）保留，那是这个变更做过的事的唯一记录。"""
    project, status = change.project, change.status
    if not project.uses_git or change.live:
        return []
    base, branch = project.base, status["branch"]
    tip, trunk = _ref(project, f"refs/heads/{branch}"), _ref(project, f"refs/heads/{project.base}")
    merged = bool(tip and trunk) and _contains(project, tip, trunk)
    if status["state"] == "done" and tip and not merged:
        return [f"{change.id} 已完成，但变更分支 {branch} 还没有进主干 {base}：工作区保留，发布进了主干之后再清理"]
    folder = project.worktrees_root / change.id
    listed = _git(project.root, "for-each-ref", "--format=%(refname:lstrip=2) %(objectname)", f"refs/heads/wt/{change.id}/").stdout.split("\n")
    if not folder.exists() and not any(listed) and not (merged and tip):
        return []  # 已经清理过
    cancelled, notes = status["state"] == "cancelled", []
    for wt in sorted(p for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []:
        dirty = _git(wt, "status", "--porcelain").stdout.splitlines() if (wt / ".git").exists() else []
        if dirty and cancelled:
            shown = "、".join(line[3:] for line in dirty[:5]) + (f" 等 {len(dirty)} 项" if len(dirty) > 5 else "")
            notes.append(f"{wt.name} 的工作区里没提交的改动已随工作区删除：{shown}")
        _git(project.root, "worktree", "remove", "--force", str(wt))
    shutil.rmtree(folder, ignore_errors=True)
    shutil.rmtree(project.root / ".aipm" / "arbitration" / change.id, ignore_errors=True)
    _git(project.root, "worktree", "prune")
    for line in filter(None, listed):
        name, sha = line.split()
        if cancelled and tip and not _contains(project, sha, tip):
            notes.append(f"{name} 上有没合并进变更分支的提交，已随分支删除，最后一个是 {sha[:10]}。"
                         f"需要捡回来：git branch <新名字> {sha[:10]}（git 默认至少保留两周）")
        _git(project.root, "branch", "-D", name)
    if merged:
        _git(project.root, "branch", "-D", branch)
        notes.append(f"变更分支 {branch} 上的提交都已在主干 {base} 上，分支已删除")
        if cancelled and any(r["action"] == "deploy" and r["ok"] for r in status.get("releases") or []):
            notes.append(f"这些内容已经发布进了主干，取消不会撤下它们。要撤下：aipm rollback run --change {change.id} --reason ...，或新开一个变更")
    elif tip:
        ahead = git(project.root, "rev-list", "--count", f"{trunk}..{tip}") if trunk else "?"
        notes.append(f"变更分支 {branch} 保留：上面有 {ahead} 个不在主干上的提交（写好的文档、合并进来的角色产出）。"
                     f"确认不要了就 git branch -D {branch}；要用其中的内容，在新变更的工作区里 git checkout {branch} -- <文件>")
        live = _live_release(status)
        if live:
            notes.append(f"线上仍是这个变更发布的版本 {live[:10]}，取消不会撤下它。要撤下：aipm rollback run --change {change.id} --reason ...")
    return [f"已清理 {change.id} 的工作区和角色分支", *notes]


def _live_release(status: dict) -> str | None:
    """这个变更最后一次成功发布、之后没有被回滚的提交。"""
    live = None
    for r in status.get("releases") or []:
        if r["action"] == "deploy":
            live = r["commit"] if r["ok"] else None
        elif (r["action"] == "verify" and not r["ok"]) or (r["action"] == "rollback" and r["ok"]):
            live = None
    return live


def sweep(project: Project) -> list[str]:
    """清理所有已经可以清理的关闭了的变更：完成后发布进了主干的、取消了还没清理的。"""
    if not project.uses_git:
        return []
    notes = []
    for cid in project.change_ids():
        change = project.change(cid)
        if not change.live and (project.worktrees_root / cid).exists():
            found = close(change)
            if found and found[0].startswith("已清理"):
                notes += found
    return notes
