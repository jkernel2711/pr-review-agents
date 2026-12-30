"""Opt-in: give a repo's tests their dependencies, in an isolated venv, for free (PyPI).

Dependencies are read from requirements*.txt, pyproject.toml ([project] deps, test/dev extras, [dependency-groups])
and setup.cfg. Nothing from the repo is executed to find them (setup.py is never run). The repo itself is NOT
installed: tests import it from the sandbox (via PYTHONPATH), so patches are what get tested.

Venvs are cached in data/venvs by a hash of the dependency list, so the second review of a repo starts instantly.
Your global Python is never touched.
"""
from __future__ import annotations

import configparser
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENVS = ROOT / "data" / "venvs"
EXTRAS = {"test", "tests", "testing", "dev", "develop", "development"}


def _clean(lines) -> list[str]:
    out = []
    for ln in lines:
        ln = ln.split(" #")[0].strip()
        if not ln or ln.startswith(("#", "-e", "--editable", ".", "-c", "--", "file:", "git+")) or "://" in ln:
            continue  # skip editable/self installs, constraint files, options and URLs
        if ln.startswith(("-r", "--requirement")):
            continue  # nested files are picked up by the glob below
        out.append(ln)
    return out


def collect(repo: Path) -> list[str]:
    deps: list[str] = []
    files = sorted(set(repo.glob("requirements*.txt")) | set(repo.glob("requirements/*.txt"))
                   | set(repo.glob("*requirements*.txt")))
    for f in files:
        if re.search(r"doc|lint|release|publish|bench", f.name, re.I):
            continue
        deps += _clean(f.read_text(encoding="utf-8", errors="replace").splitlines())
    pp = repo / "pyproject.toml"
    if pp.exists():
        try:
            d = tomllib.loads(pp.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            d = {}
        proj = d.get("project", {})
        deps += [x for x in proj.get("dependencies", []) if isinstance(x, str)]
        for k, v in (proj.get("optional-dependencies") or {}).items():
            if k.lower() in EXTRAS:
                deps += [x for x in v if isinstance(x, str)]
        for k, v in (d.get("dependency-groups") or {}).items():
            if k.lower() in EXTRAS:
                deps += [x for x in v if isinstance(x, str)]
        poetry = (d.get("tool") or {}).get("poetry") or {}
        for sect in [poetry.get("dependencies") or {}] + [g.get("dependencies") or {} for n, g in
                                                         (poetry.get("group") or {}).items() if n in EXTRAS]:
            deps += [n for n in sect if n.lower() != "python"]
    cfg = repo / "setup.cfg"
    if cfg.exists():
        c = configparser.ConfigParser()
        try:
            c.read(cfg, encoding="utf-8")
            deps += _clean(c.get("options", "install_requires", fallback="").splitlines())
            if c.has_section("options.extras_require"):
                for k, v in c.items("options.extras_require"):
                    if k.lower() in EXTRAS:
                        deps += _clean(v.splitlines())
        except configparser.Error:
            pass
    seen, out = set(), []
    for x in deps + ["pytest"]:
        key = re.split(r"[ <>=!~;\[]", x, maxsplit=1)[0].lower()
        if key and key not in seen:
            seen.add(key)
            out.append(x)
    return out


def _py(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def env_key(deps) -> str:
    return hashlib.sha1(("\n".join(sorted(deps)) + sys.version).encode()).hexdigest()[:12]


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


DEP_FILE_RE = re.compile(r"^(requirements/[^/]+\.txt|[^/]*requirements[^/]*\.txt|pyproject\.toml|setup\.cfg)$")


def collect_at(repo, ref) -> list[str]:
    """collect() for a commit of a git repo, without checking it out: only the dependency files are exported."""
    from .workspace import git
    tmp = Path(tempfile.mkdtemp(prefix="pra-deps-"))
    try:
        for name in git(repo, "ls-tree", "-r", "--name-only", ref).splitlines():
            if DEP_FILE_RE.match(name):
                (tmp / name).parent.mkdir(parents=True, exist_ok=True)
                (tmp / name).write_text(git(repo, "show", f"{ref}:{name}"), encoding="utf-8")
        return collect(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


DISK_FACTOR = 4.4  # wheels are zip files: unpacked they take ~4.4x the download (measured: 48 MB → 239 MB venv)


def estimate(deps: list[str]) -> dict:
    """Exact download sizes for the full dependency tree, before anything is installed.
    pip resolves the tree from package metadata only (--dry-run), then PyPI's free JSON API gives each file's size."""
    key = env_key(deps)
    venv = VENVS / key
    if (venv / ".ready").exists():
        return {"cached": True, "key": key, "deps": deps, "disk_bytes": dir_size(venv), "packages": []}
    t0 = time.time()
    tmp = Path(tempfile.mkdtemp(prefix="pra-est-"))
    try:
        p = subprocess.run([sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed", "-q",
                            "--disable-pip-version-check", "--no-input", "--report", str(tmp / "r.json")] + deps,
                           capture_output=True, text=True, timeout=300)
        if p.returncode != 0 or not (tmp / "r.json").exists():
            return {"cached": False, "key": key, "deps": deps, "packages": [],
                    "error": (p.stderr or p.stdout).strip()[-600:]}
        rep_ = json.loads((tmp / "r.json").read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    items = [{"name": i["metadata"]["name"], "version": i["metadata"]["version"],
              "url": (i.get("download_info") or {}).get("url", ""), "requested": i.get("requested", False)}
             for i in rep_.get("install", [])]

    def size(it):
        try:
            with urllib.request.urlopen(f"https://pypi.org/pypi/{it['name']}/{it['version']}/json", timeout=15) as r:
                files = json.loads(r.read()).get("urls", [])
            it["bytes"] = next((f["size"] for f in files if f["url"] == it["url"]), None)
        except (OSError, ValueError):
            it["bytes"] = None
        return it

    with ThreadPoolExecutor(8) as ex:
        items = list(ex.map(size, items))
    items.sort(key=lambda x: -(x["bytes"] or 0))
    dl = sum(x["bytes"] or 0 for x in items)
    return {"cached": False, "key": key, "deps": deps, "seconds": round(time.time() - t0, 1),
            "packages": [{k: x[k] for k in ("name", "version", "bytes", "requested")} for x in items],
            "download_bytes": dl, "disk_bytes": int(dl * DISK_FACTOR + 25e6),  # + ~25 MB: the venv itself and pip
            "unknown": [x["name"] for x in items if x["bytes"] is None]}


def ensure_env(ws, say=lambda m: None) -> str:
    deps = collect(ws.dir)
    key = env_key(deps)
    venv = VENVS / key
    marker = venv / ".ready"
    ws.traj.add("orchestrator", "thought", reasoning=f"Install dependencies is on: {len(deps)} package(s) for the "
                f"repo's tests → isolated venv {key} ({'cached' if marker.exists() else 'new'}): "
                + ", ".join(deps[:20]) + (" …" if len(deps) > 20 else ""))
    if marker.exists():
        return str(_py(venv))
    say(f"Creating an isolated venv and installing {len(deps)} dependencies from PyPI (first time only)…")
    VENVS.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, capture_output=True)
    py = str(_py(venv))
    pip = [py, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--no-input"]
    subprocess.run(pip + ["pytest"], capture_output=True, text=True, timeout=600)
    p = subprocess.run(pip + deps, capture_output=True, text=True, timeout=1200)
    if p.returncode != 0:  # one bad pin shouldn't sink the rest: retry one by one
        failed = []
        for d in deps:
            if subprocess.run(pip + [d], capture_output=True, text=True, timeout=600).returncode != 0:
                failed.append(d)
        ws.traj.add("orchestrator", "thought", ok=not failed,
                    reasoning="Could not install: " + ", ".join(failed) if failed else "All dependencies installed.")
    marker.write_text("\n".join(deps), encoding="utf-8")
    return py
