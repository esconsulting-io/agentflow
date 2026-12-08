"""TEST-2/unconditional-skip: no test is skipped unconditionally (rulebook TEST-2: the test environment is honest).

Ported from ``scripts/check_unconditional_test_skips.py``. It flags ``pytest.mark.skip`` (called or bare) as a
decorator on any function or class under ``tests/``, and inside a module-level ``pytestmark`` assignment (a single
marker or a list, tuple or set of them, starred entries included). ``skipif`` with a real condition is not flagged.

The old gate's allowlist (``scripts/unconditional_skip_allowlist.txt``) was empty when it was ported, so the rule
blocks: there is no legitimate unconditional skip and no waiver.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

from rules.engine.api import TESTS, Rule, SourceFile, Visitor


def _is_pytest_mark_skip(node: ast.AST) -> bool:
    target = node.func if isinstance(node, ast.Call) else node
    if not isinstance(target, ast.Attribute) or target.attr != "skip":
        return False
    if not isinstance(target.value, ast.Attribute) or target.value.attr != "mark":
        return False
    return isinstance(target.value.value, ast.Name) and target.value.value.id == "pytest"


def _pytestmark_entries(node: ast.expr) -> Iterator[ast.expr]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        for item in node.elts:
            yield from _pytestmark_entries(item.value if isinstance(item, ast.Starred) else item)
        return
    yield node


def _is_pytestmark(target: ast.AST) -> bool:
    return isinstance(target, ast.Name) and target.id == "pytestmark"


def unconditional_skips(file: SourceFile) -> Iterator[tuple[int, str]]:
    for node in file.of(ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef):
        for decorator in node.decorator_list:
            if _is_pytest_mark_skip(decorator):
                yield decorator.lineno, f"`{node.name}` is skipped unconditionally"
    for stmt in file.tree.body:
        assigned = (isinstance(stmt, ast.Assign) and any(_is_pytestmark(target) for target in stmt.targets)) or (
            isinstance(stmt, ast.AnnAssign) and _is_pytestmark(stmt.target)
        )
        value = stmt.value if isinstance(stmt, (ast.Assign, ast.AnnAssign)) else None
        if not assigned or value is None:
            continue
        for marker in _pytestmark_entries(value):
            if _is_pytest_mark_skip(marker):
                yield marker.lineno, "every test in the module is skipped unconditionally"


RULE = Rule(
    id="TEST-2/unconditional-skip",
    title="unconditional pytest skip",
    detector=Visitor(unconditional_skips),
    waivers="none",
    scope=TESTS,
    fix=(
        "Delete the test, fix it, or mark a known failure `@pytest.mark.xfail(reason=..., strict=True)` so it reports "
        "when it starts passing. A missing prerequisite fails rather than skips (TEST-2); a genuinely optional one "
        "is a `skipif` with a real condition."
    ),
    example="tests/unit/endpoints/test_tool_draft_validation.py:39",
    rationale=(
        "An unconditional skip is a test that never runs but still reads as coverage. It hides regressions and rots "
        "silently, because nothing reports when the reason for it is gone."
    ),
)
