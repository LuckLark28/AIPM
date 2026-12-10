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

import hashlib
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
           "signal", "cr", "task", "hotfix", "review", "answer", "open-question", "suspend")
# 能批准一个阶段的人也能回答这个阶段的待定问题（批准之前必须答完，答案随批准一起定下来）；只回答、不批准的人单独给 open-question
IMPLIED_BY = {"open-question": "approve"}
# 桥接：把代码托管平台上人的批准、要求修改转成签名的审批记录（第 21 节）。只能明确写 bridge（或 bridge:<阶段>），
# all 不包含它；有它的那一项不能再有别的权限：桥接密钥只放在 CI 的专用作业里，它签的是“平台上谁同意了”，不是自己的决定
BRIDGE = "bridge"
BRIDGE_ENV = "AIPM_BRIDGE_KEY"
_verified: dict[tuple, str | None] = {}  # 同一份内容在一个进程里只核对一次


def conf(project: Project) -> dict:
    return project.setting("approvals") or {}


def enabled(project: Project) -> bool:
    """没有写 approvals 的旧配置也按启用处理：放开要明确写 signing: off。"""
    return str(conf(project).get("signing", "required")).strip().lower() not in ("off", "false", "no")


def approvers(project: Project) -> list[dict]:
    out = []
    for a in conf(project).get("approvers") or []:
        name, key = str((a or {}).get("name") or ""), str((a or {}).get("key") or "").split()
        if not NAME.match(name) or len(key) < 2:
            raise AipmError(f"aipm.yaml 的 approvals.approvers 里有一项写得不对：{a}。每项要有 name（字母、数字、. _ @ -）和 key（公钥，例如 ssh-ed25519 AAAA...）。")
        can = [str(c) for c in (a.get("can") or ["all"])]
        bridging = [c for c in can if c == BRIDGE or c.startswith(BRIDGE + ":")]
        if bridging and len(bridging) != len(can):
            raise AipmError(f"aipm.yaml 的 approvals.approvers 里 {name} 既有 bridge 又有别的权限：{can}。"
                            "桥接密钥只用来记下代码托管平台上人的批准，要单独登记一项（can: [bridge]），不能同时是审批人")
        forge = str(a.get("forge") or "").strip()
        if forge and bridging:
            raise AipmError(f"aipm.yaml 的 approvals.approvers 里 {name} 是桥接密钥，不能对应平台账号（forge: {forge}）")
        out.append({"name": name, "key": f"{key[0]} {key[1]}", "can": can, "forge": forge or None})
    return out


def may(project: Project, name: str, action: str, stage: str | None = None) -> bool:
    for a in approvers(project):
        if a["name"] != name:
            continue
        if action == BRIDGE:  # all 不包含桥接
            if BRIDGE in a["can"] or (stage and f"{BRIDGE}:{stage}" in a["can"]):
                return True
        elif "all" in a["can"] or action in a["can"] or (stage and f"{action}:{stage}" in a["can"]):
            return True
        elif action in IMPLIED_BY and (IMPLIED_BY[action] in a["can"] or (stage and f"{IMPLIED_BY[action]}:{stage}" in a["can"])):
            return True
    return False


def forge_account(project: Project, name: str) -> str | None:
    """审批人在代码托管平台上的账号（approvals.approvers 的 forge）。"""
    return next((a["forge"] for a in approvers(project) if a["name"] == name), None)


def approver_for(project: Project, account: str) -> str | None:
    """平台账号对应的审批人。一个账号对应了几个审批人时不认：认不出是谁。"""
    names = [a["name"] for a in approvers(project) if a["forge"] and a["forge"].lower() == str(account).lower()]
    return names[0] if len(names) == 1 else None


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
    r = subprocess.run([_keygen(), "-Y", "sign", "-q", "-f", key, "-n", NAMESPACE], input=data.encode(), capture_output=True, timeout=300,
                       close_fds=False)  # 完整路径、不逐个关闭文件描述符：用 posix_spawn 启动（repo.spawn_fast）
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


def preflight(project: Project, args, needs: list[tuple[str, str | None]]) -> str:
    """先建东西、后签名的人的操作（aipm new --draft、aipm candidate approve：签的是放进新变更之后的需求文档）在动手之前用：
    确认这把密钥登记过、是谁、能做 needs 里的每一件事（动作，阶段）。为了认出是谁，签一份不记录的内容（action 是 preflight），
    不写审计日志、不写流转记录；之后真正的那一次签名照常记下。核对不过就失败，什么都还没建。返回审批人的名字。"""
    by = getattr(args, "by", None)
    if not enabled(project):  # 未启用签名：名字是自己报的，之后那次 human() 照常警告
        who = by or _git_user() or os.environ.get("USER")
        if not who:
            raise AipmError("无法确定是谁，请用 --by 指定。")
        return who
    if not approvers(project):
        raise AipmError("aipm.yaml 的 approvals.approvers 里还没有登记任何审批人，只能由人执行的操作都做不了。"
                        "登记方法：每人一项 name、key（公钥，cat ~/.ssh/id_ed25519.pub）、can（能做的事，all 表示全部）。")
    data = canonical({"v": 1, "action": "preflight", "needs": [list(n) for n in needs], "at": now()})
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
    for action, stage in needs:
        if not may(project, who, action, stage):
            raise AipmError(f"{who} 没有被授权执行 {action}" + (f"（{stage} 阶段）" if stage else "")
                            + "。见 aipm.yaml 的 approvals.approvers 里他的 can。什么都没有建")
    return who


def bridge(project: Project, on_behalf: str, action: str, payload: dict, evidence: dict, stage: str) -> tuple[str, dict]:
    """用桥接密钥签一条“平台上的人同意了 / 要求修改”的记录（第 21 节）。返回（桥接密钥登记的名字，签名记录）。

    只在可信的地方运行（aipm forge sync：人的机器、CI 的专用作业）；角色会话在那之前就被拒绝了，环境里也没有桥接密钥。
    被签的内容：动作、变更、阶段、文档的哈希或提交、via: forge、代表谁（on_behalf）、平台上的依据（请求、评审人、评审、评审的提交）。"""
    from . import history  # 避免循环导入

    if not enabled(project):
        raise AipmError("aipm.yaml 的 approvals.signing 是 off：未启用签名时不认代码托管平台上的批准（没有能核对的凭据）。")
    key = os.environ.get(BRIDGE_ENV)
    if not key or not Path(key).expanduser().is_file():
        raise AipmError(f"没有桥接密钥：环境变量 {BRIDGE_ENV} 要指向一把登记过（can: [bridge]）的 SSH 私钥。"
                        "它只放在运行 aipm forge sync 的地方（人的机器、CI 的专用作业）")
    if not may(project, on_behalf, action, stage):
        raise AipmError(f"{on_behalf} 没有被授权执行 {action}（{stage} 阶段）")
    data = canonical({"v": 1, "action": action, **payload, "via": "forge", "on_behalf": on_behalf, "forge": evidence, "at": now()})
    signature = _sign(str(Path(key).expanduser()), data)
    names = [n for n in principals(project, signature) if may(project, n, BRIDGE, stage)]
    if not names:
        raise AipmError(f"{BRIDGE_ENV} 的密钥没有登记成桥接密钥（approvals.approvers 里 can: [bridge]），或不能用于 {stage} 阶段")
    who = names[0]
    why = check(project, data, signature, who)
    if why:
        raise AipmError(f"桥接签名核对不过：{why}")
    signed = {"payload": data, "signature": signature}
    append_line(project.state_root / "audit" / "human.jsonl",
                json.dumps({"by": who, "on_behalf": on_behalf, **signed}, ensure_ascii=False))
    history.bridged(project, on_behalf, who, action, payload, evidence, signed)
    return who, signed


def forge_problem(project: Project, change_id: str, record: dict, records: list[dict]) -> str | None:
    """一条从代码托管平台回流的审批记录（via: forge）能不能当真。通过返回 None。

    要求：桥接密钥的有效签名（登记过、can 里有 bridge）；被签的内容和记录一致（变更、阶段、决定、代表谁、平台上的依据）；
    代表的人现在仍是审批人、能做这件事；评审人的平台账号现在仍对应这个人、不是机器人；评审针对的提交就是记录里的文档版本
    （文档的哈希从那个提交里重新算）或被确认发布的提交；同一个评审只用于一次决定。"""
    from .repo import git_show  # 避免循环导入

    if not enabled(project):
        return "未启用签名时不认代码托管平台上的批准"
    signed, bridge_name, evidence = record.get("signed"), str(record.get("bridge") or ""), record.get("forge") or {}
    if not isinstance(signed, dict) or not signed.get("payload") or not signed.get("signature"):
        return "没有签名"
    if not bridge_name:
        return "没有写明是哪把桥接密钥签的"
    if not may(project, bridge_name, BRIDGE, record.get("stage")):
        return f"{bridge_name} 不是登记的桥接密钥（can: [bridge]），或不能用于 {record.get('stage')} 阶段"
    why = check(project, signed["payload"], signed["signature"], bridge_name)
    if why:
        return why
    try:
        payload = json.loads(signed["payload"])
    except ValueError:
        return "被签的内容不是合法的 JSON"
    action = "approve" if record["decision"] == "approved" else "reject" if record["decision"] == "rejected" else None
    if action is None or payload.get("action") != action:
        return f"签的是 {payload.get('action')}，记录是 {record['decision']}"
    expect = {"via": "forge", "change": change_id, "stage": record["stage"], "on_behalf": record.get("by"), "forge": evidence}
    for k, v in expect.items():
        if payload.get(k) != v:
            return f"被签的内容里 {k} 是 {payload.get(k)!r}，记录里是 {v!r}"
    who = str(record.get("by"))
    if not may(project, who, action, record["stage"]):
        return f"{who} 没有被授权执行 {action}（{record['stage']} 阶段）"
    reviewer = str(evidence.get("reviewer") or "")
    if not reviewer or approver_for(project, reviewer) != who:
        return f"平台账号 {reviewer or '（空）'} 现在不对应审批人 {who}（approvals.approvers 的 forge）"
    if reviewer.lower() in {b.lower() for b in bots(project)}:
        return f"{reviewer} 是机器人或引擎自己的账号（forge.bots），它的评审不算批准"
    commit = str(evidence.get("commit") or "")
    if not commit or not evidence.get("review") or not evidence.get("request"):
        return "缺少平台上的依据（请求、评审、评审针对的提交）"
    if record["artifact"] == "release":
        if record.get("commit") != commit or payload.get("commit") != commit:
            return f"评审针对的是 {commit[:10]}，记录确认发布的是 {str(record.get('commit'))[:10]}"
    else:
        if (payload.get("artifacts") or {}).get(record["artifact"]) != record["sha256"]:
            return f"签名里没有 {record['artifact']} 这个版本"
        try:
            content = git_show(project.root, commit, f"changes/{change_id}/{record['artifact']}")
        except AipmError as e:
            return f"读不出评审的提交里的 {record['artifact']}：{e}"
        if content is None:
            return f"评审的提交 {commit[:10]} 在这里找不到，或里面没有 {record['artifact']}"
        if hashlib.sha256(content).hexdigest() != record["sha256"]:
            return f"评审的提交 {commit[:10]} 里的 {record['artifact']} 不是记录里批准的版本"
    for other in records:  # 同一个评审只能用于一次决定（同一次决定的几份文档除外）
        if other is record or other.get("via") != "forge":
            continue
        if (other.get("forge") or {}).get("review") == evidence.get("review") and (
                other.get("stage"), other.get("decision"), other.get("at")) != (record["stage"], record["decision"], record["at"]):
            return f"平台上的评审 {evidence.get('review')} 已经用于另一次决定（{other.get('stage')} 阶段 {other.get('decision')}）"
    return None


def bots(project: Project) -> list[str]:
    """引擎、CI、机器人自己的平台账号：它们的评审永远不算（forge.bots）。"""
    return [str(b) for b in ((project.config.get("forge") or {}).get("bots") or [])]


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
    if payload.get("created_from") != record.get("created_from"):  # 建变更时一起批准的（第 28 节）：来源也在签名里
        return "签名里的需求文档来源（created_from）和记录不一致"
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
        if e.get("on_behalf") is not None:  # 桥接密钥代平台上的人签的（第 21 节）
            payload = json.loads(e["payload"])
            why = check(project, e["payload"], e["signature"], str(e.get("by")))
            if not why and not may(project, str(e.get("by")), BRIDGE, payload.get("stage")):
                why = f"{e.get('by')} 不是登记的桥接密钥"
            if not why and (payload.get("on_behalf") != e["on_behalf"] or not may(project, e["on_behalf"], action, payload.get("stage"))):
                why = f"代表的 {e['on_behalf']} 和被签的内容不符，或没有被授权执行 {action}"
        else:
            why = verify_record(project, {"by": e.get("by"), "signed": e}, action, {})
        if why:
            problems.append(f"第 {n} 条（{e.get('by')} {action}）：{why}")
    return problems
