"""Sandboxed git workspace + the tool surface every agent uses.

All tool calls go through `Workspace.call(agent, tool, **args)` so that each one
is recorded as a step in the run's trajectory (args, result summary, success,
latency). That trajectory is what the evaluator scores afterwards.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from . import rules

READ_ONLY_TOOLS = {"list_changed_files", "get_diff", "read_file", "search_code", "analyze"}


def git(cwd, *args, check=True, input=None):
    p = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", *args],
                       cwd=cwd, capture_output=True, text=True, input=input, encoding="utf-8", errors="replace")
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])}: {(p.stderr or p.stdout).strip()[:400]}")
    return p.stdout


def rmtree(path):
    def onerr(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if Path(path).exists():
        shutil.rmtree(path, onexc=onerr) if sys.version_info >= (3, 12) else shutil.rmtree(path, onerror=onerr)


EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's well-known empty tree


def empty_commit(repo) -> str:
    """A commit with no files, kept under refs/pra/empty: the 'before' side when a change has no parent
    (a repo's very first commit, or a folder with no commits yet)."""
    sha = git(repo, "rev-parse", "-q", "--verify", "refs/pra/empty^{commit}", check=False).strip()
    if sha:
        return sha
    git(repo, "hash-object", "-t", "tree", "-w", "--stdin", input="")  # make sure the empty tree object exists
    sha = git(repo, "-c", "user.name=PR Review Agents", "-c", "user.email=agents@localhost",
              "commit-tree", EMPTY_TREE, "-m", "(empty: before the first commit)").strip()
    git(repo, "update-ref", "refs/pra/empty", sha)
    return sha


def parent_or_empty(repo, sha: str) -> str:
    """sha's first parent, or an empty commit when sha is the repo's first commit."""
    parent = git(repo, "rev-parse", "-q", "--verify", f"{sha}^1^{{commit}}", check=False).strip()
    return parent or empty_commit(repo)


def resolve_ref(repo, ref: str, role: str) -> str:
    sha = git(repo, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False).strip()
    if sha:
        return sha
    if ref.endswith("^") or ref.endswith("~1"):  # "<sha>^" on a first commit: review it against nothing
        tip = git(repo, "rev-parse", "-q", "--verify", ref.rstrip("^").removesuffix("~1") + "^{commit}", check=False).strip()
        if tip:
            return parent_or_empty(repo, tip)
    if not git(repo, "rev-parse", "-q", "--verify", "HEAD", check=False).strip():
        raise RuntimeError("This repo has no commits yet. Make a first commit, or review your uncommitted changes.")
    names = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes", check=False).split()
    names = [n for n in names if not n.endswith("/HEAD")]
    raise RuntimeError(f"The {role} '{ref}' doesn't exist in this repo. "
                       f"Branches here: {', '.join(names[:12]) or 'none'}{' …' if len(names) > 12 else ''}")


def make_diff(path: str, old: str, new: str) -> str:
    a = old.splitlines(keepends=True)
    b = new.splitlines(keepends=True)
    if a and not a[-1].endswith("\n"):
        a[-1] += "\n"
    if b and not b[-1].endswith("\n"):
        b[-1] += "\n"
    return "".join(difflib.unified_diff(a, b, f"a/{path}", f"b/{path}", n=3))


def parse_diff(diff: str) -> dict[str, list[dict]]:
    """{path: [hunk{start, old:[lines], new:[lines]}]} from a unified diff."""
    files, cur, hunk = {}, None, None
    for line in diff.split("\n"):
        if line.startswith("+++ "):
            cur = line[6:] if line.startswith("+++ b/") else line[4:]
            files.setdefault(cur, [])
        elif line.startswith("--- "):
            continue
        elif line.startswith("@@") and cur is not None:
            m = re.match(r"@@ -(\d+)", line)
            hunk = {"start": int(m.group(1)), "old": [], "new": []}
            files[cur].append(hunk)
        elif hunk is not None and line[:1] in (" ", "-", "+"):
            if line[0] in " -":
                hunk["old"].append(line[1:])
            if line[0] in " +":
                hunk["new"].append(line[1:])
    return files


def apply_hunks_fuzzy(text: str, hunks: list[dict]) -> str:
    """Apply hunks even if earlier patches shifted lines or touched shared context."""
    lines = text.split("\n")
    for h in sorted(hunks, key=lambda h: -h["start"]):
        old, new = h["old"], h["new"]
        placed = False
        for fuzz in range(0, 4):
            # trim up to `fuzz` unchanged context lines from each end
            lo = 0
            while lo < fuzz and lo < len(old) and lo < len(new) and old[lo] == new[lo]:
                lo += 1
            hi = 0
            while hi < fuzz and hi < len(old) - lo and hi < len(new) - lo and old[-1 - hi] == new[-1 - hi]:
                hi += 1
            o, n = old[lo:len(old) - hi], new[lo:len(new) - hi]
            if not o:
                continue
            cands = [i for i in range(len(lines) - len(o) + 1) if lines[i:i + len(o)] == o]
            if cands:
                i = min(cands, key=lambda c: abs(c - (h["start"] - 1 + lo)))
                lines[i:i + len(o)] = n
                placed = True
                break
        if not placed:
            raise RuntimeError(f"hunk at line {h['start']} no longer matches")
    return "\n".join(lines)


class Cancelled(Exception):
    pass


class Trajectory:
    """Every step of a run. Also the live channel the dashboard watches: `live` holds whatever
    the model is generating right now, and `cancelled` lets the user stop a run mid-flight."""

    def __init__(self):
        self.steps: list[dict] = []
        self.live: dict = {}
        self.stage = ""
        self.cancelled = False
        self.abort = None  # set while a model call is streaming

    def cancel(self):
        import socket
        self.cancelled = True
        if self.abort:
            try:
                self.abort(socket.SHUT_RDWR)
            except OSError:
                pass

    def add(self, agent, kind, name="", args=None, result=None, ok=True, reasoning="", meta=None, ms=0):
        step = dict(i=len(self.steps), agent=agent, kind=kind, name=name, args=args or {},
                    result=result, ok=ok, reasoning=reasoning, meta=meta or {}, ms=ms, t=time.time(),
                    stage=self.stage)
        self.steps.append(step)
        return step

    def check(self):
        if self.cancelled:
            raise Cancelled("run cancelled by user")


def _short(obj, n=600):
    s = obj if isinstance(obj, str) else json.dumps(obj, default=str)
    return s if len(s) <= n else s[:n] + f"… (+{len(s) - n} chars)"


class Workspace:
    def __init__(self, src_repo: str, base: str, head: str, workdir: Path, traj: Trajectory):
        self.src = str(src_repo)
        self.traj = traj
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.dir = self.workdir / "repo"
        self.base_sha = resolve_ref(self.src, base, "base branch")
        self.head_sha = resolve_ref(self.src, head, "head branch")
        if self.base_sha == self.head_sha:
            raise RuntimeError(f"'{base}' and '{head}' are the same commit, so there are no changes to review. "
                               "Pick two different branches.")
        git(self.workdir, "clone", "-q", "--no-checkout", self.src, str(self.dir))
        git(self.dir, "checkout", "-q", self.head_sha)
        git(self.dir, "fetch", "-q", "origin", "refs/pra/*:refs/pra/*", check=False)  # empty base, if used
        # unrelated histories (e.g. the empty base of a first commit) have no merge-base: diff against base itself
        self.merge_base = git(self.dir, "merge-base", self.base_sha, self.head_sha, check=False).strip() or self.base_sha
        self._added = self._added_lines()
        self.junit = self.workdir / "junit.xml"
        self.python = sys.executable  # replaced by an isolated venv when "install dependencies" is on

    # ------------------------------------------------------------------ infra
    def _added_lines(self) -> dict[str, set[int]]:
        out: dict[str, set[int]] = {}
        cur = None
        for line in git(self.dir, "diff", "-U0", "--no-color", self.merge_base, self.head_sha).splitlines():
            if line.startswith("+++ "):
                cur = None if line[4:] == "/dev/null" else line[6:]
                if cur:
                    out.setdefault(cur, set())
            elif line.startswith("@@") and cur:
                m = re.search(r"\+(\d+)(?:,(\d+))?", line)
                start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
                out[cur].update(range(start, start + count))
        return out

    def in_diff(self, path: str, line: int, end: int | None = None) -> bool:
        lines = self._added.get(path, set())
        return any(n in lines for n in range(line, (end or line) + 1))

    def file_text(self, path: str) -> str:
        with open(self.dir / path, encoding="utf-8", errors="replace", newline="") as f:
            return f.read()

    def exists(self, path: str) -> bool:
        p = (self.dir / path).resolve()
        return p.is_file() and str(p).startswith(str(self.dir.resolve()))

    def cleanup(self):
        rmtree(self.workdir)

    def call(self, agent: str, tool: str, **args):
        t0 = time.time()
        try:
            result = getattr(self, "t_" + tool)(**args)
            ok = True
        except Exception as e:  # noqa: BLE001 - failures are data for the trajectory
            result, ok = {"error": str(e)}, False
        ms = int((time.time() - t0) * 1000)
        shown = {k: (_short(v, 160) if isinstance(v, str) else
                     f"[{len(v)} items]" if isinstance(v, list) and len(json.dumps(v)) > 200 else v)
                 for k, v in args.items()}
        self.traj.add(agent, "tool", tool, shown, _short(result), ok, ms=ms)
        return result

    # ------------------------------------------------------------------ tools
    def t_list_changed_files(self):
        rows = []
        for line in git(self.dir, "diff", "--name-status", self.merge_base, self.head_sha).splitlines():
            parts = line.split("\t")
            rows.append({"status": parts[0][0], "path": parts[-1],
                         "added_lines": len(self._added.get(parts[-1], ()))})
        return rows

    def t_get_diff(self, path: str | None = None):
        args = ["diff", "--no-color", self.merge_base, self.head_sha]
        if path:
            args += ["--", path]
        return git(self.dir, *args)

    def t_read_file(self, path: str, start: int = 1, end: int | None = None):
        if not self.exists(path):
            raise FileNotFoundError(f"{path} does not exist at PR head")
        lines = self.file_text(path).split("\n")
        end = min(end or len(lines), len(lines))
        start = max(1, start)
        return "\n".join(f"{i:>4}| {lines[i - 1]}" for i in range(start, end + 1))

    def t_search_code(self, pattern: str):
        out = git(self.dir, "grep", "-n", "-I", "-E", pattern, check=False)
        rows = out.splitlines()
        return "\n".join(rows[:60]) + (f"\n… {len(rows) - 60} more" if len(rows) > 60 else "") or "(no matches)"

    def t_analyze(self, path: str):
        dets = rules.analyze(self.file_text(path))
        return [dict(d, in_diff=self.in_diff(path, d["line"], d["end_line"])) for d in dets]

    def t_apply_patch(self, diff: str):
        tmp = self.workdir / "candidate.patch"
        tmp.write_text(diff, encoding="utf-8", newline="\n")
        chk = subprocess.run(["git", "apply", "--check", "--recount", str(tmp)], cwd=self.dir,
                             capture_output=True, text=True)
        if chk.returncode != 0:
            raise RuntimeError("patch does not apply: " + chk.stderr.strip()[:300])
        git(self.dir, "apply", "--recount", str(tmp))
        return {"applied": True}

    def t_merge_patches(self, diffs: list[str]):
        """Rebase several patches (each made against PR head) onto each other and apply the result."""
        merged: dict[str, str] = {}
        for d in diffs:
            for path, hunks in parse_diff(d).items():
                cur = merged.get(path, self.file_text(path))
                merged[path] = apply_hunks_fuzzy(cur, hunks)
        combined = "".join(make_diff(p, self.file_text(p), t) for p, t in merged.items())
        for p, t in merged.items():
            with open(self.dir / p, "w", encoding="utf-8", newline="") as f:
                f.write(t)
        return {"files": list(merged), "diff": combined}

    def t_static_check(self, paths: list[str]):
        out = {"compile_errors": [], "detections": {}}
        for p in paths:
            if not p.endswith(".py") or not self.exists(p):
                continue
            src = self.file_text(p)
            err = rules.compile_error(src, p)
            if err:
                out["compile_errors"].append(err)
            out["detections"][p] = [{"rule": d["rule"], "line": d["line"],
                                     "text": src.split("\n")[d["line"] - 1].strip()} for d in rules.analyze(src)]
        return out

    def has_tests(self) -> bool:
        files = git(self.dir, "ls-files").splitlines()
        return any(re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", f) for f in files)

    def t_run_tests(self):
        if not self.has_tests():
            return {"ran": False, "reason": "no test files in repo"}
        paths = [str(self.dir)] + ([str(self.dir / "src")] if (self.dir / "src").is_dir() else [])
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONWARNINGS="ignore",
                   PYTHONPATH=os.pathsep.join(paths + [os.environ.get("PYTHONPATH", "")]).strip(os.pathsep))
        self.junit.unlink(missing_ok=True)
        t0 = time.time()
        try:
            p = subprocess.run([self.python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=long",
                                "-W", "ignore", "--continue-on-collection-errors", f"--junitxml={self.junit}"], cwd=self.dir, env=env,
                               capture_output=True, text=True, timeout=180, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            return {"ran": True, "timeout": True, "passed": 0, "failed": 0, "tests": {}, "failing": []}
        if p.returncode == 5:
            return {"ran": False, "reason": "pytest collected no tests"}
        tests, failing = {}, []
        if self.junit.exists():
            for tc in ET.parse(self.junit).getroot().iter("testcase"):
                tid = f"{tc.get('classname', '')}::{tc.get('name', '')}"
                bad = tc.find("failure") if tc.find("failure") is not None else tc.find("error")
                if tc.find("skipped") is not None:
                    tests[tid] = "skipped"
                elif bad is not None:
                    tests[tid] = "failed"
                    failing.append({"id": tid, "message": (bad.get("message") or "")[:300],
                                    "trace": (bad.text or "")[-4000:]})
                else:
                    tests[tid] = "passed"
        # Test files that can't even be imported (a dependency isn't installed) say nothing about the PR:
        # drop them from both sides of every comparison instead of treating them as failures.
        missing, unrunnable = set(), []
        for f in list(failing):
            mods = re.findall(r"No module named '([\w.]+)'", f["trace"] + f["message"])
            if mods and ("collection failure" in f["message"] or "ImportError" in f["trace"]
                         or "ModuleNotFoundError" in f["trace"]):
                missing.update(m.split(".")[0] for m in mods)
                unrunnable.append(f["id"])
                failing.remove(f)
                tests.pop(f["id"], None)
        if unrunnable and not tests:
            return {"ran": False, "missing_modules": sorted(missing), "unrunnable": unrunnable,
                    "reason": "tests can't import " + ", ".join(sorted(missing)) +
                              " (tick 'install dependencies' to run them)"}
        vals = list(tests.values())
        return {"ran": True, "missing_modules": sorted(missing), "unrunnable": unrunnable, "passed": vals.count("passed"), "failed": vals.count("failed"),
                "skipped": vals.count("skipped"), "tests": tests, "failing": failing,
                "seconds": round(time.time() - t0, 2),
                "tail": "" if tests else (p.stdout + p.stderr)[-1500:]}

    def t_reset(self):
        git(self.dir, "checkout", "-q", "--", ".")
        git(self.dir, "clean", "-fdq")
        return {"reset": True}
