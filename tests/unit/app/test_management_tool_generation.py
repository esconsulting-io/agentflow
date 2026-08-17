from __future__ import annotations

import pytest

from framework.tools.jsdoc_tool_parser import parse_sandbox_tools_from_source
from framework.tools.sandbox.deno_argv import deno_executable_ready

pytestmark = pytest.mark.unit
requires_deno = pytest.mark.skipif(not deno_executable_ready(), reason="Deno executable is not installed")


_SOURCE = """
/**
 * @description Look up an account.
 * @param account_name - Account name.
 */
export function lookup_account(account_name) {
  return { account_name };
}
"""


@requires_deno
def test_generated_javascript_contract_produces_runtime_schema() -> None:
    tool = parse_sandbox_tools_from_source(_SOURCE)[0]

    assert tool.export_name == "lookup_account"
    assert tool.args_schema() == {
        "type": "object",
        "properties": {
            "account_name": {"type": "string", "description": "Account name."},
        },
        "required": ["account_name"],
    }
