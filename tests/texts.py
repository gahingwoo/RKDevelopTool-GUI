#!/usr/bin/env python3
"""Checks that need neither Qt nor an install, in under a second:

  * every text the app asks for is in i18n.py (it would show the bare key),
    and both languages fill in the same {placeholders};
  * every check_... of tests/smoke.py is called by its main(). One that is
    not would never run, and nobody would see it.

    python tests/texts.py
"""
import ast
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = os.path.join(ROOT, "rkdeveloptool-gui")
errors = []


def read(*path):
    with open(os.path.join(*path), encoding="utf-8") as f:
        return f.read()


def check_keys():
    space = {}
    exec(compile(read(PACKAGE, "i18n.py"), "i18n.py", "exec"), space)
    languages = space["TRANSLATIONS"]
    used = {}
    for name in sorted(os.listdir(PACKAGE)):
        if name.endswith(".py") and name != "i18n.py":
            for m in re.finditer(r"""\btr\(\s*["'](\w+)["']""", read(PACKAGE, name)):
                used.setdefault(m[1], name)
    if len(used) < 300:
        errors.append(f"only {len(used)} calls of tr() found: this check needs an update")
    for lang, texts in languages.items():
        for key, name in used.items():
            if key not in texts:
                errors.append(f"{name} asks for {key!r}, which i18n.py lacks in {lang!r}")
    first, *rest = languages
    for key, text in languages[first].items():
        want = sorted(re.findall(r"\{\w*\}", text))
        for lang in rest:
            got = sorted(re.findall(r"\{\w*\}", languages[lang].get(key, text)))
            if got != want:
                errors.append(f"{key!r}: {first} fills in {want}, {lang} {got}")


def check_smoke_runs_all():
    tree = ast.parse(read(ROOT, "tests", "smoke.py"))
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    called = {n.func.id for n in ast.walk(functions["main"]) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    for name in sorted(functions):
        if name.startswith("check_") and name not in called:
            errors.append(f"tests/smoke.py: main() does not call {name}(), so it never runs")


check_keys()
check_smoke_runs_all()
for e in errors:
    print(f"::error::{e}" if os.environ.get("GITHUB_ACTIONS") else f"FAIL {e}")
print(f"texts: {len(errors)} problem(s)")
sys.exit(1 if errors else 0)
