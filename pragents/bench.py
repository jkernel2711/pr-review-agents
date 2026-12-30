"""Benchmark suite: 8 small git repos, 14 PRs with labelled ground truth.

Some PRs introduce real bugs (with tests that expose them), some are clean,
some contain decoys that look suspicious but are fine, and one has a logic bug
no static rule can see. Running the suite under different pipeline configs
(ablations) shows which component fixes which failure mode.
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from .orchestrator import DATA, run_review
from .workspace import git, rmtree

BENCH = DATA / "bench"
RESULTS = DATA / "bench_results"

CONFIGS = {
    "full":     dict(scope_to_diff=True,  gate=True,  retry=True),
    "no-retry": dict(scope_to_diff=True,  gate=True,  retry=False),
    "no-gate":  dict(scope_to_diff=True,  gate=False, retry=True),
    "no-scope": dict(scope_to_diff=False, gate=True,  retry=True),
    "baseline": dict(scope_to_diff=False, gate=False, retry=False),
}

T = '''import pytest  # noqa: F401
'''

REPOS = {
    "inventory": {
        "base": {
            "inventory.py": '''"""Tiny inventory module."""


def make_item(name, qty=1):
    return {"name": name, "qty": qty}


def total_qty(items):
    return sum(i["qty"] for i in items)


def lookup(key, cache={}):
    if key not in cache:
        cache[key] = key.upper()
    return cache[key]
''',
            "tests/test_inventory.py": T + '''from inventory import make_item, total_qty


def test_total():
    assert total_qty([make_item("a", 2), make_item("b", 3)]) == 5
'''},
        "prs": [
            {"branch": "feature/tags", "title": "Add tagging support",
             "append": {"inventory.py": '''

def tag_item(item, tag, tags=[]):
    tags.append(tag)
    item["tags"] = tags
    return item
''', "tests/test_inventory.py": '''

def test_tags_are_independent():
    from inventory import tag_item
    a = tag_item(make_item("a"), "red")
    b = tag_item(make_item("b"), "blue")
    assert a["tags"] == ["red"]
    assert b["tags"] == ["blue"]
'''}, "expected": [{"file": "inventory.py", "rule": "mutable-default", "func": "tag_item"}]},
            {"branch": "feature/restock", "title": "Add restock helper",
             "append": {"inventory.py": '''

def restock(items, amount=10):
    return [dict(i, qty=i["qty"] + amount) for i in items]
''', "tests/test_inventory.py": '''

def test_restock():
    from inventory import restock
    assert restock([make_item("a", 1)], 5)[0]["qty"] == 6
'''}, "expected": []},
        ]},
    "stats": {
        "base": {
            "stats.py": '''def mean(xs):
    if not xs:
        raise ValueError("mean of empty data")
    return sum(xs) / len(xs)
''',
            "tests/test_stats.py": T + '''from stats import mean


def test_mean():
    assert mean([1, 2, 3]) == 2
'''},
        "prs": [
            {"branch": "feature/average-score", "title": "Add average_score",
             "append": {"stats.py": '''

def average_score(scores):
    total = sum(s for s in scores if s is not None)
    return total / len(scores)
''', "tests/test_stats.py": '''

def test_average_score():
    from stats import average_score
    assert average_score([1, 2, 3]) == 2


def test_average_score_empty_raises():
    from stats import average_score
    with pytest.raises(ValueError):
        average_score([])
'''}, "expected": [{"file": "stats.py", "rule": "div-by-len", "func": "average_score"}]},
            {"branch": "feature/pairwise", "title": "Add pairwise differences",
             "append": {"stats.py": '''

def pairwise_diffs(xs):
    out = []
    for i in range(len(xs) + 1):
        if i == 0:
            continue
        out.append(xs[i] - xs[i - 1])
    return out
''', "tests/test_stats.py": '''

def test_pairwise():
    from stats import pairwise_diffs
    assert pairwise_diffs([1, 4, 9]) == [3, 5]
'''}, "expected": [{"file": "stats.py", "rule": "range-off-by-one", "func": "pairwise_diffs"}]},
            {"branch": "feature/spread", "title": "Add spread metric",
             "append": {"stats.py": '''

def spread(values):
    if len(values) < 1:
        raise ValueError("no values")
    return (max(values) - min(values)) / len(values)
''', "tests/test_stats.py": '''

def test_spread():
    from stats import spread
    assert spread([1, 3]) == 1
'''}, "expected": []},
        ]},
    "auth": {
        "base": {
            "auth.py": '''ROLES = ("admin", "editor", "viewer")


def normalize(role):
    return role.strip().lower()
''',
            "tests/test_auth.py": T + '''from auth import normalize


def test_normalize():
    assert normalize(" Admin ") == "admin"
'''},
        "prs": [
            {"branch": "feature/role-checks", "title": "Role checks and display names",
             "append": {"auth.py": '''

def is_admin(role):
    return normalize(role) is "admin"


def display_name(user):
    if user == None:
        return "anonymous"
    return user["name"]
''', "tests/test_auth.py": '''

def test_is_admin():
    from auth import is_admin
    assert is_admin(" Admin ")


def test_display_name():
    from auth import display_name
    assert display_name(None) == "anonymous"
    assert display_name({"name": "ana"}) == "ana"
'''}, "expected": [{"file": "auth.py", "rule": "is-literal", "func": "is_admin"},
                   {"file": "auth.py", "rule": "none-compare", "func": "display_name"}]},
            {"branch": "feature/permissions", "title": "Load permissions from JSON",
             "append": {"auth.py": '''

import json


def load_permissions(text):
    try:
        return json.loads(text)
    except:
        return {}


def safe_int(value):
    try:
        return int(value)
    except ValueError:
        pass
    return 0
''', "tests/test_auth.py": '''

def test_permissions():
    from auth import load_permissions, safe_int
    assert load_permissions('{"a": 1}') == {"a": 1}
    assert load_permissions("nope") == {}
    assert safe_int("x") == 0
'''}, "expected": [{"file": "auth.py", "rule": "bare-except", "func": "load_permissions"}]},
        ]},
    "greeter": {
        "base": {
            "greeter.py": '''def greet(name):
    return "Hi " + name
''',
            "tests/test_greeter.py": T + '''from greeter import greet


def test_greet():
    assert greet("Bo") == "Hi Bo"
'''},
        "prs": [
            {"branch": "feature/welcome", "title": "Personalised welcome message",
             "append": {"greeter.py": '''

def welcome(name, team):
    return "Welcome {name}, you joined {team}!"
''', "tests/test_greeter.py": '''

def test_welcome():
    from greeter import welcome
    assert welcome("Bo", "infra") == "Welcome Bo, you joined infra!"
'''}, "expected": [{"file": "greeter.py", "rule": "missing-fstring", "func": "welcome"}]},
            {"branch": "feature/templates", "title": "Template helpers",
             "append": {"greeter.py": '''

def render(template, **values):
    return template.format(**values)


def banner(title):
    return "== {title} ==".format(title=title)
''', "tests/test_greeter.py": '''

def test_banner():
    from greeter import banner, render
    assert banner("x") == "== x =="
    assert render("{a}", a=1) == "1"
'''}, "expected": []},
        ]},
    "cleaner": {
        "base": {
            "cleaner.py": '''def strip_all(items):
    return [s.strip() for s in items]
''',
            "tests/test_cleaner.py": T + '''from cleaner import strip_all


def test_strip():
    assert strip_all([" a "]) == ["a"]
'''},
        "prs": [
            {"branch": "feature/drop-negatives", "title": "Drop negative readings",
             "append": {"cleaner.py": '''

def drop_negatives(items):
    for x in items:
        if x < 0:
            items.remove(x)
    return items
''', "tests/test_cleaner.py": '''

def test_drop_negatives():
    from cleaner import drop_negatives
    assert drop_negatives([-1, -2, 3]) == [3]
'''}, "expected": [{"file": "cleaner.py", "rule": "modify-while-iterating", "func": "drop_negatives"}]},
        ]},
    "validator": {
        "base": {
            "validator.py": '''def is_email(s):
    return "@" in s and "." in s.split("@")[-1]
''',
            "tests/test_validator.py": T + '''from validator import is_email


def test_email():
    assert is_email("a@b.co")
'''},
        "prs": [
            {"branch": "feature/positive", "title": "Validate positive numbers",
             "append": {"validator.py": '''

def check_positive(x):
    assert (x > 0, "x must be positive")
    return x
''', "tests/test_validator.py": '''

def test_check_positive():
    from validator import check_positive
    assert check_positive(2) == 2
    with pytest.raises(AssertionError):
        check_positive(-1)
'''}, "expected": [{"file": "validator.py", "rule": "assert-tuple", "func": "check_positive"}]},
        ]},
    "pricing": {
        "base": {
            "pricing.py": '''def subtotal(qty, price):
    return qty * price
''',
            "tests/test_pricing.py": T + '''from pricing import subtotal


def test_subtotal():
    assert subtotal(2, 3) == 6
'''},
        "prs": [
            {"branch": "feature/bulk-discount", "title": "Bulk discount for 100+ units",
             "append": {"pricing.py": '''

def bulk_discount(qty, price):
    """10% off for orders of 100 units or more."""
    if qty > 100:
        return qty * price * 0.9
    return qty * price
''', "tests/test_pricing.py": '''

def test_bulk_discount_threshold():
    from pricing import bulk_discount
    assert bulk_discount(100, 1.0) == 90.0
'''}, "expected": [{"file": "pricing.py", "rule": "logic-error", "func": "bulk_discount"}]},
            {"branch": "feature/cart", "title": "Shopping cart",
             "append": {"pricing.py": '''

class Cart:
    def __init__(self, items=[]):
        self.items = items

    def add(self, item):
        self.items.append(item)

    def coupon_value(self, coupon):
        if coupon != None:
            return coupon.get("value", 0)
        return 0
''', "tests/test_pricing.py": '''

def test_carts_are_independent():
    from pricing import Cart
    a, b = Cart(), Cart()
    a.add("apple")
    assert b.items == []
'''}, "expected": [{"file": "pricing.py", "rule": "mutable-default", "func": "__init__"},
                   {"file": "pricing.py", "rule": "none-compare", "func": "coupon_value"}]},
        ]},
    "textutils": {
        "base": {
            "textutils.py": '''def first_word(s):
    try:
        return s.split()[0]
    except:
        return ""
''',
            "tests/test_textutils.py": T + '''from textutils import first_word


def test_first_word():
    assert first_word("hello world") == "hello"
'''},
        "prs": [
            {"branch": "feature/slugify", "title": "Add slugify",
             "append": {"textutils.py": '''

import re


def slugify(text):
    text = text.strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")
''', "tests/test_textutils.py": '''

def test_slugify():
    from textutils import slugify
    assert slugify(" Hello, World! ") == "hello-world"
'''}, "expected": []},
        ]},
}


def _write(root: Path, files: dict, append=False):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with open(p, mode, encoding="utf-8", newline="\n") as f:
            f.write(text)


def ensure_suite(force=False) -> list[dict]:
    manifest = BENCH / "manifest.json"
    if manifest.exists() and not force:
        prs = json.loads(manifest.read_text(encoding="utf-8"))
        for p in prs:  # the app folder may have been moved or copied: re-root the demo repos here
            p["path"] = str(BENCH / p["repo"])
        return prs
    rmtree(BENCH)
    BENCH.mkdir(parents=True)
    cfg = ["-c", "user.name=Bench Bot", "-c", "user.email=bench@example.invalid"]
    prs, n = [], 0
    for name, spec in REPOS.items():
        root = BENCH / name
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        _write(root, {"conftest.py": "", **spec["base"]})
        git(root, "add", "-A")
        git(root, *cfg, "commit", "-q", "-m", "initial")
        for pr in spec["prs"]:
            n += 1
            git(root, "checkout", "-q", "-b", pr["branch"], "main")
            _write(root, pr["append"], append=True)
            git(root, "add", "-A")
            git(root, *cfg, "commit", "-q", "-m", pr["title"])
            git(root, "checkout", "-q", "main")
            prs.append({"n": n, "repo": name, "path": str(root), "base": "main", "head": pr["branch"],
                        "title": pr["title"], "expected": pr["expected"]})
    manifest.write_text(json.dumps(prs, indent=1), encoding="utf-8")
    return prs


def _match(f, exp):
    return f["file"] == exp["file"] and (f["rule"] == exp["rule"] or (exp.get("func") and f.get("func") == exp["func"]))


def score_pr(run: dict, pr: dict) -> dict:
    posted = [f for f in run["findings"] if f["status"] == "posted"]
    flagged = [f for f in run["findings"] if f["status"] != "dropped"]
    hits = [e for e in pr["expected"] if any(_match(f, e) for f in posted)]
    fps = [f for f in posted if not any(_match(f, e) for e in pr["expected"])]
    flagged_fps = [f for f in flagged if not any(_match(f, e) for e in pr["expected"])]
    def works(p):
        return p and (p["verdict"] in ("VERIFIED", "SAFE") or p.get("shadow_verdict") in ("VERIFIED", "SAFE"))
    fixed = [e for e in pr["expected"] if any(_match(f, e) and (not f["fixable"] or works(f.get("patch")))
                                              for f in posted)]
    broken = [f for f in posted if f.get("patch") and not works(f["patch"])]
    success = len(fixed) == len(pr["expected"]) and not fps and not broken
    return dict(n=pr["n"], repo=pr["repo"], title=pr["title"], run_id=run["id"], expected=len(pr["expected"]),
                found=len(hits), fixed=len(fixed), false_positives=len(fps), flagged_false_positives=len(flagged_fps),
                fp_details=[f"{f['rule']}@{f['file']}:{f['line']}" for f in fps],
                missed=[e["rule"] for e in pr["expected"] if e not in hits], success=success,
                score=run["evaluation"]["score"], failure_modes=run["evaluation"]["failure_modes"],
                patches_posted=sum(1 for f in posted if f.get("patch")),
                patches_working=sum(1 for f in posted if works(f.get("patch"))), patches_broken=len(broken))


def run_bench(config="full", engine="gemma", progress=None, only=None, new_traj=None) -> dict:
    say = progress or print
    prs = ensure_suite()
    if only:
        prs = [p for p in prs if p["n"] in only]
    opts = dict(CONFIGS[config], engine=engine)
    if engine == "gemma":
        from .gemma import pick_model
        opts["model"] = pick_model()  # recorded with the result, so models can be compared
    rows, modes, t0 = [], {}, time.time()
    for i, pr in enumerate(prs, 1):
        say(f"[{config}] PR {i}/{len(prs)}: {pr['repo']} — {pr['title']}")
        run = run_review(pr["path"], pr["base"], pr["head"], title=f"{pr['repo']}: {pr['title']}", options=opts,
                         ground_truth=pr["expected"], meta={"bench": config, "pr": pr["n"]},
                         traj=new_traj() if new_traj else None)
        row = score_pr(run, pr)
        rows.append(row)
        for k, v in row["failure_modes"].items():
            modes[k] = modes.get(k, 0) + v
    posted = sum(r["found"] + r["false_positives"] for r in rows)
    flagged_fp = sum(r["flagged_false_positives"] for r in rows)
    fp = sum(r["false_positives"] for r in rows)
    res = dict(
        id=time.strftime("%Y%m%d-%H%M%S") + f"-{config}", config=config, engine=engine, options=opts,
        created=time.strftime("%Y-%m-%d %H:%M:%S"), seconds=round(time.time() - t0, 1), rows=rows,
        summary=dict(
            prs=len(rows), task_success=round(sum(r["success"] for r in rows) / max(1, len(rows)), 3),
            bugs=sum(r["expected"] for r in rows), found=sum(r["found"] for r in rows),
            fixed=sum(r["fixed"] for r in rows), false_positives=fp, flagged_false_positives=flagged_fp,
            patches_posted=sum(r["patches_posted"] for r in rows), broken_patches_posted=sum(r["patches_broken"] for r in rows),
            patch_acceptance=round(sum(r["patches_working"] for r in rows) / max(1, sum(r["patches_posted"] for r in rows)), 3),
            fp_filtered=round(1 - fp / flagged_fp, 3) if flagged_fp else None,
            precision=round(sum(r["found"] for r in rows) / posted, 3) if posted else None,
            recall=round(sum(r["found"] for r in rows) / max(1, sum(r["expected"] for r in rows)), 3),
            mean_trajectory_score=round(sum(r["score"] or 0 for r in rows) / max(1, len(rows)), 3)),
        failure_modes=modes)
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{res['id']}.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
    s = res["summary"]
    say(f"[{config}] task success {s['task_success']:.0%} · found {s['found']}/{s['bugs']} · "
        f"fixed {s['fixed']} · FPs posted {fp} (flagged {flagged_fp}) · {res['seconds']}s")
    return res


def reset_suite():
    shutil.rmtree(BENCH, ignore_errors=True)
    return ensure_suite(force=True)
