"""TEST-2/env-skipif: a test skips on an environment or settings value, so CI can silently run less than it claims."""

from __future__ import annotations

import ast
import re

from rules._ast import call_name
from rules._test_ast import TEST_FILES
from rules.engine.api import Rule, SourceFile, Visitor

_ENV_CONDITION = re.compile(r"\benviron\b|\bgetenv\b|\bsettings\.")


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if call_name(node.func) == "skipif" and node.args and _ENV_CONDITION.search(ast.unparse(node.args[0])):
            yield node.lineno, f"skipif({ast.unparse(node.args[0])})"


RULE = Rule(
    id="TEST-2/env-skipif",
    title="skipif conditioned on the environment or settings",
    detector=Visitor(check),
    mode="block",
    scope=TEST_FILES,
    fix=(
        "Make the test hermetic (fake the service, set the setting in a fixture), or mark it with a registered "
        "marker that CI selects explicitly, so a missing variable cannot silently skip it."
    ),
    example=".agents/skills/agentflow-test-charter/SKILL.md:1",
)
