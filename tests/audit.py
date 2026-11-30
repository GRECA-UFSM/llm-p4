#!/usr/bin/env python3
"""Executable audit for the error classes this project actually hit.

Each check exists because a real bug slipped through:

  A  use-before-assignment      -> `isc`, `cmd_resume` (both crashed at runtime)
  B  heredoc python compiles    -> `if True:` left a body unindented
  C  CLI flags in docs exist    -> `--out` vs `--agg-csv`
  D  vacuous pass               -> loops over an empty glob reported PASS
  E  cross-module label match   -> controller wrote "fp", aggregator read "fp_mark"
  F  bare except swallowing     -> `except: pass` hid the reset failure
  G  CLI output parsing         -> "RuntimeCmd: 0" not recognised
  H  oracle leakage             -> policy answer reaching the model payload

Run: python3 tests/audit.py
"""
import ast
import glob
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAIL, WARN = [], []


def fail(c, m): FAIL.append(f"[{c}] {m}")
def warn(c, m): WARN.append(f"[{c}] {m}")


def py_files():
    out = []
    for d in ("controller", "tests", "figures"):
        out += sorted(glob.glob(os.path.join(ROOT, d, "**", "*.py"),
                                recursive=True))
    return out


_BUILTINS = set(dir(__builtins__)) | set(dir(__import__("builtins"))) | {
    "self", "cls", "__file__", "__name__", "__doc__",
}

# ---------------------------------------------------------------- A
def _bound_names(fn):
    """Every name the function binds, with the line numbers where it binds."""
    out = {}
    def add(name, lineno):
        out.setdefault(name, []).append(lineno)
    for a in list(fn.args.args) + list(fn.args.posonlyargs) + \
            list(fn.args.kwonlyargs):
        add(a.arg, fn.lineno)
    if fn.args.vararg: add(fn.args.vararg.arg, fn.lineno)
    if fn.args.kwarg: add(fn.args.kwarg.arg, fn.lineno)
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            add(n.id, n.lineno)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            add(n.name, n.lineno)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for al in n.names:
                add((al.asname or al.name).split(".")[0], n.lineno)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                            ast.ClassDef)) and n is not fn:
            add(n.name, n.lineno)
        elif isinstance(n, ast.Lambda):
            for a in list(n.args.args) + list(n.args.kwonlyargs):
                add(a.arg, n.lineno)

        elif isinstance(n, ast.Global) or isinstance(n, ast.Nonlocal):
            for nm in n.names:
                add(nm, n.lineno)
    # Comprehension and lambda targets bind for the whole expression, which
    # in multi-line comprehensions starts ABOVE the "for" clause. Binding
    # them at the enclosing expression's line avoids false positives.
    for n in ast.walk(fn):
        if isinstance(n, (ast.ListComp, ast.SetComp, ast.DictComp,
                          ast.GeneratorExp)):
            for comp in n.generators:
                for t in ast.walk(comp.target):
                    if isinstance(t, ast.Name):
                        add(t.id, n.lineno)
        elif isinstance(n, ast.Lambda):
            for a in list(n.args.args) + list(n.args.kwonlyargs):
                add(a.arg, n.lineno)
    return out


def _loop_spans(fn):
    """Line ranges of loops: inside one, a later binding reaches an earlier read."""
    spans = []
    for n in ast.walk(fn):
        if isinstance(n, (ast.For, ast.AsyncFor, ast.While)):
            spans.append((n.lineno, max(
                (getattr(x, "lineno", n.lineno) for x in ast.walk(n)),
                default=n.lineno)))
    return spans


def check_A():
    """Flag a name whose every binding in the function comes AFTER the read.

    This is the exact shape of both real bugs: `candidate_correct = isc` with
    `isc` only assigned further down, and `cmd = [...] + cmd_resume` with
    `cmd_resume` assigned below. Reads inside a loop are exempt, since a
    later binding reaches the next iteration.
    """
    for f in py_files():
        rel = os.path.relpath(f, ROOT)
        try:
            tree = ast.parse(open(f).read(), filename=f)
        except SyntaxError as e:
            fail("A", f"{rel}: syntax error line {e.lineno}: {e.msg}")
            continue
        # Only TOP-LEVEL bindings. Walking into function bodies here would
        # treat every local as a module global and silence the whole check.
        module_level = set()
        for n in tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                              ast.ClassDef)):
                module_level.add(n.name)
                continue
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                for al in n.names:
                    module_level.add((al.asname or al.name).split(".")[0])
                continue
            if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign,
                              ast.For, ast.With, ast.Try, ast.If,
                              ast.While)):
                for x in ast.walk(n):
                    if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef,
                                      ast.ClassDef, ast.Lambda)):
                        continue
                    if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store):
                        module_level.add(x.id)
                    elif isinstance(x, (ast.Import, ast.ImportFrom)):
                        for al in x.names:
                            module_level.add(
                                (al.asname or al.name).split(".")[0])
        for fn in [n for n in ast.walk(tree)
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            bound = _bound_names(fn)
            # Names inside a nested def/lambda live in their own scope:
            # their parameters are not bindings of THIS function.
            nested = set()
            for inner in ast.walk(fn):
                if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef,
                                      ast.Lambda)) and inner is not fn:
                    for x in ast.walk(inner):
                        nested.add(id(x))
            for n in ast.walk(fn):
                if id(n) in nested:
                    continue
                if not (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)):
                    continue
                name = n.id
                if name in module_level or name in _BUILTINS:
                    continue
                if name.startswith("__") and name.endswith("__"):
                    continue
                if name not in bound:
                    continue            # global or builtin we do not track
                # No loop exemption: a read before ANY binding raises
                # UnboundLocalError on the first iteration. Both real bugs
                # were inside a for-loop, and exempting loops hid them.
                if all(b > n.lineno for b in bound[name]):
                    fail("A", f"{rel}:{n.lineno} in {fn.name}(): '{name}' is "
                              f"read before its only binding "
                              f"(line {min(bound[name])})")


# ---------------------------------------------------------------- B
def check_B():
    for sh in sorted(glob.glob(os.path.join(ROOT, "*.sh"))):
        src = open(sh).read()
        for i, block in enumerate(
                re.findall(r"<<'PY'\n(.*?)\nPY\n", src, re.S), 1):
            try:
                ast.parse(block)
            except SyntaxError as e:
                fail("B", f"{os.path.basename(sh)} python block {i}: "
                          f"line {e.lineno}: {e.msg}")
        for i, block in enumerate(
                re.findall(r"python3 - <<'PYEOF'\n(.*?)\nPYEOF", src, re.S), 1):
            try:
                ast.parse(block)
            except SyntaxError as e:
                fail("B", f"{os.path.basename(sh)} PYEOF block {i}: {e.msg}")


# ---------------------------------------------------------------- C
def check_C():
    """Every --flag a doc or script passes to a tool must exist in it."""
    tools = {}
    for f in py_files():
        src = open(f).read()
        if "add_argument" in src:
            tools[os.path.basename(f)] = set(
                re.findall(r'add_argument\(\s*"(--[a-z0-9-]+)"', src))
    docs = sorted(glob.glob(os.path.join(ROOT, "*.md"))) + \
        sorted(glob.glob(os.path.join(ROOT, "docs", "*.md"))) + \
        sorted(glob.glob(os.path.join(ROOT, "*.sh")))
    for d in docs:
        text = open(d).read()
        for tool, flags in tools.items():
            # (?<![\w.-]) so that "figures.py" does not match inside
            # "temporal_figures.py", which is a different tool.
            for m in re.finditer(r"(?<![\w.-])" + re.escape(tool)
                                 + r"((?:[^\n`]|\\\n)*)", text):
                for flag in re.findall(r"(--[a-z0-9-]+)", m.group(1)):
                    if flag not in flags and flag not in ("--help",):
                        fail("C", f"{os.path.basename(d)}: {tool} does not "
                                  f"accept {flag}")


# ---------------------------------------------------------------- D
def check_D():
    """A verification loop must not report success over an empty collection."""
    for sh in sorted(glob.glob(os.path.join(ROOT, "*.sh"))):
        src = open(sh).read()
        for i, block in enumerate(
                re.findall(r"<<'PY'\n(.*?)\nPY\n", src, re.S), 1):
            if "sys.exit" not in block:
                continue
            has_loop = re.search(r"^for \w+ in ", block, re.M)
            guards_empty = re.search(r"if not \w+:|len\(\w+\) *== *0", block)
            if has_loop and not guards_empty:
                fail("D", f"{os.path.basename(sh)} block {i}: loops and exits "
                          f"on a flag, but does not guard the empty case")


# ---------------------------------------------------------------- E
def check_E():
    """Labels the controller writes must be the ones the readers match on."""
    ctl = open(os.path.join(ROOT, "controller", "llm_controller.py")).read()
    pol = open(os.path.join(ROOT, "controller", "noms", "policy.py")).read()
    written = set(re.findall(r'return \("(\w+)" if valid', pol)) | \
        set(re.findall(r'"(fp_mark|fn|correct|unclassified|'
                       r'unclassified_invalid|missing_decision|'
                       r'backend_failure)"', pol + ctl))
    for reader in ("compute_sw_metrics.py",):
        src = open(os.path.join(ROOT, "controller", reader)).read()
        # take the string literals on any line that tests error_type
        tokens = set()
        for line in src.splitlines():
            if re.search(r'\bet\b *(==|in)|error_type *(==|in)', line):
                tokens |= set(re.findall(r'"(\w+)"', line))
        for t in ("fp_mark", "fn", "correct"):
            if t not in tokens:
                warn("E", f"{reader} never matches error_type {t!r}")
        for t in tokens:
            if t not in written and t not in ("FP", "FN", "fp", "CORRECT"):
                warn("E", f"{reader} matches {t!r}, which the controller "
                          f"never writes")


# ---------------------------------------------------------------- F
def check_F():
    for f in py_files():
        try:
            tree = ast.parse(open(f).read(), filename=f)
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.ExceptHandler) and n.type is None:
                body = n.body
                silent = all(isinstance(b, ast.Pass) for b in body) or (
                    len(body) == 1 and isinstance(body[0], ast.Return)
                    and body[0].value is None)
                if silent:
                    warn("F", f"{os.path.relpath(f, ROOT)}:{n.lineno} "
                              f"bare except that discards the error")


# ---------------------------------------------------------------- G
def check_G():
    sys.path.insert(0, os.path.join(ROOT, "controller"))
    import types
    if "scapy" not in sys.modules:
        sc = types.ModuleType("scapy"); al = types.ModuleType("scapy.all")
        class _P:
            fields_desc = []
            def __init__(self, *a, **k): pass
        for n in ("Packet", "Ether", "IP", "UDP"):
            setattr(al, n, type(n, (_P,), {}))
        for n in ("BitField", "ShortField", "IntField", "LongField",
                  "ByteField", "XByteField", "IPField", "FieldLenField",
                  "PacketListField", "StrLenField", "ConditionalField"):
            setattr(al, n, type(n, (), {"__init__": lambda s, *a, **k: None}))
        al.sniff = lambda *a, **k: None
        al.bind_layers = lambda *a, **k: None
        sys.modules["scapy"] = sc; sys.modules["scapy.all"] = al
    import llm_controller as L
    cases = [
        ("RuntimeCmd: 0\nRuntimeCmd: ", 0),
        ("Obtaining JSON from switch on port 9090...\nDone\nRuntimeCmd: 1", 1),
        ("RuntimeCmd: pres_byte_cnt_reg[0]=  0\nRuntimeCmd: ", 0),
        ("RuntimeCmd: flow_first_seen_reg[1]=  174829331", 174829331),
        ("Could not connect to thrift client on port 9090", None),
        ("Invalid index\nRuntimeCmd: ", None),
    ]
    for out, want in cases:
        got = L.Enforcer._cli_answer_int(out)
        if got != want:
            fail("G", f"CLI parse {out.splitlines()[-1]!r}: got {got}, "
                      f"want {want}")
    if L.Enforcer._reads_zero("Could not connect to thrift") is not False:
        fail("G", "_reads_zero must be False when the CLI did not answer")


# ---------------------------------------------------------------- H
def check_H():
    """No oracle alias may appear in anything sent to a model."""
    sys.path.insert(0, os.path.join(ROOT, "controller"))
    from noms import context as nc
    from noms import systemone as so
    banned = [k for k in nc.FORBIDDEN_INPUT_KEYS]
    blob = so.INSTRUCTIONS + json.dumps(so.CRITERIA)
    for b in banned:
        if b in blob:
            fail("H", f"System One template contains {b!r}")
    ctl = open(os.path.join(ROOT, "controller", "llm_controller.py")).read()
    tpl = re.findall(r"(?:S1|S2)_(?:SYSTEM|CYCLE) = \((.*?)\n    \)", ctl, re.S)
    if len(tpl) < 4:
        warn("H", f"expected 4 generative templates, found {len(tpl)}")
    for t in tpl:
        for b in ("policy_rule_mark", "expected_action", "ground_truth",
                  "both_met_precomputed"):
            if b in t:
                fail("H", f"generative template contains {b!r}")


# ------------------------------------------------- self-validation
FIXTURE = """
def historical_bug_isc(decisions):
    for dec in decisions:
        candidate_correct = isc
        if dec:
            isc = True
        else:
            isc = False
    return candidate_correct

def historical_bug_cmd_resume(rows, a):
    for r in rows:
        cmd = ["python3"] + cmd_resume
        if a.resume:
            cmd_resume = ["--resume"]
        else:
            cmd_resume = []
    return cmd
"""


def self_check():
    """The audit must still detect the two bugs that reached production.

    Without this, a refactor that silences check A would look like a clean
    audit instead of a broken one.
    """
    import tempfile
    global ROOT
    real = ROOT
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, "controller"))
        with open(os.path.join(d, "controller", "fixture.py"), "w") as f:
            f.write(FIXTURE)
        ROOT = d
        before = len(FAIL)
        check_A()
        found = len(FAIL) - before
        del FAIL[before:]
    ROOT = real
    if found != 2:
        fail("SELF", f"check A found {found}/2 known bugs in the fixture: "
                     f"the audit itself is broken")


# ---------------------------------------------------------------- I
def check_I():
    """A CLI-provided output path must be guarded in the SAME function.

    figures.py failed only at savefig because /tmp/fig did not exist, after
    doing all the work. Searching the whole file for "makedirs" is too loose:
    a helper elsewhere does not protect this write.
    """
    for f in py_files():
        rel = os.path.relpath(f, ROOT)
        src = open(f).read()
        if "add_argument" not in src and "savefig" not in src:
            continue
        try:
            tree = ast.parse(src, filename=f)
        except SyntaxError:
            continue

        def guarded(scope):
            for n in ast.walk(scope):
                if isinstance(n, ast.Call):
                    fn = n.func
                    nm = (getattr(fn, "attr", None)
                          or getattr(fn, "id", None) or "")
                    if nm in ("makedirs", "_ensure_parent", "mkdir"):
                        return True
            return False

        scopes = [n for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        scopes.append(tree)                      # module level counts too
        for scope in scopes:
            writes = []
            for n in ast.walk(scope):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and n is not scope:
                    continue
                if not isinstance(n, ast.Call):
                    continue
                nm = (getattr(n.func, "attr", None)
                      or getattr(n.func, "id", None) or "")
                if nm == "savefig":
                    writes.append("savefig")
                elif nm == "open" and len(n.args) > 1:
                    mode = n.args[1]
                    if isinstance(mode, ast.Constant) and "w" in str(mode.value):
                        tgt = n.args[0]
                        if isinstance(tgt, ast.Attribute) and \
                                isinstance(tgt.value, ast.Name) and \
                                tgt.value.id in ("a", "args"):
                            writes.append(f"{tgt.value.id}.{tgt.attr}")
            if writes and not guarded(scope):
                where = getattr(scope, "name", "<module>")
                fail("I", f"{rel}:{where}() writes {sorted(set(writes))} "
                          f"from a CLI path without creating its directory")


def main():
    for fn in (self_check, check_A, check_B, check_C, check_D, check_E,
               check_F, check_G, check_H, check_I):
        try:
            fn()
        except Exception as e:                               # noqa: BLE001
            fail(fn.__name__, f"audit check itself failed: "
                              f"{type(e).__name__}: {e}")
    print(f"AUDIT: {len(FAIL)} failures, {len(WARN)} warnings")
    for x in FAIL:
        print("  FAIL", x)
    for x in WARN:
        print("  warn", x)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
