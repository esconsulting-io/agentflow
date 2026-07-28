"""Regression coverage for model-facing tool catalog references.

This check validates identifier-style tool references (tool names with
underscores). Single-word tool names overlap with normal domain nouns and need
separate targeted tests when a description intentionally routes to one.
"""

from __future__ import annotations

from collections.abc import Iterable
import re

import pytest

from framework.registry import tool_registry
from framework.tools.tool import Tool
from tests.utils.tool_defaults import code_tools_for_agent

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _tool_reference_text(tool: Tool) -> Iterable[tuple[str, str]]:
    yield "description", tool.description or ""
    for parameter_name, parameter_schema in tool.input_schema_openai.get("properties", {}).items():
        if isinstance(parameter_schema, dict):
            yield f"parameter {parameter_name}", parameter_schema.get("description") or ""


def _referenced_tool_names(text: str, tool_names: set[str]) -> set[str]:
    return {
        tool_name
        for tool_name in tool_names
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(tool_name)}(?![A-Za-z0-9_])", text)
    }


def test_main_agent_tool_catalog_descriptions_only_reference_available_sibling_tools():
    import tools.attachments.save_as_file  # noqa: F401
    import tools.basic.file_operations  # noqa: F401
    import tools.conversations.read_conversation  # noqa: F401
    import tools.conversations.search_current_conversation  # noqa: F401
    import tools.conversations.search_past_conversations  # noqa: F401
    import tools.emails.emails_tools  # noqa: F401
    import tools.meetings.meetings_tools  # noqa: F401
    import tools.research.account_research.account_summary  # noqa: F401
    import tools.slack.slack_tools  # noqa: F401
    import tools.users.user_tools  # noqa: F401

    # Tool-call guidance uses identifier-style names. Single-word tool names
    # such as ``emails`` also appear as ordinary domain nouns in descriptions,
    # so they need explicit targeted coverage rather than process-wide prose
    # matching.
    known_tool_names = {tool.name for tool in tool_registry.list_all_tools() if "_" in tool.name}
    catalog = {tool.name: tool for tool in code_tools_for_agent("MainAgent")}
    assert "meeting_purposes" in catalog

    missing_references = []
    for tool in catalog.values():
        for field, text in _tool_reference_text(tool):
            for referenced_tool_name in _referenced_tool_names(text, known_tool_names):
                if referenced_tool_name != tool.name and referenced_tool_name not in catalog:
                    missing_references.append(f"{tool.name} {field} references {referenced_tool_name}")

    assert missing_references == []
