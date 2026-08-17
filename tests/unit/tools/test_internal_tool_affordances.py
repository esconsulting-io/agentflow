from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from framework.registry import tool_registry
from tools.internal import podcast_episode


def _single_value_enum_paths(node: Any, path: str = "$") -> Iterator[str]:
    if isinstance(node, dict):
        enum = node.get("enum")
        if isinstance(enum, list) and len(enum) == 1:
            yield path
        for key, value in node.items():
            yield from _single_value_enum_paths(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _single_value_enum_paths(value, f"{path}[{index}]")


def test_registered_tool_schemas_do_not_expose_single_value_enums():
    failures: list[str] = []

    for registered_tool in tool_registry.list_all_tools():
        for path in _single_value_enum_paths(registered_tool.input_schema_openai, registered_tool.name):
            failures.append(path)

    assert failures == []


def test_fixed_internal_podcast_fields_are_not_model_parameters():
    podcast_properties = podcast_episode.create_podcast_episode.get().input_schema_openai["properties"]

    assert "format" not in podcast_properties


def test_sleep_tool_is_not_registered():
    assert tool_registry.get_tool("sleep") is None
