"""CLI:
  python -m pragents serve [--port 7811]
  python -m pragents review --repo PATH --base main --head feature/x [--engine gemma|rules] [--no-gate ...]
  python -m pragents github https://github.com/owner/repo[/pull/N | /commit/SHA | /compare/A...B | /tree/BR]
  python -m pragents github https://github.com/owner/repo --pr 42 --deps
  python -m pragents review --repo PATH --working          (review your uncommitted changes)
  python -m pragents bench [--config full|no-retry|no-gate|no-scope|baseline|all]
"""
import argparse
import json
import sys


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="pragents")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=7811)
    s.add_argument("--no-browser", action="store_true")
    for name in ("review", "github"):
        r = sub.add_parser(name)
        if name == "review":
            r.add_argument("--repo", required=True)
            r.add_argument("--base", default="main")
            r.add_argument("--head", default="@working", help="branch/commit, or @working for uncommitted changes")
            r.add_argument("--working", action="store_true")
        else:
            r.add_argument("url")
            r.add_argument("--pr", type=int, help="PR number, when the url is just the repo")
        r.add_argument("--deps", action="store_true", help="install the repo's Python deps into an isolated venv")
        r.add_argument("--yes", action="store_true", help="with --deps: don't ask before downloading")
        r.add_argument("--engine", choices=["gemma", "rules"], default="gemma")
        r.add_argument("--no-gate", action="store_true")
        r.add_argument("--no-retry", action="store_true")
        r.add_argument("--no-scope", action="store_true")
        r.add_argument("--json", action="store_true")
    b = sub.add_parser("bench")
    b.add_argument("--config", default="full")
    b.add_argument("--engine", choices=["gemma", "rules"], default="gemma")
    a = ap.parse_args(argv)

    if a.cmd == "serve":
        from .server import serve
        serve(a.port, open_browser=not a.no_browser)
    elif a.cmd in ("review", "github"):
        from .orchestrator import review_github_pr, run_review
        if a.cmd == "github" and a.deps:
            a.deps = confirm_deps(a.url, a.pr, a.yes)
        opts = dict(engine=a.engine, gate=not a.no_gate, retry=not a.no_retry, scope_to_diff=not a.no_scope,
                    install_deps=a.deps)
        say = lambda m: print("  ·", m, file=sys.stderr)  # noqa: E731
        run = (run_review(a.repo, a.base, "@working" if a.working else a.head, options=opts, progress=say) if a.cmd == "review"
               else review_github_pr(a.url, options=opts, progress=say, pr=a.pr))
        if a.json:
            print(json.dumps({k: run[k] for k in ("id", "findings", "evaluation")}, indent=1, default=str))
        else:
            print(run["review_markdown"])
            e = run["evaluation"]
            print(f"\n--- trajectory score {e['score']} · failure modes {e['failure_modes']} · run {run['id']}")
    elif a.cmd == "bench":
        from .bench import CONFIGS, run_bench
        cfgs = list(CONFIGS) if a.config == "all" else [a.config]
        for c in cfgs:
            run_bench(c, engine=a.engine)


def confirm_deps(url, pr, yes) -> bool:
    from . import github
    from .deps import collect_at, estimate
    print("  · Measuring what the repo's dependencies would download (nothing is installed yet)…", file=sys.stderr)
    t = github.resolve(url, pr=pr)
    e = estimate(collect_at(t["repo"], t["head"]))
    mb = lambda b: f"{b / 1e6:.1f} MB"  # noqa: E731
    if e.get("cached"):
        print(f"  · Dependencies already installed ({mb(e['disk_bytes'])} on disk). No download needed.", file=sys.stderr)
        return True
    if e.get("error"):
        print("  · Could not resolve the dependencies:\n" + e["error"], file=sys.stderr)
        return False
    print(f"\n  {len(e['packages'])} packages · download {mb(e['download_bytes'])} · about {mb(e['disk_bytes'])} on disk "
          f"(isolated venv, free from PyPI)", file=sys.stderr)
    for p in e["packages"][:12]:
        print(f"    {p['name']:<24} {p['version']:<12} {mb(p['bytes']) if p['bytes'] else '?':>9}"
              f"{'' if p['requested'] else '   (pulled in by another package)'}", file=sys.stderr)
    if len(e["packages"]) > 12:
        print(f"    … and {len(e['packages']) - 12} smaller ones", file=sys.stderr)
    if yes:
        return True
    try:
        return input("\n  Install them? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


if __name__ == "__main__":
    main()
