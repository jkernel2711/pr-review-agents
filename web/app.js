"use strict";
/* PR Review Agents dashboard. Plain JS, no libraries, works offline. */

/* ---------- helpers ---------- */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const prose = s => esc(s).replace(/`([^`\n]+)`/g, "<code>$1</code>");
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : /(s|x|ch)$/.test(w) ? "es" : "s"}`;
const pct = v => v == null ? "–" : Math.round(v * 100) + "%";
const fmtS = s => s == null ? "–" : s < 60 ? Math.round(s) + "s" : Math.floor(s / 60) + "m " + String(Math.round(s % 60)).padStart(2, "0") + "s";
const fmtN = n => n == null ? "–" : n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n);
const mb = b => b == null ? "?" : b >= 1e9 ? (b / 1e9).toFixed(2) + " GB" : (b / 1e6).toFixed(1) + " MB";
const wait = ms => new Promise(r => setTimeout(r, ms));
const LS = {
  get(k, d) { try { return JSON.parse(localStorage.getItem("pra4:" + k)) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem("pra4:" + k, JSON.stringify(v)); } catch { /* private mode */ } },
};
async function api(path, body) {
  const r = await fetch(path, body ? {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)} : {});
  const j = await r.json();
  if (!r.ok) throw Object.assign(new Error(j.error || r.status), {status: r.status});
  return j;
}
let toastTimer;
function toast(m) { const t = $("#toast"); t.textContent = m; t.classList.add("show"); clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove("show"), 2600); }
function dialog(html, cls = "") {
  const d = document.createElement("dialog"); d.className = cls; d.innerHTML = html; document.body.append(d);
  d.addEventListener("close", () => d.remove());
  d.addEventListener("click", e => { if (e.target === d || e.target.closest("[data-x]")) d.close(); });
  d.showModal(); return d;
}
let CFG = null, SUITE = null, NAV = 0;  // NAV changes on every page change, so slow loads can't paint over a newer page

/* ---------- models, agents, steps ---------- */
const ENGINES = {heuristic: "rules", local: "gemma", qwen: "gemma"};  // old names in saved runs
const aiName = m => /gemma/i.test(m || "") ? "Gemma" : /qwen/i.test(m || "") ? "Qwen" : "the model";  // saved runs keep the model that made them
const AI_BY = {gemma: "Gemma", qwen: "Qwen", local: "local model"};
const engineTag = (e, m) => `<span class="tag ${(ENGINES[e] || e) === "gemma" ? "ai" : ""}">${(ENGINES[e] || e) === "gemma" ? esc(m || "gemma") : "rules only"}</span>`;
const NAMES = {scout: "Scout", reviewer: "Reviewer", patcher: "Patcher", verifier: "Verifier", gate: "Gate"};
const svg = p => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${p}</svg>`;
const ICON = {
  baseline: svg('<path d="M9 3h6M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3M8 15h8"/>'),
  scout: svg('<circle cx="11" cy="11" r="6"/><path d="M20 20l-4.6-4.6"/>'),
  reviewer: svg('<path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="2.6"/>'),
  fix: svg('<path d="M14.5 6a4.5 4.5 0 0 0-6 5.6L3 17l4 4 5.4-5.500A4.500 4.500 0 0 0 18 9.500l-3 2.500-3-3z"/>'),
  gate: svg('<path d="M12 3l8 3v6c0 5-3.500 8-8 9-4.500-1-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>'),
};
function who(s) {
  if (s.agent === "patcher" || s.agent === "verifier") return s.agent;
  if (s.agent === "reviewer") return s.stage === "scout" || (s.kind === "tool" && s.name === "analyze") ? "scout" : "reviewer";
  return "gate";
}
function say(s) {
  const a = s.args || {}, r = String(s.result ?? ""), why = String(s.reasoning || "");
  if (s.kind === "tool") {
    if (s.name === "reset") return null;
    if (s.name === "run_tests") {
      const p = r.match(/"passed": (\d+)/), f = r.match(/"failed": (\d+)/);
      return /"ran": false/.test(r) ? "No runnable tests" : p ? `Tests: ${p[1]} passed, ${f ? f[1] : 0} failed` : "Ran the tests";
    }
    const m = {list_changed_files: "Listing changed files", get_diff: "Reading the diff" + (a.path ? ` of ${a.path}` : ""), read_file: `Reading ${a.path}${a.start ? ` ${a.start}–${a.end ?? ""}` : ""}`,
      analyze: `Scanning ${a.path}`, search_code: `Searching “${a.pattern}”`, apply_patch: "Applying the fix", static_check: "Compiling and re-checking", merge_patches: "Combining the fixes"};
    return s.ok ? (m[s.name] || s.name) : `${s.name} failed: ${r.slice(0, 90)}`;
  }
  if (s.kind === "llm") return s.ok ? `${aiName(a.model)} read ${fmtN(a.prompt_tokens)} tokens and wrote ${fmtN(a.out_tokens)}` : `Model error: ${r.slice(0, 90)}`;
  if (s.kind === "finding") return `Found: ${r} (line ${a.line})`;
  if (s.kind === "patch") return s.ok ? `Fix #${s.meta?.attempt ?? 1}${AI_BY[a.by] ? ` (${AI_BY[a.by]})` : ""}: ${why.slice(0, 110)}` : why;
  if (s.kind === "verdict") {
    if (s.name === "combined") return (s.ok ? "All fixes together: " : "Fixes conflict: ") + why;
    return {VERIFIED: "Proven: a failing test now passes", SAFE: "Safe: nothing breaks", REJECTED: "Rejected: " + why.slice(0, 120)}[s.name] || s.name;
  }
  if (s.kind === "thought" || s.kind === "decision") return why.slice(0, 180);
  return null;
}
const logRow = (s, right) => { const l = say(s); return l ? `<div><b>${NAMES[who(s)]}</b><span class="${s.ok === false ? "bad" : ""}">${esc(l)}</span><small>${right || ""}</small></div>` : ""; };
const ms = v => v ? v >= 1000 ? (v / 1000).toFixed(1) + "s" : v + "ms" : "";

/* ---------- outcomes ---------- */
const OUT = {proven: ["✓", "Fix proven by a test"], found: ["!", "Bug reported"], held: ["?", "Held for you to check"], clean: ["·", "Nothing found"]};
const outcome = r => (r.metrics.posted ?? 0) ? (r.metrics.verified ? "proven" : "found") : (r.metrics.held ?? 0) ? "held" : "clean";
const cell = (k, {href, tip, text, cls = ""} = {}) => { const t = href ? "a" : "span"; return `<${t} class="cell ${k} ${cls}"${href ? ` href="${href}"` : ""}${tip ? ` data-tip="${esc(tip)}" aria-label="${esc(tip)}"` : ""}>${text ?? OUT[k]?.[0] ?? ""}</${t}>`; };
const legend = keys => `<div class="legend">${keys.map(k => `<span>${cell(k)}${OUT[k][1]}</span>`).join("")}</div>`;

/* ---------- diffs ---------- */
function markPair(a, b) {  // highlight the part of a changed line that actually changed
  let i = 0, j = 0; const n = Math.min(a.length, b.length);
  while (i < n && a[i] === b[i]) i++;
  while (j < n - i && a[a.length - 1 - j] === b[b.length - 1 - j]) j++;
  if (i + j < n * .3) return [esc(a), esc(b)];
  const f = s => { const mid = s.slice(i, s.length - j); return esc(s.slice(0, i)) + (mid ? `<mark>${esc(mid)}</mark>` : "") + esc(s.slice(s.length - j)); };
  return [f(a), f(b)];
}
function diffHtml(d) {
  if (!d) return "";
  const L = d.replace(/\n$/, "").split("\n"), out = []; let o = 0, n = 0, inHunk = false;
  const row = (c, x, y, sign, html) => out.push(`<tr class="${c}"><td class="n">${x}</td><td class="n">${y}</td><td>${sign} ${html}</td></tr>`);
  for (let i = 0; i < L.length; i++) {
    const l = L[i], h = l.match(/^@@ -(\d+)\S* \+(\d+)\S* @@(.*)/);
    if (h) { o = +h[1]; n = +h[2]; inHunk = true; out.push(`<tr class="h"><td colspan="3">Line ${n}${h[3] ? " · " + esc(h[3].trim()) : ""}</td></tr>`); continue; }
    if (l.startsWith("diff --git")) { inHunk = false; continue; }
    if (!inHunk || (l.startsWith("--- ") && (L[i + 1] || "").startsWith("+++ "))) {
      inHunk = false;
      if (l.startsWith("+++ ") || (l.startsWith("--- ") && L[i + 1] === "+++ /dev/null")) if (!l.endsWith("/dev/null")) out.push(`<tr class="f"><td colspan="3">${esc(l.slice(4).replace(/^[ab]\//, ""))}</td></tr>`);
      continue;
    }
    if (l[0] === "-") {
      const del = [], add = [];
      while (i < L.length && L[i][0] === "-" && !(L[i].startsWith("--- ") && (L[i + 1] || "").startsWith("+++ "))) del.push(L[i++].slice(1));
      while (i < L.length && L[i][0] === "+") add.push(L[i++].slice(1));
      i--;
      const pairs = del.length === add.length ? del.map((x, k) => markPair(x, add[k])) : null;
      del.forEach((x, k) => row("d", o++, "", "−", pairs ? pairs[k][0] : esc(x)));
      add.forEach((x, k) => row("a", "", n++, "+", pairs ? pairs[k][1] : esc(x)));
    } else if (l[0] === "+") row("a", "", n++, "+", esc(l.slice(1)));
    else if (l[0] !== "\\") row("", o++, n++, " ", esc(l.slice(1)));
  }
  return `<div class="diff" tabindex="0" aria-label="Code change"><table>${out.join("")}</table></div>`;
}

/* ---------- status ---------- */
async function refreshConfig() {
  try { CFG = await api("/api/config"); } catch { CFG = null; }
  const o = CFG?.ollama;
  const [d, t] = !o ? ["bad", "Server offline"] : !o.server ? ["bad", "Ollama is off"] : !o.ready ? ["warn", "No Gemma model"] : [o.loaded ? "ok" : "warn", o.model + (o.loaded ? "" : " (asleep)")];
  $("#status").innerHTML = `<span class="dot ${d}"></span><span class="lbl">${esc(t)}</span>`;
  $("#status").setAttribute("aria-label", "Model: " + t);
}
const loadSuite = async () => { if (!SUITE) try { SUITE = (await api("/api/bench")).suite; } catch { return []; } return SUITE; };

/* ---------- home ---------- */
let pickDemo = null;  // demo number to preselect when home opens
async function viewHome(nav) {
  const st = LS.get("home", {engine: "gemma", deps: false, scope: true, gate: true, retry: true});
  st.engine = ENGINES[st.engine] || st.engine;
  const ready = CFG?.ollama?.ready, active = LS.get("activeJob", null);
  const [suite, runs] = await Promise.all([loadSuite(), api("/api/runs").catch(() => [])]);
  const job = active ? await api("/api/jobs/" + active + "?since=999999").catch(() => null) : null;
  if (nav !== NAV) return;
  const running = job && ["running", "queued"].includes(job.status);
  if (active && !running) LS.set("activeJob", null);
  if (!ready) st.engine = "rules";
  const wall = runs.slice(0, 168).reverse(), proven = runs.filter(r => outcome(r) === "proven").length;
  const demo = n => { const p = suite.find(x => x.n === n); return p ? `<button class="demo" data-demo="${n}"><b>${esc(p.title)}</b><span class="mut small">${esc(p.repo)}, ${p.expected.length ? plural(p.expected.length, "planted bug") : "no bugs, so it should stay quiet"}</span></button>` : ""; };
  $("#view").innerHTML = `<div class="enter">
    ${running ? `<a class="resume" href="#live/${esc(active)}"><span class="spin"></span>${job.kind === "bench" ? "A benchmark" : "A review"} is running<span class="sp"></span>Watch it live →</a>` : ""}
    <div class="stage"><div>
      <h1><span class="r">Red</span> tests in.<br><span class="g">Green</span> tests out.</h1>
      <p class="lead">Five agents review your pull request, write the fixes, and prove them against your own tests before you see a word.</p>
      <div class="ask"><input id="q" autocomplete="off" spellcheck="false" aria-label="GitHub link or folder path" placeholder="GitHub link or folder path" value="${esc(st.q || "")}"><button class="btn" id="go">Review it</button></div>
      <div class="under" id="under"></div><div class="err" id="err" role="alert"></div>
      <div class="opts"><div class="seg" id="engine" role="group" aria-label="Engine"><button data-e="gemma" ${ready ? "" : "disabled"}>Gemma + rules</button><button data-e="rules">Rules only</button></div>
        <label class="check"><input type="checkbox" id="o-scope" ${st.scope ? "checked" : ""}> Only changed lines</label>
        <label class="check"><input type="checkbox" id="o-gate" ${st.gate ? "checked" : ""}> Test every fix</label>
        <label class="check"><input type="checkbox" id="o-retry" ${st.retry ? "checked" : ""}> Retry rejected fixes</label></div>
      ${ready ? "" : `<p class="small" style="margin-top:12px;color:var(--onmut)">Gemma isn't available, so only the rules can run. Start Ollama, or see <a href="#settings">Model</a>.</p>`}
    </div>
    <div class="wall"><h3>${runs.length ? `${plural(proven, "review")} ended with a proven fix` : "Your review wall"}</h3>
      <p>${runs.length ? `Each square is one of your ${wall.length < runs.length ? `latest ${wall.length} of ${runs.length}` : runs.length} reviews, demos and benchmarks included. Click to open.` : "Every review you run adds a square here."}</p>
      <div class="grid">${wall.map(r => { const k = outcome(r); return cell(k, {href: "#run/" + encodeURIComponent(r.id), tip: `${r.title}\n${OUT[k][1]}, ${r.created.slice(0, 16)}`}); }).join("")}</div>${legend(["proven", "found", "held", "clean"])}</div></div>
    <section><div class="row" style="margin-bottom:16px"><h2>Try it on a demo</h2><span class="sp"></span><button class="link small" id="more">See all ${suite.length}</button></div><div class="demos">${[12, 6, 10, 14].map(demo).join("")}</div></section>
    <section><h2>How a fix earns its green</h2><ol class="steps">
      <li><h3>Tests run first</h3><p>Failing tests become clues. Passing tests have to stay passing.</p></li>
      <li><h3>Two pairs of eyes</h3><p>Ten instant bug detectors scan the change, then Gemma hunts for logic bugs.</p></li>
      <li><h3>Fix, test, retry</h3><p>Each fix is applied, compiled and tested. Rejected fixes go back with the reason.</p></li>
      <li><h3>Only proof gets posted</h3><p>Gemma's claims count only when a failing test turns green. The rest are held for you.</p></li></ol></section></div>`;

  const q = $("#q"), under = $("#under"), err = $("#err"); let target = null, timer = null, seq = 0;
  const setEngine = e => { st.engine = e; $$("#engine button").forEach(b => { b.classList.toggle("on", b.dataset.e === e); b.setAttribute("aria-pressed", b.dataset.e === e); }); };
  setEngine(st.engine);
  $("#engine").onclick = e => { const b = e.target.closest("button"); if (b && !b.disabled) { setEngine(b.dataset.e); LS.set("home", st); } };
  const radio = (name, items) => `<div class="pick">${items.map(it => `<label><input type="radio" name="${name}" value="${esc(it.v)}" ${it.on ? "checked" : ""}><span><b>${it.t}</b> <span class="mut">${it.s || ""}</span></span></label>`).join("")}</div>`;
  const showDemo = n => {
    const p = suite.find(x => x.n === n); if (!p) return;
    seq++; target = {type: "demo", p}; q.value = `demo #${p.n}: ${p.title}`; err.textContent = "";
    under.innerHTML = `Demo repo <b>${esc(p.repo)}</b> <span class="mut">with ${p.expected.length ? plural(p.expected.length, "planted bug") : "no bugs: the right answer is silence"}</span>`;
  };
  const detectLocal = async (path, id) => {
    under.innerHTML = `<span class="row mut"><span class="spin"></span>Looking for a git repo…</span>`;
    const b = await api("/api/branches?repo=" + encodeURIComponent(path)); if (id !== seq) return; if (b.error) throw new Error(b.error);
    const base = b.branches.find(n => n === "main" || n === "master") || b.branches[0];
    target = {type: "local", path, mode: b.dirty ? "working" : "branches", base, head: b.current};
    const o = sel => b.branches.map(n => `<option ${n === sel ? "selected" : ""}>${esc(n)}</option>`).join("");
    under.innerHTML = radio("mode", [{v: "working", on: target.mode === "working", t: "My uncommitted changes", s: b.dirty ? "you have unsaved edits" : "none right now"},
      {v: "branches", on: target.mode === "branches", t: "Compare branches", s: `<select class="in" id="lh" aria-label="Branch to review">${o(b.current)}</select> into <select class="in" id="lb" aria-label="Base branch">${o(base)}</select>`}]);
    $$("input[name=mode]", under).forEach(r => r.onchange = () => target.mode = r.value);
    const cmp = () => { target.mode = "branches"; $("input[value=branches]", under).checked = true; };
    $("#lb").onchange = e => { target.base = e.target.value; cmp(); };
    $("#lh").onchange = e => { target.head = e.target.value; cmp(); };
  };
  const detectGithub = async (url, id) => {
    under.innerHTML = `<span class="row mut"><span class="spin"></span>Checking GitHub…</span>`;
    const g = await api("/api/github?url=" + encodeURIComponent(url)); if (id !== seq) return;
    target = {type: "github", url, pr: undefined}; let pick = "";
    if (g.kind === "repo") {
      target.pr = g.prs[0]?.number || 0;
      pick = radio("pr", [{v: 0, on: !target.pr, t: "Latest commit", s: esc(g.default_branch || "")}, ...g.prs.map(p => ({v: p.number, on: target.pr === p.number, t: `#${p.number} ${esc(p.title)}`, s: (p.author ? "@" + esc(p.author) : "") + (p.draft ? ", draft" : "")}))]);
    } else if (g.kind === "branch") pick = `<div class="mut">Branch ${esc(g.branch)} against the default branch.</div>`;
    else if (g.kind === "pull") { const p = g.pr || {}; pick = `<div class="mut">PR #${esc(g.number)}${p.title ? ": " + esc(p.title) : ""}${p.files != null ? ` (${plural(p.files, "file")}, +${p.additions} −${p.deletions})` : ""}</div>`; }
    else pick = `<div class="mut">${g.kind === "commit" ? `Commit ${esc(g.sha.slice(0, 10))} against its parent` : `${esc(g.head)} against ${esc(g.base)}`}</div>`;
    under.innerHTML = `<b>${esc(g.slug)}</b>${g.description ? ` <span class="mut">${esc(g.description)}</span>` : ""}${[g.warning, g.prs_note].filter(Boolean).map(x => `<div class="mut">${esc(x)}</div>`).join("")}${pick}
      <label class="check" style="margin-top:8px"><input type="checkbox" id="deps" ${st.deps ? "checked" : ""}> Install the repo's Python packages so its tests can run (you'll see the size first)</label>`;
    $$("input[name=pr]", under).forEach(r => r.onchange = () => target.pr = +r.value);
    $("#deps").onchange = e => { st.deps = e.target.checked; LS.set("home", st); };
  };
  const detect = async () => {
    const v = q.value.trim(), id = ++seq; st.q = v; LS.set("home", st); target = null; err.textContent = "";
    if (!v) { under.innerHTML = ""; return; }
    if (/^demo #\d+/.test(v)) return showDemo(+v.match(/\d+/)[0]);
    try {
      if (/github\.com\//i.test(v)) await detectGithub(v, id);
      else if (/^([a-z]:[\\/]|\\\\|\/|~)/i.test(v)) await detectLocal(v, id);
      else under.innerHTML = `<span class="mut">That doesn't look like a GitHub link or a folder path.</span>`;
    } catch (e) { if (id === seq) { target = null; under.innerHTML = ""; err.textContent = e.message; } }
  };
  q.oninput = () => { target = null; seq++; clearTimeout(timer); timer = setTimeout(detect, 450); };
  q.onkeydown = e => { if (e.key === "Enter") $("#go").click(); };
  q.onfocus = () => { if (/^demo #/.test(q.value)) q.select(); };
  $$("[data-demo]").forEach(b => b.onclick = () => { showDemo(+b.dataset.demo); $("#go").click(); });
  $("#more").onclick = () => {
    const d = dialog(`<div class="row"><h2>Demo pull requests</h2><span class="sp"></span><button class="btn sm" data-x>Close</button></div><p class="mut" style="margin:6px 0 14px">Small PRs with known answers: real bugs, clean changes and decoys.</p>
      <div class="list">${suite.map(p => `<button class="li" data-n="${p.n}"><span class="mut">${p.n}</span><span><span class="t">${esc(p.title)}</span><span class="s">${esc(p.repo)}</span></span><span class="k">${p.expected.length ? plural(p.expected.length, "bug") : "clean"}</span></button>`).join("")}</div>`);
    d.addEventListener("click", e => { const b = e.target.closest("[data-n]"); if (b) { showDemo(+b.dataset.n); d.close(); window.scrollTo(0, 0); $("#go").focus(); } });
  };
  $("#go").onclick = async () => {
    const go = $("#go"); clearTimeout(timer); err.textContent = ""; go.disabled = true;
    try {
      if (!target) await detect();
      if (!target) { if (!err.textContent) err.textContent = "Paste a GitHub link or a folder path, or pick a demo below."; return; }
      st.scope = $("#o-scope").checked; st.gate = $("#o-gate").checked; st.retry = $("#o-retry").checked; LS.set("home", st);
      const body = {engine: st.engine, gate: st.gate, retry: st.retry, scope_to_diff: st.scope}, t = target;
      if (t.type === "demo") Object.assign(body, {repo: t.p.path, base: t.p.base, head: t.p.head, title: `${t.p.repo}: ${t.p.title}`});
      else if (t.type === "local") Object.assign(body, {repo: t.path, base: t.base, head: t.head, working: t.mode === "working"});
      else {
        body.url = t.url; if (t.pr) body.pr = t.pr;
        if (st.deps) { const ok = await confirmDeps(t.url, t.pr || undefined); if (ok === null) return; body.install_deps = ok; }
      }
      const j = await api("/api/review", body); LS.set("activeJob", j.id); location.hash = "#live/" + j.id;
    } catch (e) { err.textContent = e.message; } finally { go.disabled = false; }
  };
  if (pickDemo) { showDemo(pickDemo); pickDemo = null; } else if (st.q) detect();
}
function confirmDeps(url, pr) {  // true = install, false = run without, null = cancel
  return new Promise(async resolve => {
    let answer = null;
    const d = dialog(`<div class="row"><span class="spin"></span><h2>Checking package sizes…</h2></div><p class="mut" style="margin-top:8px">Working out every package the tests need and measuring them on PyPI. Nothing is installed yet.</p>`);
    d.addEventListener("close", () => resolve(answer));
    const done = v => { answer = v; d.close(); };
    const btns = last => `<div class="row" style="margin-top:20px"><button class="btn" data-x>Cancel</button><span class="sp"></span><button class="btn" data-v="false">Run without</button>${last}</div>`;
    let e;
    try { e = await api("/api/deps/estimate", {url, pr}); }
    catch (x) { d.innerHTML = `<h2>Couldn't check the packages</h2><div class="note bad">${esc(x.message)}</div>${btns("")}`; }
    if (!d.open) return;
    if (e?.cached) { toast(`Already installed (${mb(e.disk_bytes)}), nothing to download`); return done(true); }
    if (e && !e.error && !e.deps.filter(x => !x.startsWith("pytest")).length) { toast("No Python packages to install"); return done(true); }
    if (e?.error) d.innerHTML = `<h2>pip couldn't resolve the packages</h2><pre class="raw">${esc(e.error)}</pre>${btns("")}`;
    else if (e) d.innerHTML = `<h2>Install ${plural(e.packages.length, "package")}?</h2><p class="mut">${esc(e.title)}</p><div class="facts"><div><b>${mb(e.download_bytes)}</b>download</div><div><b>${mb(e.disk_bytes)}</b>on disk, roughly</div></div>
      <p class="mut small" style="margin-top:14px">They go into an isolated folder (<code>data/venvs</code>). Your own Python isn't touched, and they're reused next time.${e.unknown.length ? ` Size unknown for: ${esc(e.unknown.join(", "))}.` : ""}</p>
      <details style="margin-top:12px"><summary>All packages</summary><table>${e.packages.map(p => `<tr><td>${esc(p.name)} <span class="mut">${esc(p.version)}</span></td><td class="mut">${p.requested ? "listed" : "pulled in"}</td><td style="text-align:right">${mb(p.bytes)}</td></tr>`).join("")}</table></details>${btns(`<button class="btn main" data-v="true">Install and run</button>`)}`;
    $$("[data-v]", d).forEach(b => b.onclick = () => done(b.dataset.v === "true"));
  });
}

/* ---------- live ---------- */
const STOPS = [
  {k: "baseline", t: "Run the tests", agents: ["verifier"], stages: ["setup", "baseline"]},
  {k: "scout", t: "Scan for patterns", agents: ["scout"], stages: ["scout"]},
  {k: "reviewer", t: "Read the change", agents: ["reviewer"], stages: ["reviewer"]},
  {k: "fix", t: "Fix and re-test", agents: ["patcher", "verifier"], stages: ["patcher", "verifier"]},
  {k: "gate", t: "Decide what to post", agents: ["gate"], stages: ["gate", "done"]},
];
async function viewLive(nav, jid) {
  $("#view").innerHTML = `<div class="enter"><div class="row"><div class="sp"><h1 id="ltitle">Reviewing…</h1><div class="mut" id="lsub">Connecting…</div></div><button class="btn" id="stop">Stop</button></div>
    <div id="prs"></div>
    <ol class="rail">${STOPS.map(s => `<li class="stop" data-k="${s.k}"><i>${ICON[s.k]}</i><h3>${s.t}</h3><p></p><b></b></li>`).join("")}</ol>
    <div id="after"></div>
    <div class="duo"><div class="term"><div class="hd" id="thd"><b>Gemma</b></div><pre id="tpre"><em>Waiting for its turn…</em></pre></div><div class="panel feed log" id="log" tabindex="0" aria-label="Agent activity"></div></div></div>`;
  $("#stop").onclick = async () => { $("#stop").disabled = true; try { await api(`/api/jobs/${jid}/cancel`, {}); toast("Stopping…"); } catch (e) { toast(e.message); } };
  let since = 0, all = [], misses = 0;
  while (nav === NAV) {
    let j;
    try { j = await api(`/api/jobs/${jid}?since=${since}`); misses = 0; }
    catch (e) {
      if (nav !== NAV) return;
      if (e.status !== 404 && ++misses < 8) { $("#lsub").textContent = "Lost the server, trying again…"; await wait(1000); continue; }
      LS.set("activeJob", null); $("#stop").remove(); $("#lsub").innerHTML = `This run is no longer on the server. <a href="#history">See history</a>`; return;
    }
    if (nav !== NAV) return;
    if (j.n_steps < since) { since = 0; all = []; $("#log").innerHTML = ""; continue; }  // benchmark moved on to its next PR
    const finished = !["running", "queued"].includes(j.status), log = $("#log"), stick = log.scrollTop + log.clientHeight > log.scrollHeight - 60;
    $("#ltitle").textContent = j.kind === "bench" ? "Benchmark" : j.title || "Reviewing…";
    $("#lsub").textContent = `${{running: "Running", queued: "Waiting for another run to finish", done: "Done", cancelled: "Stopped", error: "Failed"}[j.status] || j.status}, ${fmtS(j.elapsed)}`;
    document.title = finished ? "PR Review Agents" : `${fmtS(j.elapsed)} · Reviewing`;
    all.push(...j.steps); log.insertAdjacentHTML("beforeend", j.steps.map(s => logRow(s, ms(s.ms))).join("")); since = j.n_steps;
    if (stick) log.scrollTop = log.scrollHeight;
    if (j.kind === "bench") {
      const m = [...j.log].reverse().map(l => l.match(/^\[(.+?)\] PR (\d+)\/(\d+): (.*)/)).find(Boolean);
      if (m) $("#prs").innerHTML = `<div class="mut" style="margin-top:12px">Setup <b>${esc(m[1])}</b>, PR ${m[2]} of ${m[3]}: ${esc(m[4])}</div><div class="prs">${Array.from({length: +m[3]}, (_, i) => cell(i + 1 < +m[2] || j.status === "done" ? "past" : i + 1 === +m[2] && !finished ? "now" : "clean", {text: i + 1})).join("")}</div>`;
    }
    const cur = STOPS.findIndex(s => s.stages.includes(j.stage)), L = j.live;
    STOPS.forEach((s, i) => {
      const el = $(`.stop[data-k=${s.k}]`), mine = all.filter(x => s.agents.includes(who(x)) && say(x) && (s.k !== "fix" || s.stages.includes(x.stage)));
      const state = j.status === "done" || i < cur ? "ok" : i === cur ? finished ? "fail" : "run" : "";
      if (el.dataset.s !== state) { el.dataset.s = state; el.className = "stop " + state; $("i", el).innerHTML = state === "ok" ? "✓" : state === "fail" ? "✕" : ICON[s.k]; }
      let d = mine.length ? say(mine[mine.length - 1]) : "", r = "";
      if (s.k === "baseline") { const t = all.find(x => x.name === "run_tests" && x.stage === "baseline"); if (t) d = say(t); }
      if (s.k === "scout" || s.k === "reviewer") { const n = mine.filter(x => x.kind === "finding").length; r = n ? `${n} found` : ""; }
      if (s.k === "fix") { const c = v => all.filter(x => x.kind === "verdict" && x.name === v).length, v = c("VERIFIED"), x = c("REJECTED"); r = [v && `${v} proven`, x && `${x} rejected`].filter(Boolean).join(", "); }
      if (state === "run" && L?.agent && s.agents.includes(L.agent)) d = L.phase === "reading prompt" ? "Gemma is reading the code…" : "Gemma is writing…";
      $("p", el).textContent = state ? d : ""; $("b", el).textContent = r;
    });
    if (L?.agent) {
      $("#thd").innerHTML = `<b>${esc(aiName(L.model))}</b><span>as ${esc(NAMES[L.agent] || L.agent)}</span><span class="sp"></span><span>${fmtS(L.elapsed)}, ${plural(L.tokens, "token")}</span>`;
      $("#tpre").innerHTML = `${L.phase === "reading prompt" ? `<em>Reading about ${fmtN(L.est_prompt)} tokens…</em>\n` : ""}${L.thinking ? `<em>${esc(L.thinking.slice(-1200))}</em>\n` : ""}${esc(L.text.slice(-3000))}<span class="cur"></span>`;
      $("#tpre").scrollTop = 1e6;
    } else {
      // between model calls, show what it has produced so far
      const said = all.filter(s => s.ok !== false && (s.kind === "finding" || (s.kind === "patch" && s.meta?.diff)));
      if (said.length) { $("#thd").innerHTML = "<b>So far</b>"; $("#tpre").textContent = said.map(s => s.kind === "finding" ? `Found: ${s.result}\n${s.reasoning}` : `Fix: ${s.reasoning}\n${s.meta.diff.split("\n").filter(l => /^[+-](?![+-]{2} )/.test(l)).join("\n")}`).join("\n\n"); } else if (finished) $("#tpre").innerHTML = "<em>The model wasn't needed for this one.</em>";
    }
    if (finished) {
      LS.set("activeJob", null); $("#stop").remove(); refreshConfig();
      if (j.status === "error") $("#after").innerHTML = `<div class="note bad" style="margin-bottom:16px"><b>The run failed.</b> ${esc(j.error)}</div>`;
      else if (j.status === "cancelled") $("#after").innerHTML = `<div class="note" style="margin-bottom:16px">You stopped this run. Nothing was saved.</div>`;
      else if (j.kind === "review") { await wait(700); if (nav === NAV) location.replace("#run/" + j.result); }
      else $("#after").innerHTML = `<div class="panel row" style="margin-bottom:16px"><b>Benchmark finished.</b><span class="sp"></span><a class="btn main" href="#bench">See the results</a></div>`;
      return;
    }
    await wait(500);
  }
}

/* ---------- result ---------- */
function download(name, text) { const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([text], {type: "text/plain"})); a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000); }
const copy = (t, m = "Copied") => navigator.clipboard.writeText(t).then(() => toast(m), () => toast("The browser blocked copying"));
async function viewRun(nav, id) {
  const r = await api("/api/runs/" + encodeURIComponent(id)); if (nav !== NAV) return;
  const e = r.evaluation, m = e.metrics, L = r.llm, b = r.baseline, c = r.combined, by = s => r.findings.filter(f => f.status === s);
  const posted = by("posted"), held = by("held"), dropped = by("dropped"), proven = posted.filter(f => f.patch?.verdict === "VERIFIED").length;
  const fixes = posted.filter(f => f.patch?.diff), patch = c?.ok && c.diff ? c.diff : fixes.length === 1 ? fixes[0].patch.diff : "";
  const fixed = new Set(posted.flatMap(f => f.patch?.fixed_tests || [])), left = new Set((c?.remaining_failures || []).map(x => x.id || x));
  const [head, sub] = posted.length
    ? [proven === posted.length ? `${plural(posted.length, "bug")} found, ${posted.length > 1 ? "every fix" : "fix"} proven` : `${plural(posted.length, "bug")} found${proven ? `, ${proven} proven by tests` : ""}`, held.length ? `${plural(held.length, "more suspicion")} held back, because no test proves ${held.length > 1 ? "them" : "it"}.` : fixes.length ? fixes.length > 1 ? "The fixes are ready to use." : "The fix is ready to use." : "There's no tested fix, so read these closely."]
    : held.length ? ["No proven bugs", `${plural(held.length, "suspicion")} held for you to check. No test could prove ${held.length > 1 ? "them" : "it"}.`]
    : ["Looks good", b.ran ? `Nothing to report. ${b.failed ? `${plural(b.failed, "test")} still ${b.failed > 1 ? "fail" : "fails"}.` : `All ${b.passed} tests pass.`}` : "Nothing to report."];
  const failing = b.failing || [], total = b.passed + b.failed;
  $("#view").innerHTML = `<div class="enter">
    <div class="row small mut"><a href="#history">History</a><span>${esc(r.created)}</span>${engineTag(r.options.engine, r.options.model || r.options.local_model)}${/^https:\/\//.test(r.meta?.url || "") ? `<a href="${esc(r.meta.url)}" target="_blank" rel="noopener">Open on GitHub</a>` : ""}</div>
    <div class="flip"><div class="sub" style="margin:0 0 6px">${esc(r.title)}</div><h1>${head}</h1><div class="sub">${sub}</div>
      ${failing.length ? `<div class="tests">${failing.slice(0, 6).map(t => { const ok = fixed.has(t.id) && !left.has(t.id); return `<div class="test"><span class="sw ${ok ? "go" : ""}" role="img" aria-label="${ok ? "Was failing, now passes" : "Still failing"}"></span><code>${esc(t.id.split("::").pop())}</code><small>${ok ? "was failing, now passes" : "still failing"}</small></div>`; }).join("")}${failing.length > 6 ? `<small class="sub">and ${failing.length - 6} more failing tests</small>` : ""}</div>` : ""}
      <div class="facts">${b.ran ? `<div><b>${b.passed} of ${total}</b>tests passed before</div>` : ""}${c?.ok && c.passed != null ? `<div><b>${c.passed} of ${c.passed + c.failed}</b>pass with ${fixes.length > 1 ? "the fixes" : "the fix"}</div>` : ""}<div><b>${m.patch_attempts}</b>${m.patch_attempts === 1 ? "fix" : "fixes"} tried</div><div><b>${fmtS(r.seconds)}</b>start to finish</div></div>
      <div class="row" style="margin-top:26px">${patch ? `<button class="btn" id="dl">Download the ${fixes.length > 1 ? "fixes" : "fix"} (.patch)</button>` : ""}<button class="btn" id="cp">Copy PR comment</button></div></div>
    ${b.missing_modules?.length ? `<div class="note">Skipped ${plural(b.unrunnable?.length || 0, "test file")} that need packages you don't have (${b.missing_modules.map(esc).join(", ")}). Tick "Install the repo's Python packages" next time to include them.</div>` : ""}
    ${r.unexplained?.length ? `<div class="note">${plural(r.unexplained.length, "failing test")} not explained by any finding: ${r.unexplained.map(t => `<code>${esc(t.id)}</code>`).join(", ")}</div>` : ""}
    ${r.findings.length ? `<section><h2>Findings</h2>${posted.concat(held).map(findingHtml).join("")}${dropped.length ? `<details><summary>${plural(dropped.length, "made-up claim")} discarded</summary><div style="margin-top:14px">${dropped.map(findingHtml).join("")}</div></details>` : ""}</section>` : ""}
    <section><h2>Replay the review</h2><div class="panel" id="replay"></div></section>
    <section><div class="tabs" role="tablist">${["The change", "PR comment", "Every step", "Quality score"].map((t, i) => `<button role="tab" aria-selected="${!i}" data-i="${i}">${t}</button>`).join("")}</div><div class="tabbody" role="tabpanel"></div></section></div>`;
  const tabs = [
    () => diffHtml(r.diff) || `<p class="mut">No diff was saved.</p>`,
    () => `<pre class="raw" style="margin:0">${esc(r.review_markdown)}</pre>`,
    () => `<div class="panel log" style="padding:8px 0">${r.trajectory.map(s => logRow(s, ms(s.ms))).join("")}</div>`,
    () => `<p>How cleanly the agents worked: <b>${e.score == null ? "–" : e.score.toFixed(2)}</b> out of 1.</p><table style="margin:12px 0;max-width:420px"><tr><th>Agent</th><th>Score</th></tr>${Object.entries(e.by_agent).map(([k, v]) => `<tr><td>${esc(NAMES[k] || k)}</td><td>${v == null ? "–" : v.toFixed(2)}</td></tr>`).join("")}</table>
      <p class="row">${e.failures.length ? e.failures.map(x => `<span class="tag bad">${esc(x.mode.replace(/_/g, " "))}</span>`).join("") : "No problems in this run."}</p>${L ? `<p class="mut small" style="margin-top:12px">${esc(L.model)} was called ${plural(L.calls, "time")}, read ${fmtN(L.prompt_tokens)} tokens and wrote ${fmtN(L.out_tokens)} in ${L.seconds}s.</p>` : ""}`];
  const show = i => { $$(".tabs button").forEach(x => x.setAttribute("aria-selected", +x.dataset.i === i)); $(".tabbody").innerHTML = tabs[i](); };
  $(".tabs").onclick = ev => { const x = ev.target.closest("button"); if (x) show(+x.dataset.i); }; show(0);
  replay($("#replay"), r.trajectory, nav);
  $("#cp").onclick = () => copy(r.review_markdown, "PR comment copied");
  if (patch) $("#dl").onclick = () => download(`${r.id}-fixes.patch`, patch.endsWith("\n") ? patch : patch + "\n");
  $$("[data-cp]").forEach(x => x.onclick = () => copy(r.findings.find(f => f.id === x.dataset.cp).patch.diff, "Fix copied"));
  $$("[data-fb]").forEach(x => x.onclick = async () => {
    const [fid, dec] = x.dataset.fb.split("|"), f = r.findings.find(y => y.id === fid), decision = f.feedback === dec ? null : dec;
    try {
      const s = await api("/api/feedback", {run_id: r.id, finding_id: fid, decision, rule: f.rule}); f.feedback = decision;
      $$("[data-fb]", x.parentElement).forEach(y => y.classList.toggle("on", y.dataset.fb === `${fid}|${decision}`));
      toast(s.acceptance_rate == null ? "Vote removed" : `Saved. You agree ${pct(s.acceptance_rate)} of the time`);
    } catch (er) { toast(er.message); }
  });
}
function findingHtml(f) {
  const p = f.patch, att = f.attempts || [], ai = /^(gemma|qwen|local)/.test(String(f.source));
  const [cls, label] = f.status === "posted" ? p?.verdict === "VERIFIED" ? ["ok", "✓ Proven by a test"] : p ? ["ok", "✓ Safe fix"] : ["bad", "! No tested fix"] : f.status === "held" ? ["held", "? Held, not proven"] : ["", "Discarded"];
  const vt = {VERIFIED: ["ok", "✓ Proven"], SAFE: ["ok", "✓ Safe"], REJECTED: ["bad", "✕ Rejected"]};
  return `<article class="panel finding"><div class="row"><span class="tag ${cls}">${label}</span><span class="tag">${ai ? `Found by ${aiName(f.source)}` : "Found by a rule"}</span><span class="tag">${esc(f.severity)} severity</span><span class="sp"></span>
      ${f.status !== "dropped" ? `<button class="btn sm ${f.feedback === "accept" ? "on" : ""}" data-fb="${esc(f.id)}|accept">Agree</button><button class="btn sm ${f.feedback === "reject" ? "on" : ""}" data-fb="${esc(f.id)}|reject">Disagree</button>` : ""}</div>
    <h3>${prose(f.title)}</h3><div class="where">${esc(f.file)}:${f.line}${f.func ? `, in ${esc(f.func)}()` : ""}</div><p>${prose(f.explanation)}</p>
    ${p ? diffHtml(p.diff) : f.quote ? `<pre class="raw">${esc(f.quote)}</pre>` : ""}
    <div class="why">${p?.rationale ? prose(p.rationale) + "<br>" : ""}${prose(f.decision)}</div>${p?.diff ? `<button class="btn sm" style="margin-top:12px" data-cp="${esc(f.id)}">Copy this fix</button>` : ""}
    ${att.length && (att.length > 1 || !p) ? `<details style="margin-top:16px"><summary>${plural(att.length, "attempt")} at a fix</summary>${att.map(a => `<div style="margin-top:16px"><div class="row small"><b>Attempt ${a.attempt}</b><span class="tag ${vt[a.verdict]?.[0] || ""}">${vt[a.verdict]?.[1] || esc(a.verdict)}</span><span class="mut">${AI_BY[a.by] || "rule recipe"}</span></div>
      <div class="checks">${Object.entries(a.checks || {}).map(([k, v]) => `<span class="tag ${v === true ? "ok" : v === false ? "bad" : ""}">${v === true ? "✓" : v === false ? "✕" : "–"} ${esc(k.replace(/_/g, " "))}</span>`).join("")}</div><div class="small mut">${esc(a.why)}</div>${diffHtml(a.diff)}</div>`).join("")}</details>` : ""}</article>`;
}
function replay(box, traj, nav) {  // who did what, when: one lane per agent, drawn from the saved step times
  const steps = traj.filter(s => s.t && say(s)); if (steps.length < 2) { box.innerHTML = `<p class="mut">This review has no timing data.</p>`; return; }
  const W = 1080, X = 92, H = 34, lanes = Object.keys(NAMES), t0 = Math.min(...steps.map(s => s.t - (s.ms || 0) / 1000)), T = Math.max(.1, steps[steps.length - 1].t - t0);
  const x = t => X + (t - t0) / T * (W - X - 14), y = s => lanes.indexOf(who(s)) * H + 8;
  const raw = T / 5, mag = 10 ** Math.floor(Math.log10(raw)), tick = [1, 2, 5, 10].map(k => k * mag).find(k => k >= raw), ticks = []; for (let v = 0; v <= T; v += tick) ticks.push(v);
  const base = lanes.length * H + 8, tipOf = s => `${NAMES[who(s)]}: ${say(s)}${s.ms ? ` (${ms(s.ms)})` : ""}`;
  box.innerHTML = `<div class="scroll"><svg class="lanes" style="min-width:940px" viewBox="0 0 ${W} ${base + 24}" role="img" aria-label="Timeline of ${steps.length} steps over ${fmtS(T)}. The Every step tab lists them.">
      ${ticks.map(v => `<line x1="${x(t0 + v)}" x2="${x(t0 + v)}" y1="0" y2="${base}"/><text x="${x(t0 + v)}" y="${base + 18}" text-anchor="middle">${+v.toFixed(2)}s</text>`).join("")}
      ${lanes.map((k, i) => `<text class="nm" x="0" y="${i * H + 22}">${NAMES[k]}</text>`).join("")}
      ${steps.map((s, i) => { const w = Math.max(4, (s.ms || 0) / 1000 / T * (W - X - 14)), a = Math.max(X, x(s.t) - w); return `<rect class="bar" data-b="${i}" x="${a}" y="${y(s)}" width="${w}" height="18" rx="2"/>`; }).join("")}
      <line class="cursor" y1="0" y2="${base}"/>
      ${steps.map((s, i) => { const w = Math.max(10, (s.ms || 0) / 1000 / T * (W - X - 14)); return `<rect class="hit" data-i="${i}" data-tip="${esc(tipOf(s))}" x="${x(s.t) - w}" y="${y(s) - 6}" width="${w + 3}" height="30"/>`; }).join("")}</svg></div>
    <div class="player"><button class="btn main sm" id="play">Play</button><input type="range" min="0" max="${steps.length - 1}" value="${steps.length - 1}" aria-label="Step"><span class="small mut" id="pos"></span></div><div class="caption" aria-live="off"></div>`;
  const range = $("input", box), bars = $$(".bar", box), cur = $(".cursor", box), play = $("#play", box); let playing = false;
  const at = i => { range.value = i; bars.forEach((b, k) => b.setAttribute("class", "bar" + (k < i ? " past" : k === i ? " cur" : ""))); const p = x(steps[i].t); cur.setAttribute("x1", p); cur.setAttribute("x2", p); $("#pos", box).textContent = `${i + 1} of ${steps.length}`; $(".caption", box).innerHTML = `<b>${NAMES[who(steps[i])]}</b> ${esc(say(steps[i]))}`; };
  const halt = () => { playing = false; play.textContent = "Play"; };
  range.oninput = () => { halt(); at(+range.value); };
  box.onclick = e => { const h = e.target.closest(".hit"); if (h) { halt(); at(+h.dataset.i); } };
  play.onclick = async () => {
    if (playing) return halt();
    playing = true; play.textContent = "Pause"; let i = +range.value >= steps.length - 1 ? 0 : +range.value;
    while (playing && nav === NAV && i < steps.length) { at(i++); await wait(["finding", "verdict", "llm", "patch"].includes(steps[i - 1].kind) ? 850 : 260); if (playing && +range.value !== i - 1) return; }
    halt();
  };
  at(steps.length - 1);
}

/* ---------- history ---------- */
async function viewHistory(nav) {
  const runs = await api("/api/runs"); if (nav !== NAV) return;
  const f = {q: "", out: "", bench: LS.get("showBench", false)};
  $("#view").innerHTML = `<div class="enter"><h1>History</h1><div class="row" style="margin-top:20px"><input class="in" id="hq" type="search" placeholder="Filter by title or model" aria-label="Filter reviews" style="flex:1 1 220px">
    <select class="in" id="ho" aria-label="Outcome"><option value="">Any outcome</option>${Object.entries(OUT).map(([k, v]) => `<option value="${k}">${v[1]}</option>`).join("")}</select>
    <label class="check"><input type="checkbox" id="hb" ${f.bench ? "checked" : ""}> Include benchmark runs</label></div><div id="hl"></div></div>`;
  const draw = () => {
    const rows = runs.filter(r => (f.bench || !r.bench) && (!f.out || outcome(r) === f.out) && `${r.title} ${r.model || "rules"}`.toLowerCase().includes(f.q.toLowerCase())), days = {};
    rows.forEach(r => (days[r.created.slice(0, 10)] ||= []).push(r));
    $("#hl").innerHTML = Object.entries(days).map(([d, l]) => `<h2 class="day">${new Date(d + "T12:00").toLocaleDateString(undefined, {weekday: "long", day: "numeric", month: "long", year: "numeric"})}</h2><div class="list">${l.map(r => { const k = outcome(r), p = r.metrics.posted ?? 0, h = r.metrics.held ?? 0;
      return `<a href="#run/${encodeURIComponent(r.id)}">${cell(k)}<span><span class="t">${esc(r.title)}</span><span class="s">${p || h ? [p && plural(p, "bug") + (k === "proven" ? p > 1 ? ", with a proven fix" : ", fix proven" : ""), h && `${h} held`].filter(Boolean).join(", ") : "Nothing found"}</span></span><span class="k">${r.engine === "gemma" ? esc(r.model || "gemma") : "rules"}, ${fmtS(r.seconds)}, ${esc(r.created.slice(11, 16))}</span></a>`; }).join("")}</div>`).join("")
      || `<div class="panel" style="margin-top:22px">${runs.length ? "No reviews match. Clear the filter, or include benchmark runs." : `No reviews yet. <a href="#home">Start your first one</a>.`}</div>`;
  };
  $("#hq").oninput = e => { f.q = e.target.value; draw(); }; $("#ho").onchange = e => { f.out = e.target.value; draw(); };
  $("#hb").onchange = e => { f.bench = e.target.checked; LS.set("showBench", f.bench); draw(); }; draw();
}

/* ---------- benchmark ---------- */
const SETUPS = {full: "everything on", "no-retry": "no second tries", "no-gate": "fixes not tested", "no-scope": "flags old lines too", baseline: "all safeguards off"};
async function viewBench(nav) {
  const d = await api("/api/bench"); if (nav !== NAV) return; SUITE = d.suite;
  const ready = CFG?.ollama?.ready, latest = {};
  for (const x of d.results) {  // newest first; short runs (a few PRs only) never replace a full one
    if (x.rows.length < d.suite.length) continue;
    const eng = ENGINES[x.engine] || x.engine, model = eng === "gemma" ? x.options?.model || (x.engine === "qwen" ? "qwen" : "gemma") : "rules only";
    latest[x.config + "|" + model] ||= {...x, model};
  }
  const order = Object.keys(SETUPS), isAI = x => x.model !== "rules only";
  const rows = Object.values(latest).sort((a, b) => order.indexOf(a.config) - order.indexOf(b.config) || isAI(b) - isAI(a) || (a.created < b.created ? 1 : -1)), top = rows[0];
  $("#view").innerHTML = `<div class="enter"><h1>Benchmark</h1><p class="mut" style="margin-top:8px;max-width:65ch">${d.suite.length} pull requests with known answers and ${d.suite.reduce((a, p) => a + p.expected.length, 0)} planted bugs. Switch safeguards off to see what each one is worth.</p>
    <div class="row" style="margin-top:22px"><select class="in" id="bc" aria-label="Setup">${order.map(c => `<option value="${c}">${c} (${SETUPS[c]})</option>`).join("")}<option value="all">all five setups</option></select>
      <select class="in" id="be" aria-label="Engine"><option value="gemma" ${ready ? "" : "disabled"}>Gemma + rules</option><option value="rules" ${ready ? "" : "selected"}>Rules only</option></select>
      <select class="in" id="bo" aria-label="Which PRs"><option value="">All 14 PRs, about a minute</option><option value="1,3,12,14">4 PRs</option><option value="12">PR 12 only</option></select><button class="btn main" id="brun">Run benchmark</button></div><div class="err" id="berr" role="alert"></div>
    ${top ? `<div class="facts"><div><b>${pct(top.summary.task_success)}</b>handled perfectly</div><div><b>${top.summary.found} of ${top.summary.bugs}</b>bugs found</div><div><b>${top.summary.false_positives}</b>false alarms</div><div><b>${fmtS(top.seconds)}</b>for all ${top.rows.length}</div></div><p class="small mut" style="margin-top:6px">Latest full run with ${esc(top.model)}</p>` : ""}
    <section><h2>Every setup, every PR</h2>${rows.length ? `<div class="panel scroll"><table class="matrix"><tr><th>Setup</th>${d.suite.map(p => `<th data-tip="${esc(p.repo + ": " + p.title)}">${p.n}</th>`).join("")}<th class="v">Perfect</th><th class="v">Found</th><th class="v">False alarms</th><th class="v">Time</th></tr>
      ${rows.map(x => { const s = x.summary; return `<tr><td><b>${esc(x.config)}</b> <span class="mut small">${esc(SETUPS[x.config] || "")}</span><br><span class="small mut">${esc(x.model)}</span></td>${d.suite.map(p => { const w = x.rows.find(q => q.n === p.n); if (!w) return "<td></td>";
        const why = w.success ? "Handled perfectly" : [w.missed.length && `missed ${w.missed.join(", ")}`, w.false_positives && plural(w.false_positives, "false alarm"), w.patches_broken && plural(w.patches_broken, "broken fix"), !w.missed.length && w.fixed < w.expected && "bug found but not fixed"].filter(Boolean).join(", ") || "Not perfect";
        return `<td>${cell(w.success ? "proven" : "found", {href: "#run/" + encodeURIComponent(w.run_id), text: w.success ? "✓" : "✕", tip: `PR ${w.n}: ${w.title}\n${why}`})}</td>`; }).join("")}
        <td class="v"><b>${pct(s.task_success)}</b></td><td class="v">${s.found}/${s.bugs}</td><td class="v">${s.false_positives}</td><td class="v">${fmtS(x.seconds)}</td></tr>`; }).join("")}</table></div>
      <div class="legend"><span>${cell("proven")}Handled perfectly</span><span>${cell("found", {text: "✕"})}Missed a bug or raised a false alarm</span></div><p class="small mut" style="margin-top:10px">Times come from different computers, so compare results rather than speed.</p>` : `<div class="panel">No full results yet. Run the benchmark to fill this in.</div>`}</section></div>`;
  $("#brun").onclick = async () => {
    const only = $("#bo").value ? $("#bo").value.split(",").map(Number) : null; $("#brun").disabled = true;
    try { const j = await api("/api/bench", {config: $("#bc").value, engine: $("#be").value, only}); LS.set("activeJob", j.id); location.hash = "#live/" + j.id; }
    catch (e) { $("#berr").textContent = e.message; $("#brun").disabled = false; }
  };
}

/* ---------- model ---------- */
async function viewSettings(nav) {
  await refreshConfig(); if (nav !== NAV) return;
  if (!CFG) throw new Error("The server isn't answering. Start it again with OPEN.command.");
  const o = CFG.ollama, s = o.settings, v = CFG.stats;
  $("#view").innerHTML = `<div class="enter" style="max-width:720px"><h1>Model</h1><p class="mut row" style="margin-top:8px"><span class="dot ${o.ready ? o.loaded ? "ok" : "warn" : "bad"}"></span>${!o.server ? "Ollama isn't running. Open the Ollama app, then come back." : !o.ready ? "No Gemma model yet. Run <code>ollama pull gemma4:26b-nvfp4</code>." : `${esc(o.model)} is ${o.loaded ? "loaded and ready" : "asleep. It wakes on the first review"}`}</p>
    <form class="panel" style="margin-top:22px" id="sf"><label class="field"><span>Gemma model</span><select class="in" id="s-model" style="width:100%"><option value="">Automatic (gemma4:26b-nvfp4 if installed)</option>${o.models.map(m => `<option value="${esc(m.name)}" ${m.name === s.model ? "selected" : ""}>${esc(m.name)}, ${m.size_gb} GB</option>`).join("")}</select><small>The Reviewer and Patcher both use it.</small></label>
      <label class="check field" style="display:flex"><input type="checkbox" id="s-think" ${s.think ? "checked" : ""}> Think before answering (slower, can be sharper)</label>
      <details><summary>Advanced</summary><div class="row" style="margin-top:14px;align-items:flex-start;gap:18px">
        ${[["temp", "Temperature", s.temperature, 'type="number" step="0.05" min="0" max="1"'], ["ctx", "Context tokens", s.num_ctx, 'type="number" step="1024" min="2048" max="32768"'], ["turns", "Most review turns", s.max_turns, 'type="number" min="2" max="12"'], ["keep", "Keep loaded for", s.keep_alive, 'pattern="-?\\d+(ms|s|m|h)?" title="For example 10m or 1h"']].map(([k, t, val, a]) => `<label class="field"><span>${t}</span><input class="in" id="s-${k}" ${a} value="${esc(val)}" required style="width:130px"></label>`).join("")}</div><p class="small mut">Gemma uses about 17 GB of memory while loaded. A shorter time frees it sooner.</p></details>
      <div class="row" style="margin-top:20px"><button class="btn main">Save</button><button class="btn" type="button" id="warm" ${o.ready ? "" : "disabled"}>Load model now</button><span class="small mut" id="smsg" role="status"></span></div></form>
    <section><h2>Your votes</h2><p class="mut">${v.acceptance_rate == null ? "None yet. Use Agree and Disagree on a finding to track how often the agents get it right." : `You agree with ${pct(v.acceptance_rate)} of findings (${v.accepted} agreed, ${v.rejected} disagreed).`}</p></section>
    <section><h2>Privacy</h2><p class="mut">Gemma runs in Ollama on this computer, so your code stays here. The app goes online only to fetch public GitHub repos, and packages if you ask for them.</p></section>
    <section><h2>Previous design</h2><p class="mut">The old look is still available at <a href="/classic">/classic</a>.</p></section></div>`;
  const msg = $("#smsg");
  $("#sf").onsubmit = async e => { e.preventDefault(); try { await api("/api/settings", {model: $("#s-model").value, think: $("#s-think").checked, temperature: +$("#s-temp").value, num_ctx: +$("#s-ctx").value, max_turns: +$("#s-turns").value, keep_alive: $("#s-keep").value}); msg.textContent = "Saved"; refreshConfig(); } catch (x) { msg.textContent = x.message; } };
  $("#warm").onclick = async e => { e.target.disabled = true; msg.textContent = "Loading…"; try { const r = await api("/api/warmup", {}); msg.textContent = r.ok ? `Loaded in ${r.seconds}s` : r.error; } catch (x) { msg.textContent = x.message; } e.target.disabled = false; refreshConfig(); };
}

/* ---------- search (Cmd K) ---------- */
async function palette() {
  if ($("dialog")) return;
  const d = dialog(`<input placeholder="Search reviews, demos and pages" aria-label="Search"><div class="res"></div>`, "pal"), inp = $("input", d), res = $(".res", d);
  const go = h => () => { location.hash = h; };
  const items = [["New review", "Page", go("#home")], ["History", "Page", go("#history")], ["Benchmark", "Page", go("#bench")], ["Model settings", "Page", go("#settings")], ["Switch light or dark", "Action", flipTheme]];
  let shown = [], sel = 0;
  const draw = () => {
    const w = inp.value.toLowerCase().split(/\s+/).filter(Boolean); shown = items.filter(i => w.every(x => (i[0] + " " + i[1]).toLowerCase().includes(x))).slice(0, 40); sel = Math.min(sel, Math.max(0, shown.length - 1));
    res.innerHTML = shown.map((i, k) => `<button class="${k === sel ? "on" : ""}" data-k="${k}"><span>${esc(i[0])}</span><span class="mut small">${esc(i[1])}</span></button>`).join("") || `<p class="mut" style="padding:14px">Nothing matches.</p>`;
    $(".on", res)?.scrollIntoView({block: "nearest"});
  };
  const run = k => { const i = shown[k]; if (i) { d.close(); i[2](); } };
  inp.oninput = () => { sel = 0; draw(); };
  inp.onkeydown = e => { const s = {ArrowDown: 1, ArrowUp: -1}[e.key]; if (s) { e.preventDefault(); sel = (sel + s + shown.length) % (shown.length || 1); draw(); } else if (e.key === "Enter") { e.preventDefault(); run(sel); } };
  res.onclick = e => { const b = e.target.closest("[data-k]"); if (b) run(+b.dataset.k); };
  draw();
  const [suite, runs] = await Promise.all([loadSuite(), api("/api/runs").catch(() => [])]);
  suite.forEach(p => items.push([`${p.repo}: ${p.title}`, "Demo " + p.n, () => { pickDemo = p.n; location.hash === "#home" ? route() : location.hash = "#home"; }]));
  runs.forEach(r => items.push([r.title, `${OUT[outcome(r)][1]}, ${r.created.slice(0, 16)}`, go("#run/" + encodeURIComponent(r.id))]));
  if (d.open) draw();
}
function flipTheme() {
  const now = document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme:dark)").matches ? "dark" : "light"), t = now === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = t; LS.set("theme", t);
}
$("#find").onclick = palette; $("#theme").onclick = flipTheme;
addEventListener("keydown", e => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); palette(); }
  else if (e.key === "/" && !$("dialog") && !/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName) && $("#q")) { e.preventDefault(); $("#q").focus(); }
});

/* ---------- tooltips ---------- */
const tipEl = $("#tip"), hideTip = () => { tipEl.hidden = true; };
function showTip(e) {
  const t = e.target.closest?.("[data-tip]"); if (!t) return hideTip();
  tipEl.textContent = t.dataset.tip; tipEl.hidden = false;
  const r = t.getBoundingClientRect(), w = tipEl.offsetWidth, h = tipEl.offsetHeight, mid = r.width > 200 && e.clientX ? e.clientX : r.left + r.width / 2;
  tipEl.style.left = Math.max(8, Math.min(innerWidth - w - 8, mid - w / 2)) + "px";
  tipEl.style.top = (r.top - h - 9 > 4 ? r.top - h - 9 : r.bottom + 9) + "px";
}
addEventListener("pointerover", showTip); addEventListener("focusin", showTip); addEventListener("scroll", hideTip, true);

/* ---------- router ---------- */
const VIEWS = {home: viewHome, live: viewLive, history: viewHistory, runs: viewHistory, run: viewRun, bench: viewBench, settings: viewSettings};
const TITLES = {history: "History", runs: "History", run: "Review", bench: "Benchmark", settings: "Model"};
async function route() {
  const nav = ++NAV, [p, arg] = (location.hash.slice(1) || "home").split("/"), tab = {live: "home", run: "history", runs: "history"}[p] || p;
  hideTip(); $$("#nav a").forEach(a => { const on = a.hash === "#" + tab; a.classList.toggle("on", on); on ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"); });
  document.title = (TITLES[p] ? TITLES[p] + " · " : "") + "PR Review Agents"; scrollTo(0, 0);
  try { await (VIEWS[p] || viewHome)(nav, arg && decodeURIComponent(arg)); }
  catch (e) { if (nav === NAV) $("#view").innerHTML = `<h1>That didn't load</h1><div class="note bad">${esc(e.status === 404 ? "This review doesn't exist any more." : e.message)}</div><p style="margin-top:16px"><a class="btn" href="#home">Back to start</a></p>`; }
}
addEventListener("hashchange", route);
refreshConfig().then(route);
setInterval(refreshConfig, 15000);
