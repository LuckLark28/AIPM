#!/usr/bin/env python3
"""一个假的代码托管平台：请求和评审存成 $FAKE_FORGE_DIR/forge.json，实现 aipm.yaml 里 forge.open、forge.update、forge.reviews
约定的输入和输出（docs/design/02-engine.md 21.3）。测试和演练（run_drill.py --remote）用它代替真实的平台。

引擎这一侧（由 aipm forge sync 运行，输入在 $AIPM_FORGE_INPUT 指向的文件里）：
    fake_forge.py open      开请求，作者是 $FAKE_FORGE_ACCOUNT（默认 aipm-bot）
    fake_forge.py update    更新标题和描述
    fake_forge.py reviews   请求的状态、平台看到的分支最新提交（从 $FAKE_FORGE_REMOTE 这个裸仓库里读）、全部评审

人这一侧（测试和演练里扮演人）：
    fake_forge.py review <请求> --user alice --state approved|changes_requested|commented [--commit <提交>] [--body ...] [--bot]
    fake_forge.py dismiss <评审>        撤销一条评审（它的状态变成 dismissed）
    fake_forge.py close|merge <请求>    关掉、合并请求
    fake_forge.py show                  打印全部内容

$FAKE_FORGE_DOWN 存在时，引擎这一侧的命令一律失败（模拟平台挂了、令牌失效）。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path


def _dir() -> Path:
    path = Path(os.environ.get("FAKE_FORGE_DIR") or ".")
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _db(where: Path | None = None):
    root = where or _dir()
    with open(root / "forge.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / "forge.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"next": 1, "next_review": 101, "requests": {}}
        yield data
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _head(branch: str) -> str:
    remote = os.environ.get("FAKE_FORGE_REMOTE")
    if not remote:
        return ""
    r = subprocess.run(["git", "-C", remote, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], capture_output=True, text=True)
    return r.stdout.strip()


# ---------- 人这一侧（测试直接调用这几个函数） ----------

def review(where: Path, request: str, user: str, state: str, commit: str | None = None, body: str = "", bot: bool = False) -> str:
    with _db(where) as data:
        req = data["requests"][str(request)]
        rid = str(data["next_review"])
        data["next_review"] += 1
        req["reviews"].append({"id": rid, "user": user, "bot": bot, "state": state, "commit": commit or _head(req["branch"]),
                               "body": body, "submitted_at": f"2026-12-02T00:00:{len(req['reviews']):02d}Z"})
    return rid


def dismiss(where: Path, review_id: str) -> None:
    with _db(where) as data:
        for req in data["requests"].values():
            for r in req["reviews"]:
                if r["id"] == str(review_id):
                    r["state"] = "dismissed"
                    return
    raise SystemExit(f"没有评审 {review_id}")


def set_state(where: Path, request: str, state: str) -> None:
    with _db(where) as data:
        data["requests"][str(request)]["state"] = state


def requests(where: Path) -> dict:
    path = where / "forge.json"
    return json.loads(path.read_text(encoding="utf-8"))["requests"] if path.is_file() else {}


# ---------- 引擎这一侧 ----------

def _engine(action: str) -> int:
    if os.environ.get("FAKE_FORGE_DOWN"):
        print("假平台：连不上（FAKE_FORGE_DOWN）", file=sys.stderr)
        return 1
    request = json.loads(Path(os.environ["AIPM_FORGE_INPUT"]).read_text(encoding="utf-8"))
    if request.get("action") != action:
        print(f"输入里的 action 是 {request.get('action')}，命令是 {action}", file=sys.stderr)
        return 2
    with _db() as data:
        if action == "open":
            rid = str(data["next"])
            data["next"] += 1
            data["requests"][rid] = {"id": rid, "branch": request["branch"], "base": request["base"], "title": request["title"],
                                     "body": request["body"], "author": os.environ.get("FAKE_FORGE_ACCOUNT", "aipm-bot"),
                                     "state": "open", "reviews": [], "updates": 0}
            out = {"id": rid, "url": f"https://forge.invalid/requests/{rid}", "author": data["requests"][rid]["author"]}
        elif action == "update":
            req = data["requests"][str(request["request"])]
            req.update(title=request["title"], body=request["body"], updates=req["updates"] + 1)
            out = {"id": req["id"], "url": f"https://forge.invalid/requests/{req['id']}"}
        else:
            req = data["requests"][str(request["request"])]
            out = {"state": req["state"], "head": _head(req["branch"]), "author": req["author"], "reviews": req["reviews"]}
    print(json.dumps(out, ensure_ascii=False))
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in ("open", "update", "reviews") and len(sys.argv) == 2:
        return _engine(sys.argv[1])
    parser = argparse.ArgumentParser(description="假的代码托管平台（测试和演练用）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("review")
    s.add_argument("request")
    s.add_argument("--user", required=True)
    s.add_argument("--state", required=True, choices=["approved", "changes_requested", "commented"])
    s.add_argument("--commit")
    s.add_argument("--body", default="")
    s.add_argument("--bot", action="store_true")
    sub.add_parser("dismiss").add_argument("review")
    sub.add_parser("close").add_argument("request")
    sub.add_parser("merge").add_argument("request")
    sub.add_parser("show")
    args = parser.parse_args()
    where = _dir()
    if args.cmd == "review":
        print(review(where, args.request, args.user, args.state, args.commit, args.body, args.bot))
    elif args.cmd == "dismiss":
        dismiss(where, args.review)
    elif args.cmd in ("close", "merge"):
        set_state(where, args.request, {"close": "closed", "merge": "merged"}[args.cmd])
    else:
        print(json.dumps(requests(where), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
