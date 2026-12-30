"""Provider-facing contract of the registered execute_code / python_stats tools."""

from __future__ import annotations

import pytest

from agentflow_core.bundled.agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
from agentflow_core.bundled.tools.data.execute_code import execute_code, python_stats
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.exceptions import ToolValidationError
from agentflow_core.tools.registry import tool_registry


@pytest.mark.parametrize("name", ["execute_code", "python_stats"])
def test_python_tools_register_as_synchronous_system_tools_without_credentials(name: str) -> None:
    tool = tool_registry.get_tool(name)

    assert tool is not None
    assert (tool.source, tool.auth, tool.supports_async, tool.cache) == ("system", None, False, "never")
    assert tool.func is not None and tool.function_code is None
    default_consumers = {agent for agent, tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.items() if name in tool_names}
    assert default_consumers == ({MAIN_AGENT_NAME, "EvalImproverAgent"} if name == "execute_code" else set())


def test_execute_code_schema_states_code_and_dataset_contract() -> None:
    assert execute_code.get().get_tool_definition()["function"]["parameters"] == {
        "type": "object",
        "properties": {
            "language": {"description": "Runtime for this call.", "enum": ["python", "javascript"], "type": "string"},
            "code": {
                "description": "Source to run. Assign the answer to `result`.",
                "maxLength": 200000,
                "minLength": 1,
                "type": "string",
            },
            "dataset": {
                "description": ("Conversation dataset ID (cr_...), available as Python `df` or JavaScript `rows`."),
                "pattern": "^cr_[a-f0-9]{12}$",
                "type": ["string", "null"],
                "default": None,
            },
        },
        "required": ["language", "code"],
    }


def test_python_stats_schema_states_dataset_and_column_contract() -> None:
    assert python_stats.get().get_tool_definition()["function"]["parameters"] == {
        "type": "object",
        "properties": {
            "dataset": {
                "description": "cache_id (cr_...) of a dataset from this conversation.",
                "pattern": "^cr_[a-f0-9]{12}$",
                "type": "string",
            },
            "columns": {
                "description": "Columns to analyze; every numeric column when omitted.",
                "items": {"type": "string"},
                "minItems": 1,
                "type": ["array", "null"],
                "default": None,
            },
            "include_correlations": {
                "default": True,
                "description": "Include pairwise correlations of the numeric columns.",
                "type": "boolean",
            },
        },
        "required": ["dataset"],
    }


@pytest.mark.parametrize(
    ("tool_function", "arguments"),
    [
        (execute_code, {"code": "result = 1"}),
        (execute_code, {"language": "js", "code": "result = 1"}),
        (execute_code, {"language": "python", "code": ""}),
        (execute_code, {"language": "python", "code": "x" * 200_001}),
        (execute_code, {"language": "python", "code": "result = 1", "dataset": "data_1"}),
        (execute_code, {"language": "python", "code": "result = 1", "dataset": " cr_0123456789ab"}),
        (python_stats, {"dataset": "cr_0123456789ab", "columns": []}),
    ],
)
def test_python_tools_reject_malformed_arguments_at_the_tool_boundary(tool_function, arguments) -> None:
    with pytest.raises(ToolValidationError):
        tool_function.get().validate_parameters(arguments)
