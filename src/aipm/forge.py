"""合并请求和代码托管平台上的批准回流（审查报告 A4；规则见 docs/design/02-engine.md 第 21 节）。

信任根只有一个：审批记录要有登记过的密钥的有效签名（G3）。平台上的批准只是“人表达了同意”的另一个来源：
引擎在可信的地方（人的机器、CI 的专用作业）运行 aipm forge sync，读出评审、按下面的规则核对，再用一把登记过的
桥接密钥（approvals.approvers 里 can: [bridge] 的那一项，私钥在 AIPM_BRIDGE_KEY）签名记下，记录写明 via: forge 和依据
（请求的编号和地址、评审人的平台账号、评审的编号、评审针对的提交）。角色会话运行不了这个命令，环境里也没有平台的令牌和桥接密钥。

每个等人批准的阶段，引擎为变更分支开（或更新）一个请求，描述里放人要看的东西：要批准的提交、审批的原因、AI 做的假设、
待定问题、闸门在这个提交上的结果、怎么批准。之后读评审：

- 只认登记的审批人（approvals.approvers 的 forge 写着他的平台账号）、按阶段有权限（can）、不是机器人或引擎自己的账号
  （forge.bots、平台标成机器人的、请求的作者）、没有被撤销、针对的就是现在要批准的提交、在引擎为这个阶段开请求之后才提交的评审。
- 有人要求修改（而且他能驳回这个阶段）：记成一次驳回，评审写的内容带给这个阶段的角色。和批准同时出现时驳回为准。
- 批准：和人在本机 aipm approve 走同一段代码：先在这个提交上重新运行闸门，不通过就不记；通过了才记下签名的批准、推进阶段。
- 其余的评审（评论、旧提交上的、不是审批人的、机器人的、开请求之前的……）不算，每一条都写明为什么不算，记在 forge/<变更>.json
  和流转记录里，sync 的输出里也列出来：不悄悄丢掉。
- 发布已确认、还没执行（awaiting_release）时：审批人在平台上要求修改，等于撤回确认；用来确认发布的那条评审被撤销，确认作废。

平台的差异不在这里：开请求、更新请求、读评审各是 aipm.yaml 的一条命令（forge.open、forge.update、forge.reviews），
输入是 AIPM_FORGE_INPUT 指向的 JSON 文件，输出是标准输出里的一个 JSON（约定见第 21.3 节；示例写法在 templates/forge/ 下）。
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from . import docs, gates, history, proc, repo, remote, signing, workspace
from .repo import AipmError, Change, Project, now

COMMANDS = ("open", "update", "reviews")
STATES = ("approved", "changes_requested", "commented", "dismissed", "pending")
DOCS = ("intent.md", "spec.md", "tech-plan.md")


def settings(project: Project) -> dict:
    conf = project.config.get("forge") or {}
    try:
        timeout = max(1.0, float(conf.get("timeout_seconds") or 60))
    except (TypeError, ValueError):
        timeout = 60.0
    return {**{k: str(conf.get(k) or "").strip() for k in COMMANDS}, "timeout": timeout,
            "bots": [str(b) for b in conf.get("bots") or []], "secret_env": [str(e) for e in conf.get("secret_env") or []]}


def enabled(project: Project) -> bool:
    conf = settings(project)
    return all(conf[k] for k in COMMANDS)


def secret_env(project: Project) -> set[str]:
    """平台命令要的环境变量（令牌）：会话和检查命令一律拿不到，不管 agents.env、checks.env 怎么写。"""
    try:
        return set(settings(project)["secret_env"])
    except (OSError, AttributeError):
        return set()


# ---------- 平台命令 ----------

def _call(project: Project, kind: str, request: dict) -> dict:
    """运行一条平台命令。输入写进临时文件（AIPM_FORGE_INPUT），输出取标准输出里最后一个 JSON 对象。
    环境是完整的（平台的令牌在这里），但不带审批人的签名密钥和桥接密钥：平台命令用不到它们。"""
    conf = settings(project)
    with tempfile.TemporaryDirectory(prefix="aipm-forge-") as tmp:
        path = Path(tmp) / "input.json"
        path.write_text(json.dumps({"action": kind, **request}, ensure_ascii=False), encoding="utf-8")
        env = {k: v for k, v in repo.command_env(project, AIPM_FORGE_INPUT=str(path), AIPM_FORGE_ACTION=kind).items()
               if k not in (signing.BRIDGE_ENV, "AIPM_SIGNING_KEY")}
        try:
            r = proc.run(conf[kind], cwd=project.root, env=env, timeout=conf["timeout"])
        except subprocess.TimeoutExpired:
            raise AipmError(f"平台命令 forge.{kind} 超过 {conf['timeout']:g} 秒没有结束（forge.timeout_seconds）") from None
    if r.returncode != 0:
        tail = (r.stderr or r.stdout).strip()[-400:]
        raise AipmError(f"平台命令 forge.{kind} 失败（退出码 {r.returncode}）：{tail or '没有输出'}")
    for line in reversed([l for l in r.stdout.splitlines() if l.strip()] or [""]):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    try:
        data = json.loads(r.stdout)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    raise AipmError(f"平台命令 forge.{kind} 的输出里没有 JSON 对象：{r.stdout.strip()[-300:] or '（空）'}")


def _request_info(data: dict, kind: str) -> dict:
    if not str(data.get("id") or "").strip():
        raise AipmError(f"平台命令 forge.{kind} 的输出里没有 id：{json.dumps(data, ensure_ascii=False)[:300]}")
    return {"id": str(data["id"]), "url": str(data.get("url") or ""), "author": str(data.get("author") or "")}


def _reviews(project: Project, request: dict) -> dict:
    """读一个请求的状态和评审，核对格式。"""
    data = _call(project, "reviews", {"request": request["id"], "url": request.get("url")})
    state = str(data.get("state") or "").lower()
    if state not in ("open", "closed", "merged"):
        raise AipmError(f"forge.reviews 的输出里 state 是 {data.get('state')!r}，要是 open、closed、merged 之一")
    items = []
    for r in data.get("reviews") or []:
        if not isinstance(r, dict) or not str(r.get("id") or "").strip():
            raise AipmError(f"forge.reviews 的输出里有一条评审没有 id：{str(r)[:200]}")
        items.append({"id": str(r["id"]), "user": str(r.get("user") or ""), "bot": bool(r.get("bot")),
                      "state": str(r.get("state") or "").lower(), "commit": str(r.get("commit") or ""),
                      "body": str(r.get("body") or ""), "submitted_at": str(r.get("submitted_at") or "")})
    return {"state": state, "head": str(data.get("head") or ""), "author": str(data.get("author") or ""), "reviews": items}


# ---------- 每个变更在平台上的记录（状态分支的 forge/<变更>.json） ----------

def _path(project: Project, change_id: str) -> Path:
    return project.state_root / "forge" / f"{change_id}.json"


def load(project: Project, change_id: str) -> dict:
    path = _path(project, change_id)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def save(project: Project, change_id: str, record: dict) -> None:
    """唯一的写入途径。流转记录在这里产生（type: forge）：开请求、为哪个阶段和提交请人批准、每条评审怎么处理的。"""
    path = _path(project, change_id)
    before = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    if before == record:
        return
    commits = [x for x in ((record.get("asked") or {}).get("head"),) if x]
    history.save(project, path, json.dumps(record, ensure_ascii=False, indent=2),
                 history.object_events("forge", change_id, before, record, change=change_id, refs=history._refs(commits=commits)))


# ---------- 描述 ----------

def _section(change: Change, name: str, sid: str) -> str | None:
    """文档里一节的内容，按小节的标识认（G7，docs.py）。"""
    if name not in docs.DOC_NAMES:
        return None
    text = change.read(name)
    if not text:
        return None
    found = docs.parse(text, name).section(sid)
    return found.strip() if found and found.strip() else None


def describe(change: Change, head: str, results: list) -> tuple[str, str]:
    """请求的标题和描述：人要看的东西。"""
    s = change.status
    stage = s["stage"]
    title = f"[aipm] {change.id} {s['title']}：{stage} 阶段等人批准"
    lines = [f"## {change.id}《{s['title']}》：{stage} 阶段等人批准", "",
             f"- 要批准的提交：`{head}`（变更分支 `{s['branch']}`，通道 {s['lane']}）",
             *[f"- 需要审批的原因：{r}" for r in s.get("approval_reasons") or []]]
    for sid in ("assumptions", "open-questions"):
        parts = [(name, _section(change, name, sid)) for name in DOCS]
        parts = [(n, t) for n, t in parts if t]
        if parts:
            lines += ["", f"### {docs.display(change.project, 'intent.md', sid)}", ""]
            for name, text in parts:
                lines += [f"`{name}`：", "", text[:3000], ""]
    from . import isolation  # 避免循环导入
    unboxed = isolation.describe(change.project)  # 没有隔离时写明（第 26 节）：闸门的结果出自没有隔离的检查命令
    if unboxed:
        lines += ["", "### 没有隔离", "", *[f"- {x}" for x in unboxed],
                  "- 检查命令和会话执行的是 agent 写的代码，没有隔离时它们读得到私钥、状态分支的检出，写得到主检出的配置"]
    lines += ["", f"### 闸门（在 `{head[:10]}` 上）", ""]
    for r in results:
        mark = {"pass": "通过", "fail": "失败", "skip": "跳过"}[r.status]
        lines.append(f"- [{mark}] {r.id} {r.title}" + (f"：{'；'.join(r.messages)[:300]}" if r.status != "pass" and r.messages else ""))
    lines += ["", "### 怎么批准", "",
              f"- 批准（Approve）这个请求：只认登记的审批人、针对上面这个提交（`{head[:10]}`）的批准。之后分支上又有新提交，要重新批准",
              "- 要求修改（Request changes）：等于驳回，写下的内容带给这个阶段的角色",
              "- 只是评论不算任何决定。不要在平台上合并这个请求：发布由引擎执行，发布成功之后主干会包含这些提交",
              f"- 也可以在本机用自己的密钥签名：`aipm approve --change {change.id}` / `aipm reject --change {change.id} --reason ...`",
              "", "（这段描述由 aipm 生成，每个阶段更新一次）"]
    return title, "\n".join(lines)


# ---------- 同步一个变更 ----------

def sync_change(project: Project, change: Change, approve, reject, withdraw) -> dict:
    """approve(change, 审批人, 依据) / reject(change, 审批人, 依据, 理由) / withdraw(change, 原因)：由 cli 给，和本机的命令走同一段代码。
    返回 {"change", "notes", "decision", "error"}。"""
    out = {"change": change.id, "notes": [], "decision": None, "error": None}
    status = change.status
    rec = load(project, change.id)
    try:
        if status["state"] == "awaiting_approval":
            _awaiting(project, change, rec, out, approve, reject)
        elif status["state"] == "awaiting_release" and rec.get("request"):
            _released_pending(project, change, rec, out, reject, withdraw)
        elif rec.get("request"):
            _stray(project, change, rec, out)
    except AipmError as e:
        out["error"] = str(e)
        out["notes"].append(f"没做完：{e}")
    return out


def _awaiting(project: Project, change: Change, rec: dict, out: dict, approve, reject) -> None:
    status = change.status
    stage, branch = status["stage"], status["branch"]
    r = status.get("rereview") or {}
    if r.get("state") == "waiting":  # 已经在本机签名、等重新审查（03-workbench.md 9.4）：有了结论之前不处理平台上的评审
        out["notes"].append(f"{r.get('by')} 已经在 {r.get('signed_at')} 签名批准，在等重新审查：平台上的评审这次不处理")
        return
    head = workspace.head(change)
    dirty = git_dirty(change) or []
    if head is None or dirty:
        out["notes"].append(f"变更的工作区{'有没提交的改动' if dirty else '找不到'}，要批准的是哪个提交不确定，不开请求"
                            + (f"：{'、'.join(dirty[:5])}" if dirty else ""))
        return
    out["notes"] += remote.push_change(project, change)
    if remote._ref(project, remote.tracking(project, branch)) != head:
        out["notes"].append(f"{branch} 还没推到远端（远端不是 {head[:10]}），不开请求；推上去之后下一次同步再开")
        return
    asked = rec.get("asked") or {}
    if not rec.get("request") or (asked.get("stage"), asked.get("head"), asked.get("round")) != (stage, head, _round(status)):
        _ask(project, change, rec, out, head)
        return
    info = _reviews(project, rec["request"])
    if info["state"] != "open":
        out["notes"].append(f"请求 {rec['request']['id']} 在平台上是 {info['state']}：平台上的评审不算数。"
                            + ("不要在平台上合并：发布由引擎执行。" if info["state"] == "merged" else "")
                            + f"可以在平台上重新打开它，或在本机 aipm approve / aipm reject --change {change.id}")
        _mark(project, change.id, rec, info, out, lambda r: ("ignored", f"请求是 {info['state']}"))
        return
    if info["head"] and info["head"] != head:
        out["notes"].append(f"平台上的请求停在 {info['head'][:10]}，要批准的是 {head[:10]}：等平台更新之后下一次同步再看")
        return
    verdicts = {r["id"]: _classify(project, change, rec, info, r, head) for r in _new(rec, info)}
    stance: dict[str, dict] = {}
    for r in _new(rec, info):  # 每个审批人以他最后一条算数的评审为准
        kind, who, _ = verdicts[r["id"]]
        if kind in ("approve", "reject"):
            stance[who] = {**r, "kind": kind, "who": who}
    rejecting = [x for x in stance.values() if x["kind"] == "reject"]
    approving = [x for x in stance.values() if x["kind"] == "approve"]
    decided = {}
    if rejecting:  # 有人要求修改：驳回为准，和批准同时出现也一样
        x = rejecting[0]
        reason = x["body"].strip() or "（评审没有写内容）"
        ok, text = reject(change, x["who"], _evidence(rec, x, head), f"{x['who']} 在代码托管平台上要求修改：{reason}")
        decided[x["id"]] = ("rejected" if ok else "not_counted", text[:300])
        out["decision"] = "rejected" if ok else None
        out["notes"].append(text)
        for y in approving:
            decided.setdefault(y["id"], ("superseded", f"同时有 {x['who']} 要求修改，驳回为准"))
    elif approving:
        x = approving[0]
        ok, text = approve(change, x["who"], _evidence(rec, x, head))
        decided[x["id"]] = ("approved" if ok else "not_counted", text[:300])
        out["decision"] = "approved" if ok else None
        out["notes"].append(text)
    _mark(project, change.id, rec, info, out,
          lambda r: decided.get(r["id"]) or (("ignored", verdicts[r["id"]][2]) if verdicts[r["id"]][0] == "ignore"
                                            else ("superseded", "同一个审批人后来又提交了评审，以最后一条为准")))


def _ask(project: Project, change: Change, rec: dict, out: dict, head: str) -> None:
    """为这个阶段、这个提交请人批准：开请求，或更新已有的请求。之前的评审都不算这个阶段的（记下来，写明原因）。"""
    status = change.status
    results = gates.run(change, status["stage"])
    title, body = describe(change, head, results)
    base = {"change": change.id, "branch": status["branch"], "base": project.base, "head": head, "stage": status["stage"],
            "title": title, "body": body}
    if rec.get("request"):
        info = _reviews(project, rec["request"])
        _mark(project, change.id, rec, info, out, lambda r: ("ignored", "在引擎为这个阶段和提交请人批准之前提交的"))
        rec["request"] = {**rec["request"], **_request_info({**rec["request"], **_call(project, "update", {**base, "request": rec["request"]["id"]})}, "update")}
        seen = [r["id"] for r in info["reviews"]]
        verb = "更新了"
    else:
        rec["request"] = _request_info(_call(project, "open", base), "open")
        seen = []
        verb = "开了"
    rec["asked"] = {"stage": status["stage"], "head": head, "round": _round(status), "at": now(), "seen": seen}
    save(project, change.id, rec)
    out["notes"].append(f"{verb}请求 {rec['request']['id']}（{rec['request']['url'] or '没有地址'}）：{status['stage']} 阶段，"
                        f"要批准的提交 {head[:10]}。之后在平台上的批准或要求修改由下一次 aipm forge sync 记下")


def _round(status: dict) -> int:
    """第几次请人批准：每次批准、驳回、作废都会多一条审批记录。同一个阶段、同一个提交被驳回后再提交，也是新的一次，
    之前的评审不算这一次的。"""
    return len(status.get("approvals") or [])


def _new(rec: dict, info: dict) -> list[dict]:
    seen = set((rec.get("asked") or {}).get("seen") or []) | set((rec.get("processed") or {}).keys())
    return [r for r in info["reviews"] if r["id"] not in seen]


def _classify(project: Project, change: Change, rec: dict, info: dict, r: dict, head: str) -> tuple[str, str | None, str]:
    """一条评审算不算：("approve" | "reject" | "ignore", 审批人, 不算的原因)。"""
    stage = change.status["stage"]
    user = r["user"]
    bots = {b.lower() for b in signing.bots(project)}
    author = (info.get("author") or (rec.get("request") or {}).get("author") or "").lower()
    if r["bot"] or user.lower() in bots or (author and user.lower() == author):
        return "ignore", None, f"{user} 是机器人或引擎自己的账号（forge.bots、请求的作者），它的评审不算"
    who = signing.approver_for(project, user)
    if who is None:
        return "ignore", None, f"{user} 不是登记的审批人（approvals.approvers 的 forge 里没有这个账号，或对应了几个人）"
    if r["state"] in ("dismissed",):
        return "ignore", who, "评审被撤销了"
    if r["state"] not in ("approved", "changes_requested"):
        return "ignore", who, f"只是{'评论' if r['state'] == 'commented' else r['state'] or '没有状态的评审'}，不算任何决定"
    if r["commit"] != head:
        return "ignore", who, f"评审的是 {r['commit'][:10] or '（没写提交）'}，不是现在要批准的 {head[:10]}：之后又有新提交，要重新批准"
    action = "approve" if r["state"] == "approved" else "reject"
    if not signing.may(project, who, action, stage):
        return "ignore", who, f"{who} 没有被授权 {action}（{stage} 阶段，见 approvals.approvers 的 can）"
    return action, who, ""


def _evidence(rec: dict, r: dict, head: str) -> dict:
    return {"request": rec["request"]["id"], "url": rec["request"].get("url") or "", "reviewer": r["user"], "review": r["id"],
            "commit": head, "submitted_at": r.get("submitted_at") or ""}


def _mark(project: Project, change_id: str, rec: dict, info: dict, out: dict, verdict) -> None:
    """把还没处理过的评审记下怎么处理的（每一条都写明），并列进输出。"""
    processed = rec.setdefault("processed", {})
    changed = False
    for r in _new(rec, info):
        kind, why = verdict(r)
        processed[r["id"]] = {"user": r["user"], "state": r["state"], "commit": r["commit"][:40], "result": kind, "why": why[:300],
                              "stage": (rec.get("asked") or {}).get("stage"), "at": now()}
        out["notes"].append(f"评审 {r['id']}（{r['user']}，{r['state'] or '?'}）：" + {"approved": "记为批准", "rejected": "记为驳回",
                                                                                     "withdrawn": "撤回了发布确认"}.get(kind, "不算") + (f"。{why}" if why and kind not in ("approved", "rejected") else ""))
        changed = True
    if changed:
        save(project, change_id, rec)


def _released_pending(project: Project, change: Change, rec: dict, out: dict, reject, withdraw) -> None:
    """发布已确认、还没执行：审批人在平台上要求修改，等于撤回确认；确认所依据的评审被撤销，确认作废。"""
    from . import release  # 避免循环导入

    info = _reviews(project, rec["request"])
    conf = release.confirmation(change.status) or {}
    used = (conf.get("forge") or {}).get("review") if conf.get("via") == "forge" else None
    if used and any(r["id"] == used and r["state"] == "dismissed" for r in info["reviews"]):
        text = withdraw(change, f"确认这次发布所依据的平台评审 {used} 被撤销了")
        out["notes"].append(text)
        out["decision"] = "withdrawn"
        rec.setdefault("processed", {})[f"{used}:dismissed"] = {"result": "withdrawn", "why": "确认发布所依据的评审被撤销", "at": now()}
        save(project, change.id, rec)
        return
    head = conf.get("commit") or workspace.head(change) or ""
    decided = {}
    for r in _new(rec, info):
        kind, who, _ = _classify(project, change, rec, info, r, head)  # 要求修改要针对被确认发布的那个提交
        if kind == "reject" and not decided:
            ok, text = reject(change, who, _evidence(rec, r, head), f"{who} 在代码托管平台上要求修改，撤回发布确认：{r['body'].strip() or '（没有写内容）'}")
            decided[r["id"]] = "withdrawn" if ok else "not_counted"
            out["decision"] = "withdrawn" if ok else None
            out["notes"].append(text)
    _mark(project, change.id, rec, info, out,
          lambda r: (decided[r["id"]], "") if r["id"] in decided else ("ignored", "发布已经确认，等发布作业执行；只有审批人的要求修改（撤回确认）还算数"))


def _stray(project: Project, change: Change, rec: dict, out: dict) -> None:
    """变更现在不在等人批准：之后提交的评审不算，记下来，不悄悄丢掉。"""
    info = _reviews(project, rec["request"])
    state = change.status["state"]
    _mark(project, change.id, rec, info, out, lambda r: ("ignored", f"变更现在是 {change.status['stage']}/{state}，不在等人批准"))


def git_dirty(change: Change) -> list[str]:
    from . import develop  # 避免循环导入
    return develop.dirty_files(change)
