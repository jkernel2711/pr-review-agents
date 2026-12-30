"""Orchestrator: runs scout → reviewer → (patcher ⇄ verifier) → gate → report for one PR, fully locally."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from .agents import HeuristicPatcher, HeuristicReviewer, Verifier
from .evaluate import evaluate
from .workspace import Trajectory, Workspace, git, rmtree

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RUNS = DATA / "runs"

# old names, still found in saved runs
ENGINE_ALIASES = {"heuristic": "rules", "local": "gemma", "claude": "gemma", "qwen": "gemma"}
DEFAULTS = dict(engine="gemma", scope_to_diff=True, gate=True, retry=True, post_threshold=0.8)
OK_VERDICTS = ("VERIFIED", "SAFE", "UNCHECKED")


def _norm(s: str) -> str:
    return " ".join((s or "").split())


def snapshot_worktree(src, dest: Path) -> tuple[str, str]:
    """Turn a repo's uncommitted changes (tracked edits + new untracked files) into a commit in a throwaway
    clone, so they can be reviewed like a PR: base = HEAD, head = the snapshot."""
    import shutil
    src = Path(src)
    if not git(src, "rev-parse", "-q", "--verify", "HEAD", check=False).strip():
        return _snapshot_first(src, dest)
    base = git(src, "rev-parse", "HEAD").strip()
    changed = [p for p in git(src, "diff", "HEAD", "--name-only", "--no-renames", "-z").split("\0") if p]
    untracked = [p for p in git(src, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if p]
    if not changed and not untracked:
        raise RuntimeError("no uncommitted changes in that repo, so there is nothing to review")
    rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    git(dest.parent, "clone", "-q", str(src), dest.name)
    for p in changed + untracked:  # copy bytes as they are on disk (no patch/line-ending games)
        if (src / p).is_file():
            (dest / p).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / p, dest / p)
        elif (dest / p).exists():
            (dest / p).unlink()
    git(dest, "add", "-A")
    git(dest, "-c", "user.name=PR Review Agents", "-c", "user.email=agents@localhost", "commit", "-q", "-m",
        "uncommitted changes", "--no-verify")
    return base, git(dest, "rev-parse", "HEAD").strip()


def _snapshot_first(src: Path, dest: Path) -> tuple[str, str]:
    """A repo with no commits yet: review every (non-ignored) file as newly added."""
    import shutil
    files = [p for p in git(src, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if p]
    if not files:
        raise RuntimeError("This repo has no commits and no files to review.")
    rmtree(dest)
    dest.mkdir(parents=True)
    ident = ["-c", "user.name=PR Review Agents", "-c", "user.email=agents@localhost"]
    git(dest, "init", "-q")
    git(dest, *ident, "commit", "-q", "--allow-empty", "-m", "(empty)", "--no-verify")
    base = git(dest, "rev-parse", "HEAD").strip()
    for p in files:
        (dest / p).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / p, dest / p)
    git(dest, "add", "-A")
    git(dest, *ident, "commit", "-q", "-m", "first files", "--no-verify")
    return base, git(dest, "rev-parse", "HEAD").strip()


def run_review(src, base, head, title="", options=None, ground_truth=None, save=True, progress=None, meta=None,
               traj=None):
    opts = {**DEFAULTS, **(options or {})}
    opts["engine"] = ENGINE_ALIASES.get(opts["engine"], opts["engine"])
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    say = progress or (lambda msg: None)
    traj = traj or Trajectory()
    t0 = time.time()
    snap = None
    if not str(src).startswith(("http://", "https://", "git@")):
        src = str(Path(src).expanduser().resolve())
    if head == "@working":
        say("Snapshotting your uncommitted changes…")
        snap = DATA / "work" / f"snap-{run_id}"
        base, head = snapshot_worktree(src, snap)
        meta = {**(meta or {}), "working_tree": str(src)}
        title = title or f"Uncommitted changes in {Path(src).name}"
        src = snap
    say("Preparing sandbox workspace…")
    traj.stage = "setup"
    try:
        ws = Workspace(src, base, head, DATA / "work" / run_id, traj)
    except Exception:
        rmtree(DATA / "work" / run_id)
        if snap:
            rmtree(snap)
        raise
    O = "orchestrator"
    try:
        if opts.get("install_deps"):
            from .deps import ensure_env
            traj.stage = "setup"
            ws.python = ensure_env(ws, say)
        verifier = Verifier(ws)
        if opts["engine"] == "gemma":
            from . import gemma
            model = opts.get("model") or gemma.pick_model()
            if not model:
                raise RuntimeError("No Gemma model found. Start Ollama and run: ollama pull gemma4:26b-nvfp4")
            opts["model"] = model
            reviewer, patcher = gemma.GemmaReviewer(ws, model), gemma.GemmaPatcher(ws, model, verifier)
        else:
            reviewer, patcher = HeuristicReviewer(ws), HeuristicPatcher(ws)
        traj.add(O, "thought", reasoning=(
            f"PR “{title or head}”: {base}@{ws.merge_base[:7]} → {head}@{ws.head_sha[:7]}. Pipeline: reviewer → "
            f"patcher ⇄ verifier (retry={'on' if opts['retry'] else 'off'}) → gate "
            f"({'on' if opts['gate'] else 'off'}) → report. Engine: {opts['engine']}"
            f"{' (' + opts['model'] + ', local)' if opts.get('model') else ''}; "
            f"scope: {'changed lines only' if opts['scope_to_diff'] else 'whole changed files'}."))

        say("Verifier agent is running the baseline test suite (CI on the PR head)…")
        traj.stage = "baseline"
        baseline = verifier.run_baseline()
        traj.check()

        say("Reviewer agent is reading the PR…")
        traj.stage = "reviewer"
        findings = reviewer.review(scope_to_diff=opts["scope_to_diff"], ci=baseline)

        # -- grounding: does each finding point at real code? -----------------
        for f in findings:
            exists = ws.exists(f["file"])
            q, snip = _norm(f["quote"]), _norm(f["snippet"])
            f["grounded"] = bool(exists and snip and q and (q in snip or snip in q))
            if not f["grounded"] and exists and len(q) >= 4:
                # models are often a line or two off: re-anchor on the quoted code if it sits nearby
                lines = ws.file_text(f["file"]).split("\n")
                near = [n for n in range(max(1, f["line"] - 3), min(len(lines), f["line"] + 3) + 1)
                        if len(_norm(lines[n - 1])) >= 4 and (q in _norm(lines[n - 1]) or _norm(lines[n - 1]) in q)]
                if near:
                    n = min(near, key=lambda k: abs(k - f["line"]))
                    traj.add(O, "decision", "relocate", {"finding": f["id"]},
                             reasoning=f"{f['id']} cited line {f['line']} but the quoted code is on line {n}; re-anchored.",
                             meta={"finding": f["id"]})
                    f.update(line=n, end_line=n, snippet=lines[n - 1], relocated=True, grounded=True,
                             in_diff=ws.in_diff(f["file"], n))
            if not f["grounded"]:
                f["status"], f["decision"] = "dropped", "quote doesn't match the code at that location (hallucinated)"
                traj.add(O, "decision", "drop", {"finding": f["id"]}, ok=False,
                         reasoning=f"{f['id']} cites {f['file']}:{f['line']} but the quoted code isn't there — dropped.",
                         meta={"finding": f["id"]})

        for f in findings:
            if f["status"] == "dropped" or not f["fixable"]:
                continue
            max_a = patcher.max_attempts(f)
            f["max_attempts"] = max_a
            tries = max_a if opts["retry"] else min(1, max_a)
            feedback = ""
            for a in range(tries):
                traj.check()
                say(f"Patcher → {f['id']} ({f['rule']}) attempt {a + 1}…")
                traj.stage = "patcher"
                prop = patcher.propose(f, a, feedback)
                if not prop:
                    break
                if opts["gate"]:
                    say(f"Verifier checking patch for {f['id']}…")
                    traj.stage = "verifier"
                    v = verifier.verify(f, prop, label=str(a + 1))
                else:
                    v = {"verdict": "UNCHECKED", "checks": {}, "reasons": [], "why": "gate disabled"}
                    traj.add(O, "decision", "accept-unchecked", {"finding": f["id"]},
                             reasoning="Gate disabled: accepting the patch without running tests or static checks.",
                             meta={"finding": f["id"]})
                f["attempts"].append({"attempt": a + 1, **prop, **v})
                if v["verdict"] in OK_VERDICTS:
                    f["patch"] = f["attempts"][-1]
                    break
                feedback = v["why"]
            if f["attempts"] and not f.get("patch") and not opts["retry"] and max_a > 1:
                traj.add(O, "decision", "no-retry", {"finding": f["id"]}, ok=False,
                         reasoning=f"Patch for {f['id']} was rejected and retry-with-feedback is off, so "
                                   f"{max_a - 1} untried strategy(ies) were never attempted.", meta={"finding": f["id"]})

        # -- gate: decide what gets posted to the PR -------------------------
        traj.stage = "gate"
        thr = opts["post_threshold"]
        for f in findings:
            if f["status"] == "dropped":
                continue
            p = f.get("patch")
            if not opts["gate"]:
                f["status"], f["decision"] = "posted", "gate disabled — posted as flagged"
            elif p and p["verdict"] == "VERIFIED":
                f["status"], f["decision"] = "posted", "bug confirmed: patch turns a failing test green"
            elif p and p["verdict"] == "SAFE":
                if f["confidence"] >= thr:
                    f["status"], f["decision"] = "posted", f"safe fix (static + tests pass), confidence {f['confidence']} ≥ {thr}"
                else:
                    f["status"], f["decision"] = "held", f"patch is safe but nothing proves the bug; confidence {f['confidence']} < {thr}"
            elif f["fixable"] and f["attempts"]:
                f["status"], f["decision"] = "held", "no patch survived verification"
            elif f["fixable"]:
                f["status"], f["decision"] = "held", "patcher could not produce a patch"
            else:
                related = verifier.related_failures(f)
                if related or f["confidence"] >= thr:
                    f["status"] = "posted"
                    f["decision"] = "comment only" + (f" — explains failing {related[0]}" if related else "")
                else:
                    f["status"], f["decision"] = "held", f"report-only, confidence {f['confidence']} < {thr}"
            traj.add(O, "decision", f["status"], {"finding": f["id"]}, reasoning=f"{f['id']} {f['rule']}: {f['decision']}",
                     meta={"finding": f["id"]})

        posted = [f for f in findings if f["status"] == "posted"]
        if not opts["gate"] and ground_truth is not None:
            # benchmark only: check ungated patches off-trajectory to measure how many were actually wrong
            real, ws.traj = ws.traj, Trajectory()
            for f in posted:
                if f.get("patch"):
                    f["patch"]["shadow_verdict"] = verifier.verify(f, f["patch"])["verdict"]
            ws.traj = real
        combined = None
        diffs = [f["patch"]["diff"] for f in posted if f.get("patch")]
        if opts["gate"] and diffs:
            say("Verifier re-testing all accepted patches together…")
            combined = verifier.verify_combined(diffs)
            traj.add("verifier", "verdict", "combined", ok=combined["ok"], reasoning=combined["why"])

        unexplained = []
        if baseline.get("ran"):
            explained = set()
            for f in posted:
                explained.update(verifier.related_failures(f))
                if f.get("patch"):
                    explained.update(f["patch"].get("fixed_tests", []))
            still_red = set(combined["remaining_failures"]) if combined and "remaining_failures" in combined \
                else {t["id"] for t in baseline.get("failing", [])}
            unexplained = [{"id": t["id"], "message": t["message"]} for t in baseline.get("failing", [])
                           if t["id"] in still_red and t["id"] not in explained]
            if unexplained:
                traj.add(O, "decision", "unexplained-ci", ok=False,
                         reasoning=f"{len(unexplained)} test(s) fail on the PR head and no finding explains them — "
                                   "flagged for a human (possible missed bug).")

        run = dict(
            id=run_id, created=time.strftime("%Y-%m-%d %H:%M:%S"), title=title or head, repo=str(src),
            base=base, head=head, base_sha=ws.merge_base, head_sha=ws.head_sha, options=opts, meta=meta or {},
            findings=[{k: v for k, v in f.items() if k != "det"} for f in findings],
            baseline={k: baseline.get(k) for k in ("ran", "passed", "failed", "reason", "missing_modules",
                                                    "unrunnable")} |
                     {"failing": [{"id": t["id"], "message": t["message"]} for t in baseline.get("failing", [])]},
            combined=combined, unexplained=unexplained,
            diff=ws.t_get_diff()[:200_000], files=ws.t_list_changed_files(),
            trajectory=traj.steps, seconds=round(time.time() - t0, 1), ground_truth=ground_truth,
            llm=llm_usage(traj.steps))
        run["review_markdown"] = render_markdown(run)
        run["evaluation"] = evaluate(run)
        if save:
            RUNS.mkdir(parents=True, exist_ok=True)
            (RUNS / f"{run_id}.json").write_text(json.dumps(run, indent=1, default=str), encoding="utf-8")
        traj.stage = "done"
        say("Done.")
        return run
    finally:
        ws.cleanup()
        if snap:
            rmtree(snap)


def llm_usage(steps) -> dict | None:
    calls = [s for s in steps if s["kind"] == "llm"]
    if not calls:
        return None
    a = [c["args"] for c in calls]

    def tot(k):
        return round(sum(x.get(k) or 0 for x in a), 1)
    return {"model": a[0].get("model"), "calls": len(calls), "errors": sum(not c["ok"] for c in calls),
            "prompt_tokens": int(tot("prompt_tokens")), "out_tokens": int(tot("out_tokens")),
            "seconds": round(sum(c["ms"] for c in calls) / 1000, 1),
            "tok_s": round(tot("out_tokens") / tot("gen_s"), 1) if tot("gen_s") else None, "cost_usd": 0}


def render_markdown(run) -> str:
    posted = [f for f in run["findings"] if f["status"] == "posted"]
    held = [f for f in run["findings"] if f["status"] == "held"]
    out = [f"## Automated review: {len(posted)} issue(s)", ""]
    if not posted:
        out.append("No issues found that passed verification. :white_check_mark:")
    for f in posted:
        badge = {"VERIFIED": "verified fix (failing test now passes)", "SAFE": "safe fix (tests + static checks pass)",
                 "UNCHECKED": "unverified patch"}.get((f.get("patch") or {}).get("verdict"), "comment")
        out += [f"### `{f['file']}:{f['line']}`: {f['title']} ({f['severity']})", "",
                f"{f['explanation']}", "", f"_{badge}_", ""]
        if f.get("patch"):
            out += ["```diff", f["patch"]["diff"].rstrip(), "```", f"> {f['patch']['rationale']}", ""]
    if held:
        out += ["<details><summary>Held for human review (" + str(len(held)) + ")</summary>", ""]
        out += [f"- `{f['file']}:{f['line']}` {f['title']}: {f['decision']}" for f in held]
        out += ["", "</details>", ""]
    if run.get("unexplained"):
        out += ["**Failing tests no finding explains:**"] + [f"- `{t['id']}`: {t['message'][:140]}" for t in run["unexplained"]]
    if run.get("combined"):
        c = run["combined"]
        if c.get("diff") and sum(1 for f in posted if f.get("patch")) > 1:
            out += ["", "<details><summary>All accepted fixes as one patch</summary>", "", "```diff",
                    c["diff"].rstrip(), "```", "", "</details>"]
        out += ["", f"_Verifier: {c['why']}_"]
    return "\n".join(out)


def review_github_pr(url: str, options=None, progress=None, traj=None, pr=None):
    """Any GitHub link (repo, PR, commit, compare, branch): clone/fetch for free, then review locally."""
    from . import github
    say = progress or (lambda s: None)
    (traj or Trajectory()).stage = "setup"
    t = github.resolve(url, say, pr=pr)
    return run_review(t["repo"], t["base"], t["head"], title=t["title"], options=options, progress=progress,
                      meta={"url": url, "github": github.parse(url)["slug"]}, traj=traj)
