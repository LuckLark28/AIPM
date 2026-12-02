"""aipm 的打包（PEP 517 的构建后端，只用标准库）。审查报告 A8，02-engine.md 25.9。

为什么不用 setuptools：引擎要能在没有网络、装不了第三方包的机器上离线打包（pip wheel --no-build-isolation --no-index），
构建本身不该再依赖一个要下载的包。这里只做三件事：

- wheel：src/aipm/ 的代码，加上包数据 aipm/_data/templates/、aipm/_data/schemas/（模板、schema、角色的提示词）。
  装好的包从 aipm/_data/ 读它们（repo.resource_root），不依赖源码目录。
- sdist：源码、模板、schema、这个构建后端。
- editable（pip install -e）：一个 .pth 指向 src/，模板和 schema 仍从源码目录读。

元数据（名字、版本、依赖、命令）从 pyproject.toml 的 [project] 读。
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import tarfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ("templates", "schemas")  # 打进包里的资源目录：装好后在 aipm/_data/<目录>/
SKIP = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.DS_Store)(/|$)|\.py[co]$")


# ---------- pyproject.toml 的 [project] ----------

def _project() -> dict:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    try:
        import tomllib  # Python 3.11 起
        data = tomllib.loads(text)
        return data["project"]
    except ModuleNotFoundError:
        return _mini_toml(text)


def _mini_toml(text: str) -> dict:
    """没有 tomllib（Python 3.10）时：只读 [project] 和 [project.*] 里的字符串、字符串数组（这个文件只用到这些）。"""
    out: dict = {}
    table = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip() if not raw.strip().startswith('"') else raw.strip()
        if not line:
            continue
        m = re.match(r"^\[([^\]]+)\]$", line)
        if m:
            name = m.group(1).strip()
            table = None if not (name == "project" or name.startswith("project.")) else name
            if table and table != "project":
                out.setdefault(table.split(".", 1)[1], {})
            continue
        if table is None or "=" not in line:
            continue
        key, value = (x.strip() for x in line.split("=", 1))
        key = key.strip('"')
        if value.startswith("["):
            parsed = re.findall(r'"([^"]*)"', value)
        else:
            parsed = value.strip('"')
        (out if table == "project" else out[table.split(".", 1)[1]])[key] = parsed
    return out


def _names() -> tuple[str, str]:
    p = _project()
    return re.sub(r"[-_.]+", "_", p["name"]).lower(), p["version"]


def _metadata() -> str:
    p = _project()
    lines = ["Metadata-Version: 2.1", f"Name: {p['name']}", f"Version: {p['version']}"]
    if p.get("description"):
        lines.append(f"Summary: {p['description']}")
    if p.get("requires-python"):
        lines.append(f"Requires-Python: {p['requires-python']}")
    lines += [f"Requires-Dist: {d}" for d in p.get("dependencies") or []]
    for extra, deps in (p.get("optional-dependencies") or {}).items():
        lines.append(f"Provides-Extra: {extra}")
        lines += [f'Requires-Dist: {d} ; extra == "{extra}"' for d in deps]
    return "\n".join(lines) + "\n"


def _entry_points() -> str:
    scripts = _project().get("scripts") or {}
    return "[console_scripts]\n" + "".join(f"{k} = {v}\n" for k, v in scripts.items()) if scripts else ""


# ---------- wheel ----------

def _files(base: Path, under: str) -> list[tuple[str, Path]]:
    out = []
    for path in sorted(base.rglob("*")):
        rel = path.relative_to(base).as_posix()
        if path.is_file() and not SKIP.search(rel):
            out.append((f"{under}/{rel}" if under else rel, path))
    return out


def _digest(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def _wheel(wheel_directory: str, contents: list[tuple[str, bytes]]) -> str:
    name, version = _names()
    dist = f"{name}-{version}.dist-info"
    meta = [(f"{dist}/METADATA", _metadata().encode()),
            (f"{dist}/WHEEL", b"Wheel-Version: 1.0\nGenerator: aipm_build\nRoot-Is-Purelib: true\nTag: py3-none-any\n"),
            (f"{dist}/top_level.txt", b"aipm\n")]
    ep = _entry_points()
    if ep:
        meta.append((f"{dist}/entry_points.txt", ep.encode()))
    everything = contents + meta
    record = "".join(f"{arc},{_digest(data)},{len(data)}\n" for arc, data in everything) + f"{dist}/RECORD,,\n"
    filename = f"{name}-{version}-py3-none-any.whl"
    Path(wheel_directory).mkdir(parents=True, exist_ok=True)
    stamp = (2020, 1, 1, 0, 0, 0)  # 固定时间戳：同样的源码打出同样的包
    with zipfile.ZipFile(Path(wheel_directory) / filename, "w", zipfile.ZIP_DEFLATED) as z:
        for arc, data in everything + [(f"{dist}/RECORD", record.encode())]:
            info = zipfile.ZipInfo(arc, stamp)
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    return filename


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    contents = [(arc, p.read_bytes()) for arc, p in _files(ROOT / "src" / "aipm", "aipm")]
    for d in DATA:
        contents += [(arc, p.read_bytes()) for arc, p in _files(ROOT / d, f"aipm/_data/{d}")]
    return _wheel(wheel_directory, contents)


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    name, _ = _names()
    return _wheel(wheel_directory, [(f"__editable__.{name}.pth", (str(ROOT / "src") + "\n").encode())])


def get_requires_for_build_wheel(config_settings=None):
    return []


def get_requires_for_build_editable(config_settings=None):
    return []


def get_requires_for_build_sdist(config_settings=None):
    return []


# ---------- sdist ----------

def build_sdist(sdist_directory, config_settings=None):
    name, version = _names()
    top = f"{name}-{version}"
    files = [("pyproject.toml", ROOT / "pyproject.toml")]
    for d in ("src", "build_backend", *DATA):
        files += _files(ROOT / d, d)
    Path(sdist_directory).mkdir(parents=True, exist_ok=True)
    filename = f"{top}.tar.gz"
    with tarfile.open(Path(sdist_directory) / filename, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        def add(arc: str, data: bytes) -> None:
            info = tarfile.TarInfo(f"{top}/{arc}")
            info.size, info.mtime, info.mode = len(data), 1577836800, 0o644
            tar.addfile(info, io.BytesIO(data))
        add("PKG-INFO", _metadata().encode())
        for arc, path in files:
            add(arc, path.read_bytes())
    return filename


if __name__ == "__main__":  # 直接运行：python build_backend/aipm_build.py <输出目录>
    import sys
    out = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "dist")
    print(os.path.join(out, build_wheel(out)))
    print(os.path.join(out, build_sdist(out)))
