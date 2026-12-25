"""TEST-3/litellm-internals: a test patches inside agentflow_core.llm.litellm_service instead of faking the provider."""

from __future__ import annotations

import ast

from rules._test_ast import PRODUCTION_ROOTS, TEST_FILES, patch_target
from rules.engine.api import Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Call):
        target, obj, attr = patch_target(node)
        if target is not None:
            parts = target.split(".")
            if parts[0] in PRODUCTION_ROOTS and "litellm_service" in parts:
                yield node.lineno, f"patches {target}"
        elif obj is not None and attr is not None and "litellm_service" in (expression := ast.unparse(obj)):
            yield node.lineno, f"patches {expression}.{attr}"


RULE = Rule(
    id="TEST-3/litellm-internals",
    title="test patch target inside agentflow_core.llm.litellm_service",
    detector=Visitor(check),
    mode="block",
    scope=TEST_FILES,
    fix=(
        "Fake the provider at the transport seam (the LLM test double or an httpx mock transport) instead of "
        "patching litellm_service internals."
    ),
    example="tests/TESTING_GUIDELINES.md:11",
)
