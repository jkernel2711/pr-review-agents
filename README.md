<div align="center">

# PR Review Agents

**Five agents review a pull request, write fixes, and run your tests on each one.**

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white) ![Ollama](https://img.shields.io/badge/Ollama-000000?style=flat-square&logo=ollama&logoColor=white)

<img src="docs/screenshot.jpg" width="860" alt="PR Review Agents">

</div>

A team of AI agents that reviews a pull request, writes fixes, and **proves** each fix with your tests before
anything is posted. It runs on **your own Gemma model through Ollama**: no API key, no cloud, nothing leaves the
machine, and it costs $0.

```
PR (base…head) → Scout (AST rules) → Reviewer ✦ → Patcher ✦ ⇄ Verifier (tests) → Gate → PR comment + trajectory score
                                                    ↑──── rejection reason ───┘
✦ = local Gemma model (gemma4:26b-nvfp4)
```

## Run it

```bash
git clone https://github.com/jkernel2711/pr-review-agents.git
cd pr-review-agents
./start.sh
```
On a Mac you can double-click **`OPEN.command`** instead. It installs pytest if needed, starts Ollama, pulls `gemma4:26b-nvfp4` (about 16 GB) if you have no Gemma
model, and opens http://127.0.0.1:7811/.

| Page | What you do there |
|---|---|
| Review a PR | Pick a demo PR, a local git repo (two branches, **or just your uncommitted changes**), or a public GitHub PR. Then watch the agents work live: the pipeline lights up and you see Gemma's tokens as it types them. A Stop button cancels the run. |
| History | Each review: which failing tests turned green, findings with a line-numbered diff, one-click `.patch` download, a copy-paste PR comment, Agree/Disagree votes, a step-by-step replay on a timeline, and the quality score |
| Benchmark | 14 labelled PRs across 8 repos, 5 configs (ablations), on the Gemma or Rules engine, shown as a grid of every setup against every PR |
| Model | Pick an installed Gemma model (Gemma only, by design), thinking on/off, temperature, context size, reviewer turn budget, keep-alive, warm-up |

## Reviewing anything on GitHub ($0)

Paste a link in the **GitHub** tab. The app shows the repo and its open PRs; you pick one and the agents review it.

| Link | What gets reviewed |
|---|---|
| `github.com/owner/repo` | pick an open PR, or the latest commit |
| `…/pull/123` | that PR against its base branch |
| `…/commit/<sha>` | that commit against its parent |
| `…/compare/main...feature` | `feature` against `main` |
| `…/tree/<branch>` | the branch against the default branch |

Everything is free: the code comes via anonymous `git clone` (cached in `data/github`, later reviews only fetch
changes), PR titles come from GitHub's free public API (60/hour, with a `git ls-remote` fallback that has no
limit), and the review runs on local Gemma.

**Install the repo's Python dependencies** (a checkbox, or `--deps` on the CLI) reads `requirements*.txt`,
`pyproject.toml` and `setup.cfg` without executing anything, and installs them from PyPI into an isolated venv in
`data/venvs`. That venv is cached, and your own Python is never touched. Without it, test files that can't import
are skipped and reported; they aren't counted as failures.

CLI:
```
python -m pragents review --repo C:\path\repo --base main --head feature/x
python -m pragents review --repo C:\path\repo --working          # review uncommitted changes
python -m pragents review ... --engine rules                      # no model, instant
python -m pragents github https://github.com/owner/repo/pull/123
python -m pragents github https://github.com/owner/repo --pr 42 --deps   # isolated deps venv
python -m pragents bench --config all --engine gemma
```

> **Safety:** the verifier runs the target repo's tests (`pytest`), which executes the PR's code. Only review code
> you trust, or use a VM.

## The agents

| Agent | Runs on | Job |
|---|---|---|
| **Scout** | AST rules | 10 detectors (mutable default, `range(len-…)` off-by-one, `is` on literals, `== None`, bare except, modify-while-iterating, missing f-string, assert on a tuple, divide-by-len, …). Their hits go to Gemma. |
| **Reviewer** | Gemma, tool-calling loop | Gets an annotated diff with real line numbers, the failing CI tests and the scout's hits. It can call `read_file` and `search_code`, reports bugs with `report_finding` (line plus exact quote), then calls `finish_review`. |
| **Patcher** | rules, then Gemma | Rule findings get the deterministic fix strategies first, then one Gemma attempt. Gemma findings get up to 3 Gemma attempts. Gemma answers in a JSON schema with a start line, an end line and the replacement. Each retry includes the verifier's rejection reason. |
| **Verifier** | deterministic | Runs the tests on the PR head as a baseline. For each patch: `git apply`, compile, static re-check, re-run the tests, compare with the baseline. At the end it re-tests all accepted patches together. |
| **Orchestrator / Gate** | deterministic | Drops findings whose quote isn't at the cited line (hallucinations). Gemma confidence is capped at 0.75, below the 0.8 posting bar, so **a model claim is posted only if its patch is VERIFIED** (turns a failing test green). |

**Verdicts:** VERIFIED means a failing test now passes. SAFE means the patch applies, compiles, resolves the
issue and breaks nothing. REJECTED means anything else, and the reason is sent back to the patcher.

## Speed and memory

On this Mac (M5 Pro, 24 GB) `gemma4:26b-nvfp4` runs fully on the GPU and writes at about 85 tokens/s.
* It takes about 16 GB of memory while loaded, so Ollama unloads it after 10 idle minutes (Settings → Keep loaded).
* Prompts are compact: diff hunks with line numbers, not whole files, with a budget of about 9k characters.
* The reviewer is seeded with everything it usually needs, so it often finishes in 1–2 turns.
* The patcher sees a window of about 36 lines around the bug, not the whole file.
* Thinking mode is off by default (you can turn it on in Settings).

## Benchmark

| Engine (config `full`) | Measured | Task success | Bugs found / fixed | False positives posted | Broken patches posted | Time (14 PRs) |
|---|---|---|---|---|---|---|
| ✦ Gemma 4 26B + rules | 2026-12-26, this Mac (GPU) | **100%** | **12 / 12** | 0 (the gate held 3) | 0 | ~1 min |
| ✦ Qwen 3.5 4B + rules (previous model) | 2026-11-08, older laptop (CPU) | 100% | 12 / 12 | 0 (the gate held 3) | 0 | ~12 min |
| ⚙ Rules only | 2026-11-08, older laptop (CPU) | 93% | 11 / 12 | 0 | 0 | ~47 s |

The two model rows ran on different computers, so the times don't compare the models themselves. Rules can't see the
logic bug in PR #12 (`qty > 100` where the docstring says "100 or more"); the model finds and fixes it.

## Trajectory evaluation

Every step is scored:
* **Tool calls:** 1 if ok, 0.5 if it repeats an earlier read, 0 on error.
* **Findings:** grounded (the quote matches the code) and in scope (on a changed line).
* **Patches:** ¼ each for applies, compiles, resolves the issue, no regression.

Problems are tagged with one of 14 failure modes, such as `hallucinated_location`, `out_of_scope_finding`,
`gave_up_early`, `unverified_claim_posted`, `unexplained_ci_failure`, `llm_error` and `turn_budget_exhausted`.

## Files

```
pragents/gemma.py         Ollama client (streaming, cancel, stats) + Gemma reviewer/patcher
pragents/agents.py        rules scout, rules patcher, verifier
pragents/rules.py         AST detectors + fix strategies
pragents/workspace.py     sandbox git clone, tools, trajectory
pragents/orchestrator.py  pipeline, gate, uncommitted-changes snapshot, PR markdown
pragents/evaluate.py      trajectory scoring + failure modes
pragents/bench.py         labelled benchmark + ablations
pragents/server.py        local dashboard API
web/index.html, app.css, app.js   dashboard (no CDN, works offline; ⌘K searches everything)
web/index_classic.html    the previous design, at /classic
```
