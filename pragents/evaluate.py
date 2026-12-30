"""Trajectory evaluation.

Scores every step an agent took — not just the final answer:
  * tool calls  — succeeded? valid args? redundant repeat of an earlier read?
  * reasoning   — is each finding grounded (quote matches code) and in scope (on a changed line)?
  * patches     — applies / compiles & adds no issues / resolves the finding / no test regressions
and tags each problem with a failure mode so you can see *why* runs fail.
"""
from __future__ import annotations

import json
from collections import Counter

READ_ONLY = {"list_changed_files", "get_diff", "read_file", "search_code", "analyze"}

FAILURE_MODES = {
    "tool_error": "A tool call failed (bad args, missing file, git error).",
    "redundant_tool_call": "Agent repeated an identical read-only call — wasted steps.",
    "hallucinated_location": "Finding quotes code that isn't at the cited location.",
    "out_of_scope_finding": "Finding is on a line the PR didn't touch (pre-existing code).",
    "no_patch_produced": "Patcher could not produce a patch for a fixable finding.",
    "patch_apply_failure": "Proposed diff does not apply to the PR head.",
    "broken_patch": "Patched file fails to compile or introduces a new issue.",
    "unresolved_finding": "Patch applied but the issue (or its failing test) is still there.",
    "test_regression": "Patch breaks a test that passed before.",
    "gave_up_early": "Patch rejected and untried fix strategies remained (no retry with feedback).",
    "unverified_claim_posted": "Finding/patch posted to the PR without passing verification.",
    "unexplained_ci_failure": "Tests fail on the PR head but no finding explains them (likely missed bug).",
    "llm_error": "A call to the local model failed (Ollama down, timeout, bad output).",
    "turn_budget_exhausted": "The reviewer used every turn without closing its review.",
}


def _patch_score(checks: dict) -> float:
    parts = [
        checks.get("applies") is True,
        checks.get("compiles") is not False and checks.get("no_new_issues") is not False and checks.get("applies") is True,
        checks.get("resolved") is not False and checks.get("applies") is True,
        checks.get("no_regression") is not False and checks.get("applies") is True,
    ]
    return round(sum(parts) / 4, 2)


def evaluate(run: dict) -> dict:
    steps = run["trajectory"]
    fmap = {f["id"]: f for f in run["findings"]}
    modes: list[dict] = []

    def mode(name, step=None, detail=""):
        modes.append({"mode": name, "step": step, "detail": detail})

    seen = set()
    for s in steps:
        score = None
        if s["kind"] == "tool":
            key = (s["name"], json.dumps(s["args"], sort_keys=True, default=str))
            if not s["ok"]:
                score = 0.0
                mode("tool_error", s["i"], f"{s['name']}: {str(s['result'])[:120]}")
            elif s["name"] in READ_ONLY and key in seen:
                score = 0.5
                mode("redundant_tool_call", s["i"], s["name"])
            else:
                score = 1.0
            if s["name"] in READ_ONLY:
                seen.add(key)
        elif s["kind"] == "llm":
            if not s["ok"]:
                mode("llm_error", s["i"], str(s["result"])[:120])
        elif s["kind"] == "thought" and s["meta"].get("turn_budget"):
            mode("turn_budget_exhausted", s["i"], s["agent"])
        elif s["kind"] == "finding":
            f = fmap.get(s["meta"].get("finding"), {})
            grounding = 0.0 if not f.get("grounded") else 0.4 if f.get("relocated") else 0.6
            score = grounding + (0.4 if f.get("in_diff") else 0.0)
            if not f.get("grounded"):
                mode("hallucinated_location", s["i"], f"{f.get('file')}:{f.get('line')}")
            if not f.get("in_diff"):
                mode("out_of_scope_finding", s["i"], f"{f.get('file')}:{f.get('line')} {f.get('rule')}")
        elif s["kind"] == "patch":
            f = fmap.get(s["meta"].get("finding"), {})
            if not s["ok"]:
                score = 0.0
                mode("no_patch_produced", s["i"], f.get("id", ""))
            else:
                att = next((a for a in f.get("attempts", []) if a["attempt"] == s["meta"].get("attempt")), None)
                if att is None or att["verdict"] == "UNCHECKED":
                    score = 0.5  # validity unknown
                else:
                    c = att["checks"]
                    score = _patch_score(c)
                    if not c.get("applies"):
                        mode("patch_apply_failure", s["i"], f["id"])
                    elif c.get("compiles") is False or c.get("no_new_issues") is False:
                        mode("broken_patch", s["i"], f["id"])
                    elif c.get("no_regression") is False:
                        mode("test_regression", s["i"], f["id"])
                    elif att["verdict"] == "REJECTED":
                        mode("unresolved_finding", s["i"], f"{f['id']}: {att['why'][:140]}")
        s["score"] = score

    for f in run["findings"]:
        if f["attempts"] and not f.get("patch") and len(f["attempts"]) < f.get("max_attempts", 0):
            mode("gave_up_early", None, f"{f['id']} tried {len(f['attempts'])}/{f['max_attempts']} strategies")
        p = f.get("patch")
        if f["status"] == "posted" and (p and p["verdict"] == "UNCHECKED" or
                                        (not p and run["options"].get("gate") is False)):
            mode("unverified_claim_posted", None, f"{f['id']} {f['rule']}")
    for t in run.get("unexplained", []):
        mode("unexplained_ci_failure", None, t["id"])

    scored = [s for s in steps if s.get("score") is not None]

    def avg(xs):
        return round(sum(xs) / len(xs), 3) if xs else None

    by_agent = {}
    for a in sorted({s["agent"] for s in scored}):
        by_agent[a] = avg([s["score"] for s in scored if s["agent"] == a])
    by_kind = {k: avg([s["score"] for s in scored if s["kind"] == k]) for k in ("tool", "finding", "patch")}

    fs = run["findings"]
    attempts = [a for f in fs for a in f["attempts"]]
    patched = [f for f in fs if f.get("patch")]
    tools = [s for s in steps if s["kind"] == "tool"]
    return {
        "score": avg([s["score"] for s in scored]),
        "by_agent": by_agent,
        "by_kind": {"tool_calls": by_kind["tool"], "reasoning": by_kind["finding"], "patch_validity": by_kind["patch"]},
        "failure_modes": dict(Counter(m["mode"] for m in modes)),
        "failures": modes,
        "metrics": {
            "steps": len(steps), "tool_calls": len(tools), "tool_errors": sum(not s["ok"] for s in tools),
            "flagged": len(fs), "posted": sum(f["status"] == "posted" for f in fs),
            "held": sum(f["status"] == "held" for f in fs), "dropped": sum(f["status"] == "dropped" for f in fs),
            "patch_attempts": len(attempts),
            "verified": sum(a["verdict"] == "VERIFIED" for a in attempts),
            "safe": sum(a["verdict"] == "SAFE" for a in attempts),
            "rejected": sum(a["verdict"] == "REJECTED" for a in attempts),
            "first_try_fix_rate": avg([1.0 if f["patch"]["attempt"] == 1 else 0.0 for f in patched]),
            "seconds": run.get("seconds"),
        },
    }
