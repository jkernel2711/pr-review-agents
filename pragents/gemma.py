"""Gemma engine: the Reviewer and Patcher agents run on a local Gemma model served by Ollama.

Free, offline, no API key: nothing leaves the machine.

  * Scout first. The deterministic AST rules (rules.py) run before the model and their hits are handed to it,
    so Gemma spends its tokens on what rules can't see (logic errors, wrong boundaries, contradicted docstrings).
  * The reviewer is a real tool-calling agent (Ollama native tools), seeded with an annotated diff and the CI
    failures so it usually needs one or two turns.
  * The patcher answers in a JSON schema (Ollama structured outputs), sees only a window around the bug, and gets
    the Verifier's rejection reason on every retry. Rule findings use the deterministic fix first, then Gemma.
  * Model findings are capped below the posting threshold, so a Gemma claim only reaches the PR when the Verifier
    proves it (its patch turns a failing test green). The gate absorbs the model's false positives.

Everything Gemma streams is mirrored into Trajectory.live, which the dashboard shows as it is typed.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import rules
from .agents import HeuristicPatcher, HeuristicReviewer, new_finding
from .workspace import Workspace, make_diff

HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
if not HOST.startswith("http"):
    HOST = "http://" + HOST
SETTINGS_FILE = Path(__file__).resolve().parent.parent / "data" / "settings.json"
DEFAULT_SETTINGS = {"model": "", "think": False, "num_ctx": 8192, "temperature": 0.1, "max_turns": 6,
                    "keep_alive": "10m"}  # 16 GB of memory: don't hold it for long when idle
DEFAULT_MODEL = "gemma4:26b-nvfp4"
PREFERRED = [DEFAULT_MODEL]  # then any other installed Gemma
CODE_EXT = (".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rb", ".rs", ".c", ".cc", ".cpp", ".h",
            ".cs", ".php", ".kt", ".swift", ".scala", ".sh")
TEST_RE = re.compile(r"(^|/)(tests?/|test_[^/]*$|[^/]*_test\.[a-z]+$|conftest\.py$)")
MAX_CONF = 0.75  # below the 0.8 post threshold: only test-proven Gemma findings get posted
DIFF_BUDGET = 9000  # chars of annotated diff in the first prompt (~2.5k tokens)


# ----------------------------------------------------------------------------- settings & Ollama status
def settings() -> dict:
    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        s = {}
    out = {**DEFAULT_SETTINGS, **{k: v for k, v in s.items() if k in DEFAULT_SETTINGS}}
    if os.environ.get("PRAGENTS_MODEL"):
        out["model"] = os.environ["PRAGENTS_MODEL"]
    return out


def save_settings(new: dict) -> dict:
    cur = settings()
    for k, v in new.items():
        if k not in DEFAULT_SETTINGS:
            continue
        if k == "think":
            v = bool(v)
        elif k in ("num_ctx", "max_turns"):
            v = max(2 if k == "max_turns" else 2048, min(int(v), 12 if k == "max_turns" else 32768))
        elif k == "temperature":
            v = max(0.0, min(float(v), 1.0))
        else:
            v = str(v)
        cur[k] = v
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(cur, indent=1), encoding="utf-8")
    return cur


def _get(path, timeout=3):
    with urllib.request.urlopen(HOST + path, timeout=timeout) as r:
        return json.loads(r.read())


def _post(path, body, timeout=600):
    req = urllib.request.Request(HOST + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def installed() -> list[dict]:
    try:
        return [{"name": m["name"], "size_gb": round(m.get("size", 0) / 1e9, 1),
                 "family": (m.get("details") or {}).get("family", ""),
                 "params": (m.get("details") or {}).get("parameter_size", "")}
                for m in _get("/api/tags").get("models", [])
                if "gemma" in m["name"].lower() and "embed" not in m["name"]]
    except (OSError, ValueError, urllib.error.URLError):
        return []


def pick_model(names: list[str] | None = None) -> str | None:
    names = [m["name"] for m in installed()] if names is None else names
    want = settings()["model"]
    if want and (want in names or f"{want}:latest" in names):
        return want
    for m in PREFERRED:
        if m in names:
            return m
    return (names or [None])[0]


def status() -> dict:
    models = installed()
    names = [m["name"] for m in models]
    up = bool(models)
    if not up:
        try:
            _get("/api/version")
            up = True
        except (OSError, ValueError, urllib.error.URLError):
            pass
    loaded = []
    if up:
        try:
            loaded = [m["name"] for m in _get("/api/ps").get("models", [])]
        except (OSError, ValueError, urllib.error.URLError):
            pass
    model = pick_model(names)
    return {"server": up, "host": HOST, "models": models, "model": model, "ready": bool(model),
            "loaded": model in loaded if model else False, "settings": settings()}


def warmup(model: str | None = None) -> dict:
    """Load the model into memory now, so the first review doesn't pay the 5–10 s load."""
    model = model or pick_model()
    if not model:
        return {"ok": False, "error": "no model installed"}
    t0 = time.time()
    try:
        s = settings()  # same num_ctx as chat(), or Ollama loads the model with a smaller default context
        _post("/api/generate", {"model": model, "prompt": "", "keep_alive": s["keep_alive"],
                                "options": {"num_ctx": s["num_ctx"]}}, timeout=180)
    except (OSError, ValueError, urllib.error.URLError) as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "model": model, "seconds": round(time.time() - t0, 1)}


# ----------------------------------------------------------------------------- streaming chat
class BadToolCall(RuntimeError):
    """The model wrote a tool call Ollama can't parse. Repeating the same request tends to fail the same way."""


def chat(model: str, messages: list[dict], *, tools=None, schema=None, traj=None, agent="", task="",
         max_tokens=1200) -> dict:
    """Streamed /api/chat. Mirrors tokens into traj.live and honours traj.cancelled.
    Returns {content, thinking, tool_calls, stats}."""
    s = settings()
    body = {"model": model, "messages": messages, "stream": True, "keep_alive": s["keep_alive"],
            "options": {"temperature": s["temperature"], "num_ctx": s["num_ctx"], "num_predict": max_tokens}}
    if s["think"]:
        body["think"] = True
    else:
        body["think"] = False
    if tools:
        body["tools"] = tools
    if schema:
        body["format"] = schema
    content, thinking, calls, final = [], [], [], {}
    live = {"agent": agent, "task": task, "model": model, "text": "", "thinking": "", "phase": "reading prompt",
            "started": time.time(), "tokens": 0, "tools": bool(tools),
            "est_prompt": int(sum(len(str(m.get("content") or "")) for m in messages) / 3.6 + (300 if tools else 0))}
    if traj is not None:
        traj.live = live
    t0 = time.time()
    u = urllib.parse.urlsplit(HOST)
    payload = json.dumps(body).encode()
    for attempt in range(2):  # Ollama sometimes 500s while (re)loading a model
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=1800)
        try:
            conn.connect()
            if traj is not None:  # the Stop button cuts this socket, and Ollama stops generating at once
                traj.abort = conn.sock.shutdown
                if traj.cancelled:
                    break
            conn.request("POST", "/api/chat", payload, {"Content-Type": "application/json"})
            r = conn.getresponse()
            if r.status >= 400:
                msg = r.read()[:200].decode(errors="replace")
                if tools and "tool call" in msg:
                    raise BadToolCall(f"Ollama HTTP {r.status}: {msg}")
                if r.status < 500 or attempt:
                    raise RuntimeError(f"Ollama HTTP {r.status}: {msg}")
                time.sleep(3)
                continue
            for raw in r:
                if traj is not None and traj.cancelled:
                    break
                if not raw.strip():
                    continue
                ev = json.loads(raw)
                if ev.get("error") and tools and "tool call" in str(ev["error"]):
                    raise BadToolCall(ev["error"])
                if ev.get("error"):
                    raise RuntimeError(ev["error"])
                m = ev.get("message") or {}
                if m.get("thinking"):
                    thinking.append(m["thinking"])
                    live.update(thinking="".join(thinking)[-4000:], phase="thinking")
                    live["tokens"] += 1
                if m.get("content"):
                    content.append(m["content"])
                    live.update(text="".join(content)[-4000:], phase="writing")
                    live["tokens"] += 1
                if m.get("tool_calls"):
                    calls.extend(m["tool_calls"])
                    live.update(phase="calling " + ", ".join(c["function"]["name"] for c in m["tool_calls"]))
                if ev.get("done"):
                    final = ev
            break
        except (OSError, ValueError, http.client.HTTPException):
            if traj is not None and traj.cancelled:
                break
            raise
        finally:
            conn.close()
    if traj is not None:
        traj.live = {}
        traj.abort = None
        traj.check()
    ns = 1e9
    stats = {"prompt_tokens": final.get("prompt_eval_count", 0), "out_tokens": final.get("eval_count", 0),
             "prompt_s": round(final.get("prompt_eval_duration", 0) / ns, 1),
             "gen_s": round(final.get("eval_duration", 0) / ns, 1), "wall_s": round(time.time() - t0, 1)}
    stats["tok_s"] = round(stats["out_tokens"] / stats["gen_s"], 1) if stats["gen_s"] else None
    return {"content": "".join(content), "thinking": "".join(thinking), "tool_calls": calls, "stats": stats}


def parse_json(text: str):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                pass
    return None


# ----------------------------------------------------------------------------- prompt building
def annotated_diff(ws: Workspace, path: str, context=3) -> str:
    """Hunks of one file at PR head with real line numbers: '+' = added by the PR, '-' = removed."""
    text = ws.file_text(path).split("\n")
    added = ws._added.get(path, set())
    if not added:
        return ""
    keep = sorted({n for a in added for n in range(max(1, a - context), min(len(text), a + context) + 1)})
    out, prev = [], 0
    for n in keep:
        if prev and n != prev + 1:
            out.append("  ····")
        out.append(f"{'+' if n in added else ' '}{n:>4}| {text[n - 1]}")
        prev = n
    return "\n".join(out)


def _window(src: str, line: int, end: int, radius=18) -> str:
    lines = src.split("\n")
    lo, hi = max(1, line - radius), min(len(lines), end + radius)
    return "\n".join(f"{n:>4}| {lines[n - 1]}" for n in range(lo, hi + 1))


def _tool(name, desc, props, required):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required}}}


REVIEW_TOOLS = [
    _tool("read_file", "Read lines of a file at PR head (max 80 lines per call).",
          {"path": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}}, ["path"]),
    _tool("search_code", "Regex search over the repo. Returns path:line:text rows.",
          {"pattern": {"type": "string"}}, ["pattern"]),
    _tool("report_finding", "Report ONE real bug on a '+' line. quote = exact code of that line.",
          {"file": {"type": "string"}, "line": {"type": "integer"}, "quote": {"type": "string"},
           "title": {"type": "string"}, "explanation": {"type": "string"},
           "severity": {"type": "string", "enum": ["low", "medium", "high"]},
           "confidence": {"type": "number"}}, ["file", "line", "quote", "title", "explanation"]),
    _tool("finish_review", "Call once when done (also when there are no bugs).",
          {"summary": {"type": "string"}}, ["summary"]),
]

REVIEW_SYSTEM = """You are the Reviewer agent of a pull-request review team. Find REAL bugs that this PR adds
(lines marked '+'): wrong logic, wrong comparison or boundary, off-by-one, code that contradicts its docstring or
the tests, crashes, wrong return values. Failing CI tests are strong evidence — explain them.
Never report style, naming, docs, type hints, or unchanged lines. Do not repeat issues the static detectors found.
Each bug: call report_finding with the exact line number and quote. Then call finish_review.
A Verifier will test every claim, so precision beats volume."""

PATCH_SYSTEM = """You are the Patcher agent. Fix ONE bug with the smallest correct edit.
Replace lines start_line..end_line (inclusive, numbers as shown) with `replacement`: full lines of code with the
original indentation, no line numbers, no markdown. Keep the code's style. If the Verifier rejected an earlier
attempt, fix exactly what it complained about."""

PATCH_SCHEMA = {"type": "object", "properties": {
    "start_line": {"type": "integer"}, "end_line": {"type": "integer"},
    "replacement": {"type": "string"}, "rationale": {"type": "string"}},
    "required": ["start_line", "end_line", "replacement", "rationale"]}

# the same report as REVIEW_TOOLS' report_finding, for when the model garbles a tool call
REVIEW_SCHEMA = {"type": "object", "properties": {"findings": {"type": "array", "items": next(
    x["function"]["parameters"] for x in REVIEW_TOOLS if x["function"]["name"] == "report_finding")}},
    "required": ["findings"]}


def _kebab(s):
    s = re.sub(r"[^a-z0-9]+", "-", str(s or "").lower()).strip("-")
    return s[:40] or "logic-error"


class _GemmaAgent:
    def __init__(self, ws: Workspace, model: str):
        self.ws, self.model = ws, model

    def _chat(self, messages, task, **kw):
        t0 = time.time()
        try:
            try:
                out = chat(self.model, messages, traj=self.ws.traj, agent=self.name, task=task, **kw)
            except BadToolCall:
                self.ws.traj.add(self.name, "thought", reasoning="Gemma wrote a malformed tool call; "
                                 "asking for the findings as structured JSON instead.")
                out = chat(self.model, messages, traj=self.ws.traj, agent=self.name, task=task,
                           **{**kw, "tools": None, "schema": REVIEW_SCHEMA})
            ok = True
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "Cancelled":
                raise
            out, ok = {"error": str(e), "stats": {}, "content": "", "tool_calls": [], "thinking": ""}, False
        st = out["stats"]
        shown = out.get("error") or (out["content"].strip()[:300] or
                                     ", ".join(c["function"]["name"] for c in out["tool_calls"]) or "(empty)")
        self.ws.traj.add(self.name, "llm", task, {"model": self.model, **st}, shown, ok,
                         reasoning=out.get("thinking", "")[-1500:], ms=int((time.time() - t0) * 1000))
        return out if ok else None


class GemmaReviewer(_GemmaAgent):
    name = "reviewer"

    def review(self, scope_to_diff: bool = True, ci=None) -> list[dict]:
        ws, t = self.ws, self.ws.traj
        self.ws.traj.stage = "scout"
        findings = HeuristicReviewer(ws).review(scope_to_diff)  # Scout: deterministic AST detectors
        t.check()
        self.ws.traj.stage = "reviewer"
        files = ws.t_list_changed_files()
        code = [f for f in files if f["status"] != "D" and f["path"].endswith(CODE_EXT) and f["added_lines"]]
        targets = [f for f in code if not TEST_RE.search(f["path"])]
        tests = [f for f in code if TEST_RE.search(f["path"])]
        if not targets:
            t.add(self.name, "thought", reasoning="No changed source files for Gemma to review.")
            return findings
        failing = (ci or {}).get("failing", []) if (ci or {}).get("ran") else []
        parts, budget = [], DIFF_BUDGET
        for f in targets + tests:  # source first; tests are evidence and get whatever budget is left
            block = annotated_diff(ws, f["path"])
            label = " (TEST — evidence, don't review)" if f in tests else ""
            if len(block) > budget:
                block = block[:max(0, budget)] + "\n  … (truncated — use read_file)"
            if budget <= 200:
                parts.append(f"### {f['path']}{label}: {f['added_lines']} added lines (use read_file)")
                continue
            parts.append(f"### {f['path']}{label}\n{block}")
            budget -= len(block)
        ci_txt = ("\n".join(f"- {x['id']}: {x['message'][:180]}" for x in failing[:8]) if failing
                  else "all tests pass" if (ci or {}).get("ran") else "no test suite")
        known = "\n".join(f"- {x['file']}:{x['line']} {x['rule']}" for x in findings) or "- none"
        user = (f"Changed files: {', '.join(f['path'] + ' (' + f['status'] + ')' for f in files)}\n\n"
                f"CI on PR head:\n{ci_txt}\n\nStatic detectors already reported:\n{known}\n\n"
                f"Annotated diff (number = line at PR head, '+' = added by this PR):\n\n" + "\n\n".join(parts))
        t.add(self.name, "thought", reasoning=f"Scout (AST rules) found {len(findings)} issue(s). Handing Gemma "
              f"({self.model}) the annotated diff of {len(targets)} source file(s), {len(failing)} failing test(s) "
              f"and the scout's hits, so it hunts for what rules can't see.")

        msgs = [{"role": "system", "content": REVIEW_SYSTEM}, {"role": "user", "content": user}]
        model_findings: list[dict] = []
        reads = 0
        nudged = False
        for turn in range(settings()["max_turns"]):
            out = self._chat(msgs, f"review turn {turn + 1}", tools=REVIEW_TOOLS)
            if out is None:
                break
            if out["content"].strip():
                t.add(self.name, "thought", reasoning=out["content"].strip()[:1500])
            msgs.append({"role": "assistant", "content": out["content"], "tool_calls": out["tool_calls"]})
            if not out["tool_calls"]:
                # small models sometimes answer in prose/JSON instead of calling tools
                j = parse_json(out["content"]) if "{" in out["content"] else None
                for item in (j or {}).get("findings", []) if isinstance(j, dict) else []:
                    if isinstance(item, dict):
                        self._report(item, findings, model_findings, scope_to_diff)
                if j or nudged:
                    break
                nudged = True
                msgs.append({"role": "user", "content": "Use the tools: report_finding for each real bug, then "
                             "finish_review. If there are no bugs, call finish_review."})
                continue
            done = False
            gathered = False
            for c in out["tool_calls"]:
                fn, args = c["function"]["name"], c["function"].get("arguments") or {}
                if isinstance(args, str):
                    args = parse_json(args) or {}
                if fn == "report_finding":
                    res = self._report(args, findings, model_findings, scope_to_diff)
                elif fn == "finish_review":
                    res, done = "review closed", True
                    t.add(self.name, "thought", reasoning="Gemma: " + str(args.get("summary", ""))[:600])
                elif fn in ("read_file", "search_code"):
                    reads += 1
                    gathered = True
                    if fn == "read_file":
                        p = self._path(args.get("path", ""))
                        s = int(args.get("start") or 1)
                        e = min(int(args.get("end") or s + 79), s + 79)
                        r = ws.call(self.name, "read_file", path=p, start=s, end=e)
                    else:
                        r = ws.call(self.name, "search_code", pattern=str(args.get("pattern", "")))
                    res = r["error"] if isinstance(r, dict) and "error" in r else str(r)[:3500]
                else:
                    res = f"unknown tool {fn}"
                    t.add(self.name, "tool", fn, args, res, ok=False)
                msgs.append({"role": "tool", "content": str(res), "tool_name": fn})
            if done:
                break
            if not gathered:
                # it only reported findings and asked for nothing new; another turn just to hear
                # "finish_review" is wasted time, so close the review here
                t.add(self.name, "thought", reasoning="Gemma reported its findings without asking for more context; "
                      "closing the review (saves a full model turn).")
                break
        else:
            t.add(self.name, "thought", ok=False, reasoning=f"Turn budget ({settings()['max_turns']}) used up "
                  "before Gemma called finish_review.", meta={"turn_budget": True})
        t.add(self.name, "thought", reasoning=f"Review complete: {len(findings)} candidate issue(s) "
              f"({len(model_findings)} from Gemma, {reads} extra read(s)).")
        return findings

    def _path(self, p):
        p = str(p).replace("\\", "/").lstrip("./")
        if self.ws.exists(p):
            return p
        for f in self.ws._added:  # model wrote just the basename
            if f.endswith("/" + p) or Path(f).name == Path(p).name:
                return f
        return p

    def _report(self, a, findings, model_findings, scope_to_diff):
        t = self.ws.traj
        path = self._path(a.get("file") or (findings[0]["file"] if findings else ""))
        try:
            line = int(a.get("line"))
        except (TypeError, ValueError):
            return "error: line must be an integer"
        if not self.ws.exists(path):
            return f"error: {path} does not exist"
        if any(x["file"] == path and abs(x["line"] - line) <= 1 for x in findings):
            return "duplicate: already reported. Do NOT report it again; report a different bug or call finish_review."
        try:
            conf = float(a.get("confidence") or 0.6)
        except (TypeError, ValueError):
            conf = 0.6
        rule = _kebab(a.get("rule")) if a.get("rule") else "logic-error"
        if rule not in rules.RULES and not rule.endswith("error") and rule not in ("off-by-one", "wrong-comparison"):
            rule = "logic-error"
        sev = a.get("severity") if a.get("severity") in ("low", "medium", "high") else "medium"
        fd = new_finding(self.ws, file=path, line=line, rule=rule, title=str(a.get("title") or "Possible bug")[:120],
                         explanation=str(a.get("explanation") or "")[:800], severity=sev,
                         confidence=min(MAX_CONF, max(0.0, conf)), fixable=True, source=f"gemma:{self.model}",
                         quote=str(a.get("quote") or ""), idx=len(findings))
        if scope_to_diff and not fd["in_diff"]:
            t.add(self.name, "thought", reasoning=f"Discarded Gemma finding at {path}:{line}: not a line this PR added.")
            return "not recorded: that line is not changed by this PR"
        findings.append(fd)
        model_findings.append(fd)
        t.add(self.name, "finding", fd["rule"], {"file": path, "line": line}, fd["title"],
              reasoning=f"`{fd['quote']}` — {fd['explanation']}", meta={"finding": fd["id"], "source": "gemma"})
        return f"recorded {fd['id']}"


class GemmaPatcher(_GemmaAgent):
    name = "patcher"

    def __init__(self, ws, model, verifier=None):
        super().__init__(ws, model)
        self.rules = HeuristicPatcher(ws)
        self.verifier = verifier

    def max_attempts(self, finding) -> int:
        # rule findings: every deterministic strategy, then one Gemma attempt; Gemma findings: 3 Gemma attempts
        return self.rules.max_attempts(finding) + 1 if finding.get("det") else 3

    def propose(self, finding: dict, attempt: int, feedback: str = "") -> dict | None:
        if finding.get("det") and attempt < self.rules.max_attempts(finding):
            return self.rules.propose(finding, attempt, feedback)
        ws, t, path = self.ws, self.ws.traj, finding["file"]
        if not ws.exists(path):
            return None
        if feedback:
            t.add(self.name, "thought", reasoning=f"Verifier rejected attempt {attempt}: {feedback[:300]} → asking "
                  "Gemma for a different fix with that feedback.", meta={"finding": finding["id"]})
        src = ws.file_text(path)
        ws.call(self.name, "read_file", path=path, start=max(1, finding["line"] - 18), end=finding["end_line"] + 18)
        evidence = ""
        if self.verifier is not None:
            rel = self.verifier.related_failures(finding)
            msgs = {f["id"]: f["message"] for f in self.verifier.baseline.get("failing", [])}
            if rel:
                evidence = "\nFailing tests this should fix:\n" + "\n".join(f"- {r}: {msgs.get(r, '')[:200]}" for r in rel[:4])
        user = (f"Bug in {path} line {finding['line']}: {finding['title']}\n{finding['explanation']}\n{evidence}\n\n"
                f"{path}:\n{_window(src, finding['line'], finding['end_line'])}"
                + (f"\n\nYour previous fix was REJECTED: {feedback[:600]}\nTry a different fix." if feedback else ""))
        out = self._chat([{"role": "system", "content": PATCH_SYSTEM}, {"role": "user", "content": user}],
                         f"patch {finding['id']} (try {attempt + 1})", schema=PATCH_SCHEMA, max_tokens=700)
        j = parse_json(out["content"]) if out else None
        lines = src.split("\n")
        try:
            s, e = int(j["start_line"]), int(j["end_line"])
            if s > e:
                s, e = e, s
            if not (1 <= s <= e <= len(lines)):
                raise ValueError
            repl = self._clean(str(j["replacement"]), lines[s - 1])
        except (KeyError, TypeError, ValueError):
            t.add(self.name, "patch", finding["rule"], ok=False, reasoning="Gemma returned no usable edit.",
                  meta={"finding": finding["id"], "attempt": attempt + 1})
            return None
        new = "\n".join(lines[:s - 1] + repl + lines[e:])
        diff = make_diff(path, src, new)
        if not diff:
            t.add(self.name, "patch", finding["rule"], ok=False, reasoning="Gemma's edit changes nothing.",
                  meta={"finding": finding["id"], "attempt": attempt + 1})
            return None
        why = str(j.get("rationale") or "Gemma fix")[:400]
        t.add(self.name, "patch", finding["rule"], {"file": path, "attempt": attempt + 1, "by": "gemma"},
              f"{diff.count(chr(10))} diff lines", reasoning=why,
              meta={"finding": finding["id"], "attempt": attempt + 1, "diff": diff})
        return {"diff": diff, "rationale": why, "strategy": attempt + 1, "by": "gemma"}

    @staticmethod
    def _clean(repl: str, first_orig: str) -> list[str]:
        """Strip fences and echoed line numbers; restore indentation small models tend to drop."""
        repl = re.sub(r"^```[a-z]*\n?|```\s*$", "", repl.strip("\n"), flags=re.M)
        out = [re.sub(r"^\s*[+ ]?\d{1,5}\| ?", "", ln) if re.match(r"^\s*[+ ]?\d{1,5}\|", ln) else ln
               for ln in repl.rstrip("\n").split("\n")]
        want = len(first_orig) - len(first_orig.lstrip())
        have = len(out[0]) - len(out[0].lstrip()) if out and out[0].strip() else want
        if have < want:
            pad = " " * (want - have)
            out = [pad + ln if ln.strip() else ln for ln in out]
        return out
