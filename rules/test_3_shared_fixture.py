"""TEST-3/shared-fixture: a fixture name defined in 3+ test modules is a copy-pasted fake; share it from a conftest."""

from __future__ import annotations

import ast
from collections import defaultdict

from rules._test_ast import TEST_FILES, fixture_names
from rules.engine.api import Finding, Rule, Script

RULE_ID = "TEST-3/shared-fixture"
MIN_FIXTURE_DEFINITIONS = 3


def run(repo):
    # Parse each module into a throwaway tree rather than through repo.source(): the engine caches every parsed node,
    # and holding ~1,800 test modules' ASTs at once makes the cyclic GC rescan millions of live nodes (minutes).
    modules_by_name: dict[str, set[str]] = defaultdict(set)
    for path in repo.files(TEST_FILES):
        text = (repo.root / path).read_text(encoding="utf-8")
        if "fixture" not in text:
            continue
        try:
            names = fixture_names(ast.parse(text, filename=path))
        except SyntaxError:
            continue
        for name in names:
            modules_by_name[name].add(path)
    for name, modules in sorted(modules_by_name.items()):
        if len(modules) >= MIN_FIXTURE_DEFINITIONS:
            for path in sorted(modules):
                yield Finding(RULE_ID, path, 1, f"fixture {name!r} is defined in {len(modules)} modules")


RULE = Rule(
    id=RULE_ID,
    title=f"fixture name defined in {MIN_FIXTURE_DEFINITIONS}+ test modules",
    detector=Script(run),
    mode="ratchet",
    waivers="none",
    scope=TEST_FILES,
    fix=(
        "Define the fixture once in the nearest shared conftest.py (or a tests/fixtures module) and delete the "
        "copies; give genuinely different fixtures different names."
    ),
    example="tests/conftest.py:1",
)
