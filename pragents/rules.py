"""Static bug detectors + deterministic fix strategies.

This is the "brain" of the offline (heuristic) engine. Each rule finds a class
of real-world Python bug on an AST and knows one or more ways to fix it.
Rules with several strategies let the patcher retry with a different fix when
the verifier rejects the first one.
"""
from __future__ import annotations

import ast
import re
import warnings

RULES = {
    "mutable-default": dict(
        title="Mutable default argument", severity="high", confidence=0.9,
        explanation="`{arg}={default}` is evaluated once when `{func}` is defined, so every call "
                    "that relies on the default shares (and mutates) the same object."),
    "none-compare": dict(
        title="Comparison to None with ==/!=", severity="low", confidence=0.85,
        explanation="`== None` calls `__eq__`, which classes can override; identity (`is None`) is "
                    "the correct and faster check."),
    "is-literal": dict(
        title="Identity comparison with a literal", severity="high", confidence=0.95,
        explanation="`is` compares object identity, not value. Strings/ints built at runtime "
                    "(e.g. from `.lower()`) are different objects, so this check is unreliable."),
    "bare-except": dict(
        title="Bare except clause", severity="medium", confidence=0.8,
        explanation="`except:` also catches `KeyboardInterrupt` and `SystemExit`, hiding real "
                    "failures. Catch `Exception` (or something narrower)."),
    "swallowed-exception": dict(
        title="Exception silently swallowed", severity="low", confidence=0.5, fixable=False,
        explanation="The handler only does `pass`; if this is intentional a comment explaining why "
                    "helps reviewers."),
    "range-off-by-one": dict(
        title="Off-by-one loop bound", severity="high", confidence=0.85,
        explanation="`range(len({var}) + 1)` yields one index past the end; `{var}[{idx}]` will "
                    "raise IndexError on the last iteration."),
    "div-by-len": dict(
        title="Possible ZeroDivisionError", severity="medium", confidence=0.6,
        explanation="Dividing by `len({var})` crashes when `{var}` is empty and no guard was found "
                    "before this line."),
    "missing-fstring": dict(
        title="Placeholder string is not an f-string", severity="high", confidence=0.7,
        explanation="The string contains `{{{names}}}` placeholders that match variables in scope, "
                    "but it has no `f` prefix, so the braces are returned literally."),
    "modify-while-iterating": dict(
        title="List mutated while iterating", severity="high", confidence=0.85,
        explanation="Calling `{var}.{method}()` inside `for ... in {var}` shifts elements under "
                    "the iterator, so items get skipped."),
    "assert-tuple": dict(
        title="Assert on a tuple is always true", severity="high", confidence=0.99,
        explanation="`assert (cond, msg)` asserts a non-empty tuple, which is always truthy — the "
                    "check never fires."),
}

STRATEGIES = {"div-by-len": 2}


def rule_meta(rule: str) -> dict:
    meta = dict(title=rule, severity="medium", confidence=0.7, fixable=True, explanation="")
    meta.update(RULES.get(rule, {}))
    meta.setdefault("fixable", True)
    return meta


def n_strategies(rule: str) -> int:
    return STRATEGIES.get(rule, 1) if rule in RULES and rule_meta(rule)["fixable"] else 0


def _parse(source: str):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(source)


def compile_error(source: str, path: str = "<file>"):
    """Return a syntax-error string or None."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(source, path, "exec")
        return None
    except SyntaxError as e:
        return f"{path}:{e.lineno}: {e.msg}"


def _parents(tree):
    parents = {}
    for node in ast.walk(tree):
        for ch in ast.iter_child_nodes(node):
            parents[ch] = node
    return parents


def _enclosing(node, parents, kinds):
    cur = parents.get(node)
    while cur is not None and not isinstance(cur, kinds):
        cur = parents.get(cur)
    return cur


def enclosing_function(source: str, line: int) -> str:
    try:
        tree = _parse(source)
    except SyntaxError:
        return ""
    best = ""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= line <= (node.end_lineno or node.lineno):
                best = node.name  # walk is BFS, so inner functions come later
    return best


def _is_len_of_name(node):
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len"
            and len(node.args) == 1 and isinstance(node.args[0], ast.Name))


def analyze(source: str) -> list[dict]:
    """Run every rule over a module. Returns detection dicts sorted by line."""
    try:
        tree = _parse(source)
    except SyntaxError as e:
        return [dict(rule="syntax-error", line=e.lineno or 1, end_line=e.lineno or 1, col=0, func="",
                     data={"msg": e.msg})]
    lines = source.splitlines()
    parents = _parents(tree)
    out = []

    def add(rule, node, **data):
        fn = node if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else \
            _enclosing(node, parents, (ast.FunctionDef, ast.AsyncFunctionDef))
        out.append(dict(rule=rule, line=node.lineno, end_line=getattr(node, "end_lineno", None) or node.lineno,
                        col=node.col_offset, func=fn.name if fn else "", data=data))

    for node in ast.walk(tree):
        # ---- mutable default -------------------------------------------------
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            pos = a.posonlyargs + a.args
            pairs = list(zip(pos[len(pos) - len(a.defaults):], a.defaults))
            pairs += [(k, d) for k, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None]
            for arg, d in pairs:
                mutable = isinstance(d, (ast.List, ast.Dict, ast.Set)) or (
                    isinstance(d, ast.Call) and isinstance(d.func, ast.Name)
                    and d.func.id in ("list", "dict", "set") and not d.args)
                if not mutable:
                    continue
                body0 = node.body[0]
                docstring = isinstance(body0, ast.Expr) and isinstance(getattr(body0, "value", None), ast.Constant) \
                    and isinstance(body0.value.value, str)
                insert_at = body0.end_lineno if docstring else body0.lineno - 1
                if docstring and len(node.body) > 1:
                    indent = node.body[1].col_offset
                else:
                    indent = body0.col_offset
                det_node = d
                add("mutable-default", det_node, arg=arg.arg, default=ast.get_source_segment(source, d),
                    single_line=d.lineno == d.end_lineno, end_col=d.end_col_offset,
                    insert_at=insert_at, indent=indent, oneliner=body0.lineno == node.lineno)
                out[-1]["func"] = node.name

        # ---- comparisons -----------------------------------------------------
        if isinstance(node, ast.Compare):
            prev = node.left
            for op, comp in zip(node.ops, node.comparators):
                same_line = prev.end_lineno == comp.lineno
                if isinstance(comp, ast.Constant) and comp.value is None and isinstance(op, (ast.Eq, ast.NotEq)):
                    add("none-compare", comp, op="==" if isinstance(op, ast.Eq) else "!=",
                        start=prev.end_col_offset, stop=comp.col_offset, ok=same_line)
                elif (isinstance(op, (ast.Is, ast.IsNot)) and isinstance(comp, ast.Constant)
                      and isinstance(comp.value, (str, int, float, bytes)) and not isinstance(comp.value, bool)):
                    add("is-literal", comp, op="is" if isinstance(op, ast.Is) else "is not",
                        start=prev.end_col_offset, stop=comp.col_offset, ok=same_line)
                prev = comp

        # ---- exception handling ---------------------------------------------
        if isinstance(node, ast.ExceptHandler):
            if node.type is None:
                add("bare-except", node)
            elif len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                add("swallowed-exception", node)

        # ---- loops -----------------------------------------------------------
        if isinstance(node, ast.For):
            it = node.iter
            if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range" \
                    and it.args and isinstance(node.target, ast.Name):
                bound = it.args[-1] if len(it.args) <= 2 else None
                if (isinstance(bound, ast.BinOp) and isinstance(bound.op, ast.Add) and _is_len_of_name(bound.left)
                        and isinstance(bound.right, ast.Constant) and bound.right.value == 1):
                    var, idx = bound.left.args[0].id, node.target.id
                    indexed = any(isinstance(s, ast.Subscript) and isinstance(s.value, ast.Name)
                                  and s.value.id == var and isinstance(s.slice, ast.Name) and s.slice.id == idx
                                  for s in ast.walk(node))
                    if indexed and bound.lineno == bound.end_lineno:
                        add("range-off-by-one", node, var=var, idx=idx, bline=bound.lineno,
                            start=bound.col_offset, stop=bound.end_col_offset,
                            replacement=ast.get_source_segment(source, bound.left))
            if isinstance(it, ast.Name):
                for sub in ast.walk(node):
                    if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                            and isinstance(sub.func.value, ast.Name) and sub.func.value.id == it.id
                            and sub.func.attr in ("remove", "pop", "discard")):
                        add("modify-while-iterating", node, var=it.id, method=sub.func.attr,
                            iline=it.lineno, start=it.col_offset, stop=it.end_col_offset)
                        break

        # ---- division by len -------------------------------------------------
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) \
                and _is_len_of_name(node.right):
            var = node.right.args[0].id
            fn = _enclosing(node, parents, (ast.FunctionDef, ast.AsyncFunctionDef))
            stmt = node
            while stmt is not None and not isinstance(stmt, ast.stmt):
                stmt = parents.get(stmt)
            if fn is not None and stmt is not None:
                before = "\n".join(lines[fn.lineno - 1: node.lineno - 1])
                v = re.escape(var)
                guards = [rf"if\s+not\s+{v}\b", rf"len\({v}\)\s*==\s*0", rf"if\s+{v}\s*:",
                          rf"if\s+len\({v}\)\s*:", rf"len\({v}\)\s*(>|!=)\s*0", rf"{v}\s+if\s+{v}\s+else"]
                if not any(re.search(g, before) for g in guards):
                    add("div-by-len", node, var=var, stmt_line=stmt.lineno, indent=stmt.col_offset)

        # ---- string that should be an f-string -------------------------------
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.lineno == node.end_lineno:
            par = parents.get(node)
            if isinstance(par, (ast.JoinedStr, ast.Expr)) or (isinstance(par, ast.Attribute) and par.attr == "format"):
                continue
            if isinstance(par, ast.BinOp) and isinstance(par.op, ast.Mod):
                continue
            names = re.findall(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})", node.value)
            fn = _enclosing(node, parents, (ast.FunctionDef, ast.AsyncFunctionDef))
            if names and fn is not None:
                scope = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs}
                scope |= {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
                text = lines[node.lineno - 1]
                prefix = re.match(r"[A-Za-z]*", text[node.col_offset:]).group(0).lower()
                if all(n in scope for n in names) and "f" not in prefix and "b" not in prefix:
                    add("missing-fstring", node, names=", ".join(sorted(set(names))))

        # ---- assert on tuple -------------------------------------------------
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.Tuple) and len(node.test.elts) == 2 \
                and node.lineno == node.end_lineno:
            add("assert-tuple", node, cond=ast.get_source_segment(source, node.test.elts[0]),
                msg=ast.get_source_segment(source, node.test.elts[1]), stop=node.end_col_offset)

    seen, uniq = set(), []
    for d in sorted(out, key=lambda d: (d["line"], d["rule"])):
        key = (d["rule"], d["line"])
        if key not in seen:
            seen.add(key)
            uniq.append(d)
    return uniq


def describe(det: dict) -> tuple[str, str]:
    meta = rule_meta(det["rule"])
    fields = dict(det.get("data", {}), func=det.get("func", ""))
    try:
        expl = meta["explanation"].format(**fields)
    except (KeyError, IndexError):
        expl = meta["explanation"]
    return meta["title"], expl


def apply_fix(det: dict, source: str, strategy: int = 0):
    """Return (new_source, rationale) or None if this rule/strategy can't be fixed."""
    rule, d = det["rule"], det.get("data", {})
    lines = source.split("\n")
    li = det["line"] - 1

    def put(idx, text):
        lines[idx] = text

    if rule == "mutable-default":
        if not d.get("single_line") or d.get("oneliner"):
            return None
        line = lines[li]
        put(li, line[:det["col"]] + "None" + line[d["end_col"]:])
        ind = " " * d["indent"]
        lines[d["insert_at"]:d["insert_at"]] = [f"{ind}if {d['arg']} is None:", f"{ind}    {d['arg']} = {d['default']}"]
        why = f"Default `{d['arg']}` to None and create a fresh `{d['default']}` inside the function on each call."
    elif rule in ("none-compare", "is-literal"):
        if not d.get("ok"):
            return None
        line = lines[li]
        seg = line[d["start"]:d["stop"]]
        if rule == "none-compare":
            new = seg.replace("!=", "is not") if d["op"] == "!=" else seg.replace("==", "is")
            why = f"Use identity: `{d['op']} None` → `{'is not' if d['op'] == '!=' else 'is'} None`."
        else:
            new = seg.replace("is not", "!=") if d["op"] == "is not" else seg.replace("is", "==", 1)
            why = f"Compare by value: `{d['op']}` → `{'!=' if d['op'] == 'is not' else '=='}`."
        if new == seg:
            return None
        put(li, line[:d["start"]] + new + line[d["stop"]:])
    elif rule == "bare-except":
        line = lines[li]
        new = re.sub(r"except\s*:", "except Exception:", line[det["col"]:], count=1)
        put(li, line[:det["col"]] + new)
        why = "Catch `Exception` instead of everything, so Ctrl-C and interpreter exit still propagate."
    elif rule == "range-off-by-one":
        bi = d["bline"] - 1
        line = lines[bi]
        put(bi, line[:d["start"]] + d["replacement"] + line[d["stop"]:])
        why = f"Iterate `range(len({d['var']}))` so the last index is `len - 1`."
    elif rule == "modify-while-iterating":
        ii = d["iline"] - 1
        line = lines[ii]
        put(ii, line[:d["start"]] + f"list({d['var']})" + line[d["stop"]:])
        why = f"Iterate over a snapshot `list({d['var']})` so removals don't skip elements."
    elif rule == "div-by-len":
        si = d["stmt_line"] - 1
        ind = " " * d["indent"]
        if strategy == 0:
            guard = [f"{ind}if not {d['var']}:", f"{ind}    return 0.0"]
            why = f"Return 0.0 for an empty `{d['var']}` instead of crashing."
        elif strategy == 1:
            guard = [f"{ind}if not {d['var']}:", f"{ind}    raise ValueError(\"{d['var']} must not be empty\")"]
            why = f"Raise a clear ValueError for an empty `{d['var']}` (matches the module's error convention)."
        else:
            return None
        lines[si:si] = guard
    elif rule == "missing-fstring":
        line = lines[li]
        put(li, line[:det["col"]] + "f" + line[det["col"]:])
        why = f"Add the `f` prefix so `{{{d['names']}}}` are interpolated."
    elif rule == "assert-tuple":
        line = lines[li]
        put(li, line[:det["col"]] + f"assert {d['cond']}, {d['msg']}" + line[d["stop"]:])
        why = "Drop the parentheses so the condition is asserted and the message is used as the message."
    else:
        return None
    return "\n".join(lines), why
