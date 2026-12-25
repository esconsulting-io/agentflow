"""Provider schemas must never cause outbound I/O; local references still constrain values."""

import io
import json

import pytest

from agentflow_core.exceptions import ToolExecutionError, ToolValidationError
from agentflow_core.mcp_contract import McpToolConfiguration
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.tools.mcp_runtime import McpTool
from agentflow_core.tools.runtime_context import build_tool_runtime_context


def _tool(schema, *, output=False):
    return McpTool(
        name="provider_search",
        description="Search provider data",
        require_approval=True,
        mcp_config=McpToolConfiguration(
            server_id="135fbf5e-87e1-416a-af1f-7c9c5c26ac26",
            remote_tool_name="search",
            input_schema={"type": "object"} if output else schema,
            output_schema=schema if output else None,
            tool_digest="a" * 64,
            catalog_status="active",
        ),
    )


def _validate(tool, arguments, *, output):
    if output:
        tool._validate_output({"structuredContent": arguments}, ExecutionContext(call_id="schema-test"))
    else:
        return tool._parse_and_validate_input(runtime=build_tool_runtime_context(call_id="call_test"), input=arguments)


@pytest.mark.parametrize("output", [False, True], ids=["input-before-approval", "output"])
def test_provider_schema_external_reference_is_rejected_without_network(monkeypatch, output):
    retrievals = []

    def retrieve(request):
        retrievals.append(request.full_url)
        return io.StringIO(json.dumps({"type": "string"}))

    monkeypatch.setattr("urllib.request.urlopen", retrieve)
    schema = {
        "type": "object",
        "properties": {"query": {"$ref": "http://169.254.169.254/metadata-schema.json"}},
    }
    tool = _tool(schema, output=output)
    expected = ToolExecutionError if output else ToolValidationError
    with pytest.raises(expected, match="schema references must resolve locally") as error:
        _validate(tool, {"query": "public query"}, output=output)
    assert retrievals == []
    if output:
        assert error.value.error_type == "MCP_OUTPUT_SCHEMA_INVALID"


@pytest.mark.parametrize("output", [False, True], ids=["input", "output"])
@pytest.mark.parametrize("reference", ["#/$defs/query", "https://provider.example/query"])
def test_provider_schema_local_references_retain_constraints(output, reference):
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "$defs": {"query": {"$id": "https://provider.example/query", "type": "string", "minLength": 3}},
        "properties": {"query": {"$ref": reference}},
        "required": ["query"],
    }
    tool = _tool(schema, output=output)
    _validate(tool, {"query": "Brazil"}, output=output)
    with pytest.raises(ToolExecutionError if output else ToolValidationError, match="too short"):
        _validate(tool, {"query": "Br"}, output=output)
