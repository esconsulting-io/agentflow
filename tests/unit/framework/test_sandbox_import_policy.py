from __future__ import annotations

import pytest

from framework.tools.jsdoc_tool_parser import JSDocToolParserError, parse_sandbox_tools_from_source
from framework.tools.sandbox.import_policy import (
    sandbox_import_restriction_flags,
    validate_sandbox_module_imports,
)

pytestmark = pytest.mark.unit


def test_sandbox_import_restriction_flags() -> None:
    assert sandbox_import_restriction_flags() == ["--deny-import", "--no-remote", "--no-npm"]


@pytest.mark.parametrize(
    "source",
    [
        'import "npm:lodash";\nexport function add(a, b) { return a + b; }',
        'import "jsr:@std/assert";\nexport function add(a, b) { return a + b; }',
        'import "https://deno.land/std@0.224.0/fmt/colors.ts";\nexport function add(a, b) { return a + b; }',
        'import lodash from "lodash";\nexport function add(a, b) { return a + b; }',
    ],
)
def test_validate_sandbox_module_imports_rejects_external_specifiers(source: str) -> None:
    with pytest.raises(ValueError, match="disallowed external import"):
        validate_sandbox_module_imports(source)


def test_validate_sandbox_module_imports_allows_sdk_and_relative_imports() -> None:
    validate_sandbox_module_imports('import { integration } from "@agentflow/sandbox";')
    validate_sandbox_module_imports('import { helper } from "./helper.ts";')


def test_parse_sandbox_tools_from_source_rejects_external_imports() -> None:
    source = """
import "npm:lodash";
/** @description Add */
export function add(a, b) {
  return a + b;
}
"""
    with pytest.raises(JSDocToolParserError, match="disallowed external import"):
        parse_sandbox_tools_from_source(source)
