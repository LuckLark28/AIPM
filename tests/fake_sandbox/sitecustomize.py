"""测试用的假沙箱（只在测试里用）：这个环境本身就在系统沙箱里，套不了 sandbox-exec，也没有 bwrap。

tests/test_isolation.py 的假运行器把命令包成 `env AIPM_FAKE_SANDBOX=<规则> PYTHONPATH=<这个目录> sh -c <命令>`。
之后启动的每个 Python 进程都会先加载这里，用审计钩子（sys.addaudithook）按引擎生成的规则拦住读、写、连网络：
规则的语义和沙箱一样（读默认能读，写默认写不了，同一种操作按最深的那条路径为准）。只对 Python 进程生效：
sh、git 这些不是 Python 的程序不受它约束，测试里“agent 写的代码”都用 Python 写。
"""
import json
import os
import sys
import threading

_spec = os.environ.get("AIPM_FAKE_SANDBOX")


def _install(spec: str) -> None:
    with open(spec, encoding="utf-8") as f:
        data = json.load(f)
    rules, network = data["rules"], data["network"]
    local = threading.local()

    def real(p) -> str:
        return os.path.realpath(os.path.abspath(os.fsdecode(p)))

    def decide(op: str, path: str) -> bool:
        best, depth = (op == "read"), -1
        for r in rules:
            if r["op"] != op:
                continue
            rp = r["path"]
            hit = path == rp if r["literal"] else (rp == "/" or path == rp or path.startswith(rp.rstrip("/") + "/"))
            d = (rp.rstrip("/").count("/") if rp != "/" else 0) * 2 + (1 if r["literal"] else 0)
            if hit and d >= depth:
                best, depth = r["allow"], d
        return best

    def check(op: str, p) -> None:
        if isinstance(p, int) or p is None:
            return
        path = real(p)
        if not decide(op, path):
            raise PermissionError(1, f"假沙箱：不允许{'读' if op == 'read' else '写'}", path)

    writes = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC

    def hook(event: str, args) -> None:
        if getattr(local, "busy", False):
            return
        local.busy = True
        try:
            if event == "open":
                path, _mode, flags = args
                check("write" if isinstance(flags, int) and flags & writes else "read", path)
            elif event in ("os.listdir", "os.scandir"):
                check("read", args[0] if args and args[0] is not None else ".")
            elif event in ("os.mkdir", "os.remove", "os.rmdir", "os.truncate", "os.chmod", "os.utime"):
                check("write", args[0])
            elif event in ("os.rename", "os.replace", "os.link", "os.symlink"):
                check("write", args[1])
                if event in ("os.rename", "os.replace"):
                    check("write", args[0])
            elif event == "socket.connect" and not network:
                raise PermissionError(1, "假沙箱：没有网络")
        finally:
            local.busy = False

    sys.addaudithook(hook)


if _spec:
    _install(_spec)
