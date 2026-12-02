"""人的动作要有 agent 拿不到的凭据：审批人用自己的 SSH 密钥签名，引擎事后可以重新核对。

- 审批人和他们能做的事登记在主检出的 aipm.yaml（approvals.approvers）里，agent 改不了那一份。
- 人执行只能由人做的动作（批准、驳回、发布、回滚、恢复、退回、取消……）时，引擎用 ssh-keygen -Y sign 对这次决定的内容签名，
  签名和被签的内容一起记下：审批记录在 status.yaml 的 approvals 里，所有人的动作在状态分支的 audit/human.jsonl 里。
- 之后每次过闸门（G3）、发布之前，引擎都重新核对审批记录的签名。核对不过的审批等于没有，而且闸门不通过：
  有人直接往状态文件里写了一条审批，它过不了闸门。
- 不依赖环境变量判断“是不是人”：没有角色的命令就是在以人的身份行事，人的身份只认签名。

签名成立的前提是审批人名单（主检出的 aipm.yaml）没被改、私钥拿不到；能以同一系统用户执行任意代码的进程两样都可能做到，见 15.5。
approvals.signing 设为 off 是明确的“未启用签名”模式：人的动作不签名，每次都在标准错误上警告。规则见 02-engine.md 第 15 节。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from .repo import AipmError, Project, append_line, now

NAMESPACE = "aipm"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]*$")  # 写进 allowed_signers 的名字：不能有空格、逗号、引号
ACTIONS = ("approve", "reject", "deploy", "rollback", "resume", "regress", "cancel", "lane", "outcome", "candidate",
           "signal", "cr", "task", "hotfix", "review")
_verified: dict[tuple, str | None] = {}  # 同一份内容在一个进程里只核对一次


def conf(project: Project) -> dict:
    return project.config.get("approvals") or {}


def enabled(project: Project) -> bool:
    """没有写 approvals 的旧配置也按启用处理：放开要明确写 signing: off。"""
    return str(conf(project).get("signing", "required")).strip().lower() not in ("off", "false", "no")


def approvers(project: Project) -> list[dict]:
    out = []
    for a in conf(project).get("approvers") or []:
        name, key = str((a or {}).get("name") or ""), str((a or {}).get("key") or "").split()
        if not NAME.match(name) or len(key) < 2:
            raise AipmError(f"aipm.yaml 的 approvals.approvers 里有一项写得不对：{a}。每项要有 name（字母、数字、. _ @ -）和 key（公钥，例如 ssh-ed25519 AAAA...）。")
        out.append({"name": name, "key": f"{key[0]} {key[1]}", "can": [str(c) for c in (a.get("can") or ["all"])]})
    return out


def may(project: Project, name: str, action: str, stage: str | None = None) -> bool:
    for a in approvers(project):
        if a["name"] == name and ("all" in a["can"] or action in a["can"] or (stage and f"{action}:{stage}" in a["can"])):
            return True
    return False


def _keygen() -> str:
    found = shutil.which("ssh-keygen")
    if not found:
        raise AipmError("找不到 ssh-keygen。审批签名用 OpenSSH 8.2 以上的 ssh-keygen -Y sign / verify。")
    return found


def _signers(project: Project) -> str:
    """allowed_signers 的内容，每次从主检出的 aipm.yaml 现写。同一把密钥登记了几个名字时写在同一行：find-principals 只报每行的第一个匹配。"""
    names: dict[str, list[str]] = {}
    for a in approvers(project):
        names.setdefault(a["key"], []).append(a["name"])
    return "".join(f'{",".join(n)} namespaces="{NAMESPACE}" {key}\n' for key, n in names.items())


def _keygen_run(args: list[str], files: dict[str, str], stdin: bytes | None = None) -> subprocess.CompletedProcess:
    """运行 ssh-keygen，审批人名单和签名经管道交给它（/dev/fd/N），不落在任何文件里：
    放在临时目录里的名单，别的进程换掉它，就能让自己的密钥被认作审批人。"""
    fds, threads = {}, []
    for name, text in files.items():
        r, w = os.pipe()
        fds[name] = r

        def feed(w=w, data=text.encode()):
            try:
                os.write(w, data)
            except OSError:
                pass
            finally:
                os.close(w)
        threads.append(threading.Thread(target=feed, daemon=True))
    argv = [_keygen(), *(a.format(**{k: f"/dev/fd/{v}" for k, v in fds.items()}) for a in args)]
    for th in threads:
        th.start()
    try:
        return subprocess.run(argv, input=stdin, capture_output=True, timeout=60, pass_fds=tuple(fds.values()))
    finally:
        for r in fds.values():
            os.close(r)
        for th in threads:
            th.join(timeout=5)


def canonical(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sign(key: str, data: str) -> str:
    r = subprocess.run([_keygen(), "-Y", "sign", "-q", "-f", key, "-n", NAMESPACE], input=data.encode(), capture_output=True, timeout=300)
    if r.returncode != 0 or b"BEGIN SSH SIGNATURE" not in r.stdout:
        raise AipmError(f"用 {key} 签名失败：{r.stderr.decode(errors='replace').strip() or '没有输出'}")
    return r.stdout.decode()


def principals(project: Project, signature: str) -> list[str]:
    r = _keygen_run(["-Y", "find-principals", "-s", "{sig}", "-f", "{signers}"], {"sig": signature, "signers": _signers(project)})
    return [p for line in r.stdout.decode().splitlines() for p in line.strip().split(",") if p] if r.returncode == 0 else []


def check(project: Project, data: str, signature: str, name: str) -> str | None:
    """核对 name 对 data 的签名。通过返回 None，否则返回原因。"""
    signers = _signers(project)
    key = (data, signature, name, signers)
    if key in _verified:
        return _verified[key]
    if not any(a["name"] == name for a in approvers(project)):
        why = f"{name} 不是 aipm.yaml 里登记的审批人"
    else:
        r = _keygen_run(["-Y", "verify", "-f", "{signers}", "-I", name, "-n", NAMESPACE, "-s", "{sig}"],
                        {"sig": signature, "signers": signers}, data.encode())
        why = None if r.returncode == 0 else f"签名和内容对不上，或不是 {name} 登记的密钥签的"
    _verified[key] = why
    return why


def _key_path(args) -> str:
    key = getattr(args, "key", None) or os.environ.get("AIPM_SIGNING_KEY")
    if not key:
        raise AipmError("这是只能由人执行的操作，要用你登记在 aipm.yaml（approvals.approvers）里的 SSH 密钥签名："
                        "加 --key <私钥文件，或在 ssh-agent 里的密钥对应的公钥文件>，或者设置环境变量 AIPM_SIGNING_KEY。")
    path = Path(key).expanduser()
    if not path.is_file():
        raise AipmError(f"签名用的密钥文件不存在：{path}")
    return str(path)


def warn_unsigned(what: str) -> None:
    print(f"警告：aipm.yaml 的 approvals.signing 是 off，“{what}”没有签名。任何能运行 aipm 的进程都能冒充人做这件事，"
          "审批记录事后也无法核对。接入真实项目前请登记审批人并启用签名（docs/design/02-engine.md 第 15 节）。", file=sys.stderr)


def human(project: Project, args, action: str, payload: dict, stage: str | None = None) -> tuple[str, dict | None]:
    """以人的身份执行 action 之前调用。返回（审批人的名字，签名记录）；未启用签名时签名记录是 None。

    payload 是这次决定的内容（变更、阶段、文档哈希或提交、决定、理由）。时间由这里加上。"""
    from . import history  # 避免循环导入

    by = getattr(args, "by", None)
    if not enabled(project):
        warn_unsigned(action)
        who = by or _git_user() or os.environ.get("USER")
        if not who:
            raise AipmError("无法确定是谁，请用 --by 指定。")
        history.human_acted(project, who, action, payload, None)
        return who, None
    if not approvers(project):
        raise AipmError("aipm.yaml 的 approvals.approvers 里还没有登记任何审批人，只能由人执行的操作都做不了。"
                        "登记方法：每人一项 name、key（公钥，cat ~/.ssh/id_ed25519.pub）、can（能做的事，all 表示全部）。"
                        "只是试用、确实不需要签名时，把 approvals.signing 设为 off。")
    data = canonical({"v": 1, "action": action, **payload, "at": now()})
    signature = _sign(_key_path(args), data)
    names = principals(project, signature)
    if not names:
        raise AipmError("签名用的密钥没有登记在 aipm.yaml 的 approvals.approvers 里。")
    if by and by not in names:
        raise AipmError(f"--by {by} 和签名的密钥不符：这把密钥登记的名字是 {'、'.join(names)}。审批人由签名的密钥确定，--by 只能从中选一个。")
    who = by or names[0]
    why = check(project, data, signature, who)
    if why:
        raise AipmError(f"签名核对不过：{why}")
    if not may(project, who, action, stage):
        raise AipmError(f"{who} 没有被授权执行 {action}" + (f"（{stage} 阶段）" if stage else "") + "。见 aipm.yaml 的 approvals.approvers 里他的 can。")
    signed = {"payload": data, "signature": signature}
    append_line(project.state_root / "audit" / "human.jsonl",
                json.dumps({"by": who, **signed}, ensure_ascii=False))
    # 流转记录里只记谁、做了什么、签名的摘要（对照 audit/human.jsonl 用），不重复存被签的内容和签名
    history.human_acted(project, who, action, payload, signed)
    return who, signed


def _git_user() -> str | None:
    from .repo import git
    return git(Path.cwd(), "config", "user.name")


def verify_record(project: Project, record: dict, action: str, expect: dict) -> str | None:
    """核对一条记录的签名：签名有效、签名人是记录里的 by、有权做这件事、被签的内容和记录一致。通过返回 None。"""
    if not enabled(project):
        return None
    signed = record.get("signed")
    if not isinstance(signed, dict) or not signed.get("payload") or not signed.get("signature"):
        return "没有签名"
    why = check(project, signed["payload"], signed["signature"], str(record.get("by")))
    if why:
        return why
    try:
        payload = json.loads(signed["payload"])
    except ValueError:
        return "被签的内容不是合法的 JSON"
    if payload.get("action") != action:
        return f"签的是 {payload.get('action')}，不是 {action}"
    for k, v in expect.items():
        if payload.get(k) != v:
            return f"被签的内容里 {k} 是 {payload.get(k)!r}，记录里是 {v!r}"
    if not may(project, str(record.get("by")), action, payload.get("stage")):
        return f"{record.get('by')} 没有被授权执行 {action}"
    return None


def approval_problem(project: Project, change_id: str, record: dict) -> str | None:
    """一条审批记录（status.yaml 的 approvals）的签名是否有效。引擎自己写的记录（via）不在这里核对。"""
    action = "approve" if record["decision"] == "approved" else "reject"
    why = verify_record(project, record, action, {"change": change_id, "stage": record["stage"]})
    if why:
        return why
    if not enabled(project):
        return None
    payload = json.loads(record["signed"]["payload"])
    if record["artifact"] == "release":
        return None if payload.get("commit") == record.get("commit") else "签名里的提交和记录不一致"
    if (payload.get("artifacts") or {}).get(record["artifact"]) != record["sha256"]:
        return f"签名里没有 {record['artifact']} 这个版本"
    return None


def audit(project: Project) -> list[str]:
    """重新核对人的动作日志里的每一条。返回问题。"""
    from .repo import read_jsonl
    problems = []
    for n, e in enumerate(read_jsonl(project.state_root / "audit" / "human.jsonl"), 1):
        try:
            action = json.loads(e["payload"])["action"]
        except (KeyError, ValueError, TypeError):
            problems.append(f"第 {n} 条：格式不对")
            continue
        why = verify_record(project, {"by": e.get("by"), "signed": e}, action, {})
        if why:
            problems.append(f"第 {n} 条（{e.get('by')} {action}）：{why}")
    return problems
