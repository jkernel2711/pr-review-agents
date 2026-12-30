"""Local dashboard: stdlib HTTP server + JSON API + single-page UI (web/index.html). Nothing here talks to the
internet; the only network peer is Ollama on localhost (and git, if you ask it to fetch a GitHub PR)."""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import bench, github, gemma
from .orchestrator import DATA, ENGINE_ALIASES, ROOT, RUNS, review_github_pr, run_review
from .workspace import Cancelled, Trajectory, git

WEB = ROOT / "web"
FEEDBACK = DATA / "feedback.json"
JOBS: dict[str, dict] = {}
LOCK = threading.Lock()
RUN_LOCK = threading.Lock()  # one pipeline at a time: keeps test runs deterministic and the GPU for Gemma


def _load(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def feedback() -> dict:
    return _load(FEEDBACK) or {}


def list_runs():
    out = []
    for p in sorted(RUNS.glob("*.json"), reverse=True):
        r = _load(p)
        if not r:
            continue
        e = r.get("evaluation", {})
        eng = r["options"].get("engine", "rules")
        eng = ENGINE_ALIASES.get(eng, eng)
        out.append(dict(id=r["id"], created=r["created"], title=r["title"], repo=r["repo"], head=r["head"],
                        engine=eng, model=r["options"].get("model") or r["options"].get("local_model"),
                        bench=r.get("meta", {}).get("bench"), seconds=r.get("seconds"),
                        score=e.get("score"), metrics=e.get("metrics", {}), modes=e.get("failure_modes", {}),
                        unexplained=len(r.get("unexplained", []))))
    return out


def stats():
    fb = feedback()
    acc = sum(1 for v in fb.values() if v["decision"] == "accept")
    rej = sum(1 for v in fb.values() if v["decision"] == "reject")
    return {"accepted": acc, "rejected": rej, "acceptance_rate": round(acc / (acc + rej), 3) if acc + rej else None}


def start_job(kind, fn, title=""):
    jid = uuid.uuid4().hex[:8]
    job = {"id": jid, "kind": kind, "title": title, "status": "queued", "log": [], "result": None, "error": None,
           "traj": Trajectory(), "started": time.time(), "cancel": False}
    with LOCK:
        JOBS[jid] = job

    def say(msg):
        job["log"].append(msg)

    def new_traj():  # bench: a fresh trajectory per PR, still watchable live
        job["traj"] = Trajectory()
        job["traj"].cancelled = job["cancel"]
        return job["traj"]

    def work():
        try:
            with RUN_LOCK:
                if job["cancel"]:
                    raise Cancelled("cancelled before start")
                job["status"] = "running"
                job["result"] = fn(say, job["traj"], new_traj)
            job["status"] = "done"
        except Cancelled:
            job["status"], job["error"] = "cancelled", "Cancelled."
        except Exception as e:  # noqa: BLE001
            job["status"], job["error"] = "error", f"{e}"
            job["log"].append(traceback.format_exc(limit=3))

    threading.Thread(target=work, daemon=True).start()
    return job


def job_view(job, since=0):
    t = job["traj"]
    live = dict(t.live) if t.live else {}
    if live:
        live["elapsed"] = round(time.time() - live.get("started", time.time()), 1)
    return {k: job[k] for k in ("id", "kind", "title", "status", "log", "result", "error")} | {
        "steps": t.steps[since:], "n_steps": len(t.steps), "stage": t.stage, "live": live,
        "elapsed": round(time.time() - job["started"], 1)}


def branches(repo):
    if not Path(repo).is_dir():
        return {"error": f"There's no folder at {repo}"}
    if not (Path(repo) / ".git").exists() and not (Path(repo) / "HEAD").exists():
        return {"error": f"{repo} isn't a git repository. Pick the folder that contains .git."}
    try:
        out = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes")
        cur = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
        dirty = bool(git(repo, "status", "--porcelain").strip())
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    names = [b for b in out.split() if not b.endswith("/HEAD")]
    return {"branches": names, "current": cur, "dirty": dirty}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urlparse(self.path)
        path, q = u.path, {k: v[0] for k, v in parse_qs(u.query).items()}
        if path in ("/", "/index.html"):
            return self._send(200, (WEB / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path in ("/app.css", "/app.js"):
            return self._send(200, (WEB / path[1:]).read_bytes(),
                              ("text/css" if path.endswith("css") else "text/javascript") + "; charset=utf-8")
        if path == "/classic":  # backup of the design before the "test bench" one
            return self._send(200, (WEB / "index_classic.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/mindgames":  # backup of the previous (Mind Games style) design
            return self._send(200, (WEB / "index_mindgames.html").read_bytes(), "text/html; charset=utf-8")
        if path.startswith("/fonts/") and path.endswith(".woff2"):
            f = WEB / "fonts" / Path(path).name  # Path().name blocks ../ traversal
            if f.is_file():
                return self._send(200, f.read_bytes(), "font/woff2")
            return self._send(404, {"error": "no such font"})
        if path == "/api/config":
            return self._send(200, {"ollama": gemma.status(), "configs": bench.CONFIGS, "stats": stats(),
                                    "busy": RUN_LOCK.locked()})
        if path == "/api/runs":
            return self._send(200, list_runs())
        if path.startswith("/api/runs/"):
            r = _load(RUNS / (Path(path).name + ".json"))
            if not r:
                return self._send(404, {"error": "not found"})
            fb = feedback()
            for f in r["findings"]:
                f["feedback"] = fb.get(f"{r['id']}:{f['id']}", {}).get("decision")
            return self._send(200, r)
        if path == "/api/bench":
            res = [_load(p) for p in sorted(bench.RESULTS.glob("*.json"), reverse=True)]
            return self._send(200, {"results": [r for r in res if r], "suite": bench.ensure_suite()})
        if path == "/api/github":
            try:
                return self._send(200, github.inspect(q.get("url", "")))
            except (ValueError, RuntimeError) as e:
                return self._send(400, {"error": str(e)})
        if path == "/api/branches":
            return self._send(200, branches(os.path.expanduser(q.get("repo", ""))))
        if path.startswith("/api/jobs/"):
            job = JOBS.get(Path(path).name)
            if not job:
                return self._send(404, {"error": "no such job"})
            return self._send(200, job_view(job, int(q.get("since", 0))))
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            b = self._body()
        except ValueError:
            return self._send(400, {"error": "bad json"})
        if path == "/api/review":
            opts = {k: b[k] for k in ("engine", "gate", "retry", "scope_to_diff", "model", "install_deps")
                    if b.get(k) is not None}
            opts["engine"] = ENGINE_ALIASES.get(opts.get("engine"), opts.get("engine") or "gemma")
            if opts.get("engine", "gemma") == "gemma" and not gemma.status()["ready"]:
                return self._send(400, {"error": "Gemma engine needs Ollama running with a model (ollama pull gemma4:26b-nvfp4). "
                                        "Or pick the Rules engine."})
            if b.get("url"):
                try:
                    github.parse(b["url"])
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                job = start_job("review", lambda say, tr, _n: review_github_pr(
                    b["url"], opts, progress=say, traj=tr, pr=b.get("pr"))["id"],
                    title=b["url"] + (f" #{b['pr']}" if b.get("pr") else ""))
            else:
                if not b.get("repo"):
                    return self._send(400, {"error": "repo path is required"})
                b["repo"] = os.path.expanduser(b["repo"])
                head = "@working" if b.get("working") else b.get("head")
                if not head:
                    return self._send(400, {"error": "pick a head branch, or tick 'my uncommitted changes'"})
                job = start_job("review", lambda say, tr, _n: run_review(
                    b["repo"], b.get("base") or "main", head, title=b.get("title", ""), options=opts,
                    progress=say, traj=tr)["id"], title=b.get("title") or f"{Path(b['repo']).name}: {head}")
            return self._send(200, job_view(job))
        if path == "/api/bench":
            cfgs = list(bench.CONFIGS) if b.get("config") == "all" else [b.get("config", "full")]
            engine = ENGINE_ALIASES.get(b.get("engine"), b.get("engine") or "gemma")
            if engine == "gemma" and not gemma.status()["ready"]:
                return self._send(400, {"error": "Gemma engine: start Ollama and pull a model."})
            only = b.get("only") or None
            job = start_job("bench", lambda say, tr, new: [bench.run_bench(c, engine, progress=say, only=only,
                                                                            new_traj=new)["id"] for c in cfgs],
                            title=f"benchmark {', '.join(cfgs)} · {engine}")
            return self._send(200, job_view(job))
        if path == "/api/deps/estimate":
            # what "install dependencies" would download, measured before anything is installed
            try:
                from .deps import collect_at, estimate
                t = github.resolve(b["url"], pr=b.get("pr"))
                return self._send(200, {"title": t["title"], **estimate(collect_at(t["repo"], t["head"]))})
            except Exception as e:  # noqa: BLE001
                return self._send(400, {"error": str(e)})
        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job = JOBS.get(path.split("/")[3])
            if not job:
                return self._send(404, {"error": "no such job"})
            job["cancel"] = True
            job["traj"].cancel()
            return self._send(200, {"ok": True})
        if path == "/api/settings":
            return self._send(200, gemma.save_settings(b))
        if path == "/api/warmup":
            return self._send(200, gemma.warmup(b.get("model")))
        if path == "/api/feedback":
            fb = feedback()
            key = f"{b['run_id']}:{b['finding_id']}"
            if b.get("decision") in ("accept", "reject"):
                fb[key] = {"decision": b["decision"], "rule": b.get("rule")}
            else:
                fb.pop(key, None)
            DATA.mkdir(exist_ok=True)
            FEEDBACK.write_text(json.dumps(fb, indent=1), encoding="utf-8")
            return self._send(200, stats())
        self._send(404, {"error": "not found"})


def serve(port=7811, open_browser=True):
    bench.ensure_suite()
    from .workspace import rmtree
    for d in (DATA / "work").glob("*"):  # sandboxes left by a crashed or killed run
        if time.time() - d.stat().st_mtime > 3600:
            rmtree(d)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    st = gemma.status()
    print(f"PR Review Agents (local) → {url}  (Ctrl+C to stop)")
    print(f"  Ollama: {'up' if st['server'] else 'NOT RUNNING'} · model: {st['model'] or 'none installed'}")
    if st["ready"]:
        threading.Thread(target=gemma.warmup, daemon=True).start()
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
