"""Reviewer (scout), Patcher and Verifier agents: the deterministic, model-free parts of the team.

The Gemma-powered reviewer and patcher live in gemma.py and
share the same interfaces, so the orchestrator and verifier don't care which
engine produced a finding or a patch.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import rules
from .workspace import Workspace, make_diff


def new_finding(ws: Workspace, *, file, line, end_line=None, rule, title, explanation, severity,
                confidence, fixable, source, func="", det=None, quote=None, idx=0):
    end_line = end_line or line
    text = ws.file_text(file).split("\n") if ws.exists(file) else []
    snippet = "\n".join(text[line - 1:end_line]) if 0 < line <= len(text) else ""
    return dict(
        id=f"F{idx + 1}", file=file, line=line, end_line=end_line, rule=rule, title=title,
        explanation=explanation, severity=severity, confidence=round(float(confidence), 2),
        fixable=fixable, source=source, func=func or (rules.enclosing_function("\n".join(text), line) if text else ""),
        det=det, quote=quote if quote is not None else snippet.strip(), snippet=snippet,
        in_diff=ws.in_diff(file, line, end_line), attempts=[], status="flagged", decision="")


class HeuristicReviewer:
    name = "reviewer"

    def __init__(self, ws: Workspace):
        self.ws = ws

    def review(self, scope_to_diff: bool = True, ci=None) -> list[dict]:
        t = self.ws.traj
        t.add(self.name, "thought", reasoning="Plan: list the changed files, read the PR diff, then run the "
              "static bug detectors over each changed Python file"
              + (" and keep only issues on lines this PR added." if scope_to_diff else "."))
        files = self.ws.call(self.name, "list_changed_files")
        if isinstance(files, dict):  # tool error
            return []
        self.ws.call(self.name, "get_diff")
        findings = []
        for f in files:
            if f["status"] == "D" or not f["path"].endswith(".py"):
                continue
            self.ws.call(self.name, "read_file", path=f["path"])
            dets = self.ws.call(self.name, "analyze", path=f["path"])
            if isinstance(dets, dict):
                continue
            for d in dets:
                if scope_to_diff and not d["in_diff"]:
                    t.add(self.name, "thought", reasoning=f"Skip `{d['rule']}` at {f['path']}:{d['line']} — the line "
                          "pre-dates this PR, so it's out of scope for this review.")
                    continue
                if d["rule"] == "syntax-error":
                    fd = new_finding(self.ws, file=f["path"], line=d["line"], rule="syntax-error",
                                     title="Syntax error", explanation=d["data"]["msg"], severity="high",
                                     confidence=1.0, fixable=False, source="heuristic", idx=len(findings))
                else:
                    meta = rules.rule_meta(d["rule"])
                    title, expl = rules.describe(d)
                    fd = new_finding(self.ws, file=f["path"], line=d["line"], end_line=d["end_line"],
                                     rule=d["rule"], title=title, explanation=expl, severity=meta["severity"],
                                     confidence=meta["confidence"], fixable=meta["fixable"], source="heuristic",
                                     func=d["func"], det=d, idx=len(findings))
                findings.append(fd)
                t.add(self.name, "finding", fd["rule"], {"file": fd["file"], "line": fd["line"]},
                      fd["title"], reasoning=f"`{fd['quote']}` — {fd['explanation']}", meta={"finding": fd["id"]})
        t.add(self.name, "thought", reasoning=f"Review complete: {len(findings)} candidate issue(s).")
        return findings


class HeuristicPatcher:
    name = "patcher"

    def __init__(self, ws: Workspace):
        self.ws = ws

    def max_attempts(self, finding) -> int:
        return rules.n_strategies(finding["rule"]) if finding.get("det") else 0

    def propose(self, finding: dict, attempt: int, feedback: str = "") -> dict | None:
        t = self.ws.traj
        if feedback:
            t.add(self.name, "thought", reasoning=f"Verifier rejected attempt {attempt}: {feedback} "
                  f"→ switching to fix strategy #{attempt + 1}.", meta={"finding": finding["id"]})
        self.ws.call(self.name, "read_file", path=finding["file"],
                     start=max(1, finding["line"] - 5), end=finding["end_line"] + 5)
        src = self.ws.file_text(finding["file"])
        fixed = rules.apply_fix(finding["det"], src, strategy=attempt)
        if not fixed:
            t.add(self.name, "patch", finding["rule"], ok=False, reasoning="No fix strategy left for this rule.",
                  meta={"finding": finding["id"], "attempt": attempt + 1})
            return None
        new, why = fixed
        diff = make_diff(finding["file"], src, new)
        t.add(self.name, "patch", finding["rule"], {"file": finding["file"], "strategy": attempt + 1},
              f"{diff.count(chr(10))} diff lines", reasoning=why,
              meta={"finding": finding["id"], "attempt": attempt + 1, "diff": diff})
        return {"diff": diff, "rationale": why, "strategy": attempt + 1}


class Verifier:
    """Gate: a patch only counts if it applies, compiles, resolves the finding,
    adds no new issues and doesn't break any test that passed before."""
    name = "verifier"

    def __init__(self, ws: Workspace):
        self.ws = ws
        self.baseline: dict = {"ran": False}
        self._orig_static: dict[str, set] = {}

    def run_baseline(self):
        self.ws.traj.add(self.name, "thought", reasoning="Run the test suite on the unpatched PR head first, so "
                         "every candidate patch is judged against a baseline.")
        res = self.ws.call(self.name, "run_tests")
        self.baseline = res if isinstance(res, dict) and res.get("ran") else {"ran": False, **(res or {})}
        return self.baseline

    def related_failures(self, finding) -> list[str]:
        if not self.baseline.get("ran"):
            return []
        base = Path(finding["file"]).name
        out = []
        for f in self.baseline.get("failing", []):
            tr = f["trace"] + "\n" + f["message"]
            hit = any(re.search(rf"(?<![\w.-]){re.escape(base)}:{n}\b", tr)
                      for n in range(finding["line"], finding["end_line"] + 1))
            if not hit and finding.get("func"):
                hit = re.search(rf"\b{re.escape(finding['func'])}\b", tr) is not None
            if hit:
                out.append(f["id"])
        return out

    def _orig(self, path):
        if path not in self._orig_static:
            src = self.ws.file_text(path)
            self._orig_static[path] = {(d["rule"], src.split("\n")[d["line"] - 1].strip())
                                       for d in rules.analyze(src)} if path.endswith(".py") else set()
        return self._orig_static[path]

    def verify(self, finding: dict, proposal: dict, label: str = "") -> dict:
        ws, n = self.ws, self.name
        checks = dict(applies=False, compiles=None, no_new_issues=None, resolved=None,
                      no_regression=None, fixes_failing_test=None)
        reasons, detail = [], {}
        orig = self._orig(finding["file"])
        ws.call(n, "reset")
        res = ws.call(n, "apply_patch", diff=proposal["diff"])
        if res.get("error"):
            reasons.append(res["error"])
        else:
            checks["applies"] = True
            sc = ws.call(n, "static_check", paths=[finding["file"]])
            checks["compiles"] = not sc.get("compile_errors")
            if not checks["compiles"]:
                reasons.append("patched file has a syntax error: " + "; ".join(sc["compile_errors"]))
            after = sc.get("detections", {}).get(finding["file"], [])
            new_issues = [d for d in after if (d["rule"], d["text"]) not in orig]
            checks["no_new_issues"] = not new_issues
            if new_issues:
                reasons.append("patch introduces new issue(s): " + ", ".join(f"{d['rule']}@{d['line']}" for d in new_issues))
            if finding["rule"] in rules.RULES:
                still = [d for d in after if d["rule"] == finding["rule"] and abs(d["line"] - finding["line"]) <= 3]
                checks["resolved"] = not still
                if still:
                    reasons.append("static re-check still reports the same issue")
            if self.baseline.get("ran") and checks["compiles"]:
                tests = ws.call(n, "run_tests")
                after_t = tests.get("tests", {})
                before_t = self.baseline.get("tests", {})
                regress = [k for k, v in before_t.items() if v == "passed" and after_t.get(k) != "passed"]
                fixed = [k for k, v in before_t.items() if v == "failed" and after_t.get(k) == "passed"]
                related = self.related_failures(finding)
                still_red = [k for k in related if after_t.get(k) != "passed"]
                checks["no_regression"] = not regress
                checks["fixes_failing_test"] = bool(fixed)
                detail.update(regressions=regress, fixed_tests=fixed, related_failing=related)
                if regress:
                    reasons.append("breaks previously passing test(s): " + ", ".join(regress))
                if still_red:
                    msgs = {f["id"]: f["message"] for f in tests.get("failing", [])}
                    reasons.append("related failing test still fails: " +
                                   "; ".join(f"{k} ({msgs.get(k, '')[:120]})" for k in still_red))
        bad = (not checks["applies"] or checks["compiles"] is False or checks["no_new_issues"] is False
               or checks["resolved"] is False or checks["no_regression"] is False or
               any(r.startswith("related failing") for r in reasons))
        verdict = "REJECTED" if bad else ("VERIFIED" if checks["fixes_failing_test"] else "SAFE")
        ws.call(n, "reset")
        why = "; ".join(reasons) if reasons else (
            "turns failing test(s) green: " + ", ".join(detail.get("fixed_tests", [])) if verdict == "VERIFIED"
            else "applies cleanly, compiles, resolves the finding, no test regressions")
        ws.traj.add(n, "verdict", verdict, {"finding": finding["id"], "attempt": label},
                    checks, ok=verdict != "REJECTED", reasoning=why, meta={"finding": finding["id"], **detail})
        return {"verdict": verdict, "checks": checks, "reasons": reasons, "why": why, **detail}

    def verify_combined(self, file_diffs: list[str]) -> dict:
        """Apply every accepted patch together and re-run the suite."""
        ws, n = self.ws, self.name
        ws.call(n, "reset")
        m = ws.call(n, "merge_patches", diffs=file_diffs)
        if m.get("error"):
            ws.call(n, "reset")
            return {"ok": False, "why": "accepted patches conflict when combined: " + m["error"]}
        sc = ws.call(n, "static_check", paths=m["files"])
        tests = ws.call(n, "run_tests") if self.baseline.get("ran") and not sc["compile_errors"] else {"ran": False}
        ws.call(n, "reset")
        if sc["compile_errors"]:
            return {"ok": False, "diff": m["diff"], "why": "combined patch fails to compile: " + "; ".join(sc["compile_errors"])}
        if not tests.get("ran"):
            return {"ok": True, "diff": m["diff"], "why": "all accepted patches combine cleanly and compile (no test suite)"}
        before = self.baseline.get("tests", {})
        regress = [k for k, v in before.items() if v == "passed" and tests["tests"].get(k) != "passed"]
        return {"ok": not regress, "diff": m["diff"], "passed": tests["passed"], "failed": tests["failed"],
                "why": "all accepted patches together: %d passed, %d failed" % (tests["passed"], tests["failed"])
                + (f"; regressions: {regress}" if regress else ""), "remaining_failures": [f["id"] for f in tests["failing"]]}
