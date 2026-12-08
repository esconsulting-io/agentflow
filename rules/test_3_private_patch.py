"""TEST-3/private-patch: a test patches a leading-underscore production member, so it pins internals, not behaviour."""

from __future__ import annotations

import ast

from rules._test_ast import PRODUCTION_ROOTS, TEST_FILES, is_private_member, patch_target, production_names, root_name
from rules.engine.api import Rule, SourceFile, Visitor


def check(file: SourceFile):
    production = production_names(file)
    for node in file.of(ast.Call):
        target, obj, attr = patch_target(node)
        if target is not None:
            parts = target.split(".")
            if parts[0] in PRODUCTION_ROOTS and any(is_private_member(part) for part in parts[1:]):
                yield node.lineno, f"patches {target}"
        elif obj is not None and attr is not None and is_private_member(attr) and root_name(obj) in production:
            yield node.lineno, f"patches {ast.unparse(obj)}.{attr}"


RULE = Rule(
    id="TEST-3/private-patch",
    title="test patches a leading-underscore production member",
    detector=Visitor(check),
    mode="ratchet",
    scope=TEST_FILES,
    fix=(
        "Fake at the seam: patch the public function, inject a fake through the constructor or a fixture, or drive "
        'the behaviour through the public API. Counts `patch("pkg.mod._name")`, `monkeypatch.setattr("pkg.mod._name", '
        '...)` and `patch.object(obj, "_name")` / `monkeypatch.setattr(obj, "_name", ...)` where `obj` was imported '
        "from production code."
    ),
    example="tests/TESTING_GUIDELINES.md:21",
    rationale="A private-name patch breaks on every internal refactor and passes while the public contract breaks.",
)
