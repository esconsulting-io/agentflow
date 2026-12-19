"""AF-5/protected-tests: every registered security behavior is owned by exactly one test, and only those."""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterator
import json

from rules.engine.api import TESTS, Finding, Rule, Script
from rules.engine.repo import Repo

CATALOG = "verification/protected_security_tests.json"
_ID = "AF-5/protected-tests"


def protected_behaviors(tree: ast.Module) -> Iterator[tuple[str, int]]:
    """``(behavior ID, line)`` for each ``@pytest.mark.protected_behavior("id")`` test, without importing tests."""

    def tests(nodes: list[ast.stmt]):
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                yield node
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                yield from tests(node.body)

    for node in tests(tree.body):
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call) or ast.unparse(decorator.func) != "pytest.mark.protected_behavior":
                continue
            if (
                len(decorator.args) != 1
                or decorator.keywords
                or not isinstance(decorator.args[0], ast.Constant)
                or not isinstance(decorator.args[0].value, str)
                or not decorator.args[0].value
            ):
                raise ValueError(f"line {decorator.lineno}: protected_behavior requires one stable string ID")
            yield decorator.args[0].value, node.lineno


def run(repo: Repo) -> Iterator[Finding]:
    required: dict[str, str] = json.loads((repo.root / CATALOG).read_text(encoding="utf-8"))
    owners: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for path in repo.files(TESTS):
        file = repo.source(path)
        if "protected_behavior" not in file.source:  # Parsing every test file to find no marker is most of the cost.
            continue
        for identifier, line in protected_behaviors(file.tree):
            owners[identifier].append((path, line))
    for identifier in sorted(required.keys() | owners.keys()):
        sites = owners[identifier]
        path, line = sites[0] if sites else (CATALOG, 0)
        if identifier not in required:
            yield Finding(_ID, path, line, f"{identifier}: register the protected security behavior in {CATALOG}")
        elif not sites:
            yield Finding(_ID, "", 0, f"restore protected security behavior: {required[identifier]}", key=identifier)
        elif len(sites) != 1:
            where = ", ".join(f"{p}:{n}" for p, n in sites)
            yield Finding(_ID, path, line, f"{identifier}: duplicate protected behavior ownership: {where}")


RULE = Rule(
    id=_ID,
    title="protected security behavior lost or duplicated",
    detector=Script(run),
    mode="block",
    waivers="none",
    scope=TESTS,
    fix=(
        'Keep exactly one test marked `@pytest.mark.protected_behavior("<id>")` for every ID in '
        f"{CATALOG}; when a test moves or is renamed, move the marker with it. A new ID goes into the catalog."
    ),
    example="verification/protected_security_tests.json",
    rationale=(
        "Security regressions hide in test refactors: a deleted or merged test silently drops the behavior it "
        "proved. The catalog keeps each behavior owned by one test across renames and moves."
    ),
)
