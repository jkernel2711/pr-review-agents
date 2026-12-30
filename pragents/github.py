"""Review anything on GitHub from a pasted link, at zero cost.

Free channels only:
  * code: anonymous `git clone` / `git fetch` over HTTPS (GitHub exposes every PR as refs/pull/N/head)
  * PR titles: GitHub's public REST API without a token (60 requests/hour per IP). If it's rate limited we fall
    back to `git ls-remote`, which has no limit. A GITHUB_TOKEN env var raises the limit and is optional.
  * the review itself: the local Gemma model + local tests.

Accepted links:
  github.com/o/r                      → list open PRs (or review the latest commit)
  github.com/o/r/pull/N               → that PR vs the default branch
  github.com/o/r/commit/SHA           → that commit vs its parent
  github.com/o/r/compare/A...B        → B vs A
  github.com/o/r/tree/BRANCH          → BRANCH vs the default branch (or its latest commit, if it is the default)
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from .workspace import git, parent_or_empty

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "github"
UA = "pr-review-agents (local)"

URL_RE = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/(.*))?/?$")


def parse(url: str) -> dict:
    m = URL_RE.match(url.strip().split("#")[0].split("?")[0].rstrip("/"))
    if not m:
        raise ValueError("Not a GitHub link. Paste something like https://github.com/owner/repo or "
                         "https://github.com/owner/repo/pull/123")
    owner, repo, rest = m.group(1), m.group(2), (m.group(3) or "")
    out = {"owner": owner, "repo": repo, "slug": f"{owner}/{repo}", "kind": "repo"}
    parts = [p for p in rest.split("/") if p]
    if len(parts) >= 2 and parts[0] in ("pull", "pulls") and parts[1].isdigit():
        out.update(kind="pull", number=int(parts[1]))
    elif len(parts) >= 2 and parts[0] == "commit":
        out.update(kind="commit", sha=parts[1])
    elif len(parts) >= 2 and parts[0] == "compare":
        spec = "/".join(parts[1:])
        a, sep, b = spec.partition("...")
        if not sep:
            a, sep, b = spec.partition("..")
        if not sep or ":" in a or ":" in b:
            raise ValueError("compare links must look like /compare/base...head (same repo, no forks)")
        out.update(kind="compare", base=a, head=b)
    elif len(parts) >= 2 and parts[0] == "tree":
        out.update(kind="branch", branch="/".join(parts[1:]))
    elif parts:
        raise ValueError(f"Don't know how to review a /{parts[0]} link. Use a repo, pull, commit, compare or tree link.")
    return out


def _api(path: str, timeout=10):
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    req = urllib.request.Request("https://api.github.com" + path, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _remote(info) -> str:
    return f"https://github.com/{info['owner']}/{info['repo']}.git"


def inspect(url: str) -> dict:
    """What a pasted link points at, plus the repo's open PRs. Never clones; cheap enough to call on paste."""
    info = parse(url)
    out = {**info, "url": url, "api": True, "prs": [], "description": "", "default_branch": None, "stars": None}
    try:
        meta = _api(f"/repos/{info['slug']}")
        out.update(description=meta.get("description") or "", default_branch=meta.get("default_branch"),
                   stars=meta.get("stargazers_count"), language=meta.get("language"), private=meta.get("private"),
                   size_mb=round((meta.get("size") or 0) / 1024, 1))
        if info["kind"] in ("repo", "branch"):
            out["prs"] = [{"number": p["number"], "title": p["title"], "author": (p.get("user") or {}).get("login"),
                           "branch": (p.get("head") or {}).get("ref"), "draft": p.get("draft"),
                           "updated": (p.get("updated_at") or "")[:10]}
                          for p in _api(f"/repos/{info['slug']}/pulls?state=open&per_page=30&sort=updated&direction=desc")]
        elif info["kind"] == "pull":
            p = _api(f"/repos/{info['slug']}/pulls/{info['number']}")
            out["pr"] = {"title": p["title"], "author": (p.get("user") or {}).get("login"), "state": p["state"],
                         "files": p.get("changed_files"), "additions": p.get("additions"),
                         "deletions": p.get("deletions"), "base": (p.get("base") or {}).get("ref")}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            # private or nonexistent: git might still have credentials, so only warn
            out["warning"] = "GitHub says this repo doesn't exist or is private. Private repos work only if git can clone them."
        else:
            out["warning"] = f"GitHub API unavailable ({e.code}, probably the free hourly limit), using git instead."
        out["api"] = False
    except (OSError, ValueError) as e:
        out["api"], out["warning"] = False, f"GitHub API unreachable ({e}), using git instead."
    if not out["api"] and info["kind"] == "repo":
        try:  # no rate limit: PR numbers straight from the git server
            refs = git(ROOT, "ls-remote", _remote(info), "refs/pull/*/head")
            nums = sorted({int(m) for m in re.findall(r"refs/pull/(\d+)/head", refs)}, reverse=True)[:30]
            out["prs"] = [{"number": n, "title": f"PR #{n}", "author": None, "branch": None} for n in nums]
            out["prs_note"] = "Titles unavailable (API limit). This lists the newest PR refs, which may include closed ones."
        except RuntimeError as e:
            raise RuntimeError(f"Can't reach {info['slug']} with git either: {e}") from e
    return out


def ensure_clone(info, say=lambda m: None) -> Path:
    """Full clone, cached under data/github; later reviews only fetch what changed."""
    path = CACHE / f"{info['owner']}__{info['repo']}"
    if not (path / ".git").exists():
        say(f"Cloning {info['slug']} (first time only)…")
        path.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.time()
        git(path.parent, "clone", "-q", "--no-tags", _remote(info), path.name)
        say(f"Cloned in {time.time() - t0:.0f}s")
    else:
        say(f"Updating cached clone of {info['slug']}…")
        git(path, "fetch", "-q", "--no-tags", "--prune", "origin")
    git(path, "remote", "set-head", "origin", "--auto", check=False)
    return path


def default_branch(path: Path) -> str:
    ref = git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False).strip()
    return ref or ("origin/main" if git(path, "rev-parse", "-q", "--verify", "origin/main", check=False).strip()
                   else "origin/master")


def resolve(url: str, say=lambda m: None, pr: int | None = None) -> dict:
    """Clone/fetch and turn a link into (local repo path, base, head, title)."""
    info = parse(url)
    if pr:
        info.update(kind="pull", number=int(pr))
    path = ensure_clone(info, say)
    dflt = default_branch(path)
    slug = info["slug"]
    if info["kind"] == "pull":
        n = info["number"]
        say(f"Fetching PR #{n}…")
        git(path, "fetch", "-q", "-f", "origin", f"+refs/pull/{n}/head:refs/heads/pr-{n}")
        title = f"{slug}#{n}"
        try:
            p = _api(f"/repos/{slug}/pulls/{n}")
            title += f": {p['title']}"
            if p.get("base", {}).get("ref"):
                b = p["base"]["ref"]
                git(path, "fetch", "-q", "origin", f"+refs/heads/{b}:refs/remotes/origin/{b}", check=False)
                if git(path, "rev-parse", "-q", "--verify", f"origin/{b}", check=False).strip():
                    dflt = f"origin/{b}"
        except (OSError, ValueError, KeyError):
            pass
        return {"repo": path, "base": dflt, "head": f"pr-{n}", "title": title}
    if info["kind"] == "commit":
        sha = info["sha"]
        if not git(path, "rev-parse", "-q", "--verify", sha + "^{commit}", check=False).strip():
            say(f"Fetching commit {sha[:10]}…")
            git(path, "fetch", "-q", "origin", sha)
        full = git(path, "rev-parse", sha + "^{commit}").strip()
        subject = git(path, "log", "-1", "--format=%s", full).strip()
        return {"repo": path, "base": parent_or_empty(path, full), "head": full, "title": f"{slug}@{full[:7]}: {subject}"}
    if info["kind"] == "compare":
        refs = []
        for ref in (info["base"], info["head"]):
            if git(path, "rev-parse", "-q", "--verify", f"origin/{ref}^{{commit}}", check=False).strip():
                refs.append(f"origin/{ref}")
            else:
                refs.append(ref)
        return {"repo": path, "base": refs[0], "head": refs[1], "title": f"{slug}: {info['base']}...{info['head']}"}
    if info["kind"] == "branch":
        br = f"origin/{info['branch']}"
        if not git(path, "rev-parse", "-q", "--verify", br, check=False).strip():
            raise RuntimeError(f"branch {info['branch']} not found on {slug}")
        if br != dflt:
            return {"repo": path, "base": dflt, "head": br, "title": f"{slug}: {info['branch']}"}
        info["kind"] = "repo"
    # plain repo link: review the latest commit on the default branch
    head = git(path, "rev-parse", dflt).strip()
    subject = git(path, "log", "-1", "--format=%s", head).strip()
    return {"repo": path, "base": parent_or_empty(path, head), "head": head, "title": f"{slug} latest commit: {subject}"}
