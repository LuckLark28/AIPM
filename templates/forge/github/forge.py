#!/usr/bin/env python3
"""aipm 的代码托管平台命令：GitHub 的写法（用 gh 命令行调用 GitHub 的 REST 接口）。

放到项目的 .github/aipm/forge.py（.github/** 对所有 agent 只读），aipm.yaml 里这样写：

    forge:
      open: "python3 .github/aipm/forge.py open"
      update: "python3 .github/aipm/forge.py update"
      reviews: "python3 .github/aipm/forge.py reviews"
      bots: ["github-actions[bot]"]
      secret_env: [GH_TOKEN]

约定（docs/design/02-engine.md 21.3）：输入是环境变量 AIPM_FORGE_INPUT 指向的 JSON 文件，输出是标准输出里的一个 JSON。
  open     输入 {branch, base, head, title, body, ...}            输出 {id, url, author}
  update   输入 {request, title, body, ...}                         输出 {id, url}
  reviews  输入 {request}                                           输出 {state, head, author, reviews: [{id, user, bot, state, commit, body, submitted_at}]}
仓库来自 GITHUB_REPOSITORY（Actions 里自带），令牌来自 GH_TOKEN（gh 自己读）。

这个文件没有在真实的 GitHub 仓库上运行过（写它的环境不能访问 GitHub），第一次用之前按 docs/design/remote.md 的步骤核对。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

STATES = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes_requested", "COMMENTED": "commented",
          "DISMISSED": "dismissed", "PENDING": "pending"}


def gh(*args: str, fields: dict | None = None) -> object:
    cmd = ["gh", "api", "-H", "Accept: application/vnd.github+json", *args]
    for k, v in (fields or {}).items():
        cmd += ["-f", f"{k}={v}"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise SystemExit(f"gh api {' '.join(args)} 失败：{(r.stderr or r.stdout).strip()[-400:]}")
    return json.loads(r.stdout) if r.stdout.strip() else None


def repo() -> str:
    name = os.environ.get("GITHUB_REPOSITORY")
    if name:
        return name
    r = subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        raise SystemExit("不知道是哪个仓库：设置 GITHUB_REPOSITORY=owner/name")
    return r.stdout.strip()


def pages(path: str) -> list:
    out, page = [], 1
    while True:
        sep = "&" if "?" in path else "?"
        items = gh(f"{path}{sep}per_page=100&page={page}") or []
        out += items
        if len(items) < 100:
            return out
        page += 1


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("AIPM_FORGE_ACTION", "")
    data = json.loads(open(os.environ["AIPM_FORGE_INPUT"], encoding="utf-8").read())
    name = repo()
    if action == "open":
        owner = name.split("/")[0]
        found = pages(f"repos/{name}/pulls?state=open&head={owner}:{data['branch']}")
        if found:  # 已经有一个开着的（上一次开了、引擎没记下）：用它，更新内容
            pr = gh("-X", "PATCH", f"repos/{name}/pulls/{found[0]['number']}", fields={"title": data["title"], "body": data["body"]})
        else:
            pr = gh("-X", "POST", f"repos/{name}/pulls",
                    fields={"head": data["branch"], "base": data["base"], "title": data["title"], "body": data["body"]})
        out = {"id": str(pr["number"]), "url": pr["html_url"], "author": pr["user"]["login"]}
    elif action == "update":
        pr = gh("-X", "PATCH", f"repos/{name}/pulls/{data['request']}", fields={"title": data["title"], "body": data["body"]})
        out = {"id": str(pr["number"]), "url": pr["html_url"]}
    elif action == "reviews":
        pr = gh(f"repos/{name}/pulls/{data['request']}")
        state = "merged" if pr.get("merged") else pr["state"]
        reviews = [{"id": str(r["id"]), "user": (r.get("user") or {}).get("login") or "", "bot": (r.get("user") or {}).get("type") == "Bot",
                    "state": STATES.get(r.get("state") or "", (r.get("state") or "").lower()), "commit": r.get("commit_id") or "",
                    "body": r.get("body") or "", "submitted_at": r.get("submitted_at") or ""}
                   for r in pages(f"repos/{name}/pulls/{data['request']}/reviews")]
        out = {"state": state, "head": pr["head"]["sha"], "author": pr["user"]["login"], "reviews": reviews}
    else:
        raise SystemExit(f"不认识的动作：{action}（open、update、reviews）")
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
