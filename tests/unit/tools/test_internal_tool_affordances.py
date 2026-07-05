from __future__ import annotations

from collections.abc import Iterator
import importlib
from typing import Any

from framework.registry import tool_registry
from tools.internal import background_sub_agents, model_council, model_election, podcast_episode
from tools.tasks import tasks_tools

sleep_module = importlib.import_module("tools.scheduling.sleep")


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


def test_fixed_internal_task_and_podcast_fields_are_not_model_parameters():
    task_properties = tasks_tools.create_task.get().input_schema_openai["properties"]
    podcast_properties = podcast_episode.create_podcast_episode.get().input_schema_openai["properties"]

    assert "order" not in task_properties
    assert "source" not in task_properties
    assert "format" not in podcast_properties


def test_background_sub_agent_task_id_schema_points_to_delegation_result():
    expected = "The task_id returned by the delegation tool result."

    for tool in (
        background_sub_agents.fetch_sub_agent_progress.get(),
        background_sub_agents.message_sub_agent.get(),
        background_sub_agents.stop_sub_agent.get(),
    ):
        assert tool.input_schema_openai["properties"]["task_id"]["description"] == expected


def test_model_council_and_election_descriptions_cross_reference_each_other():
    council_description = model_council.model_council.get().description
    election_description = model_election.model_election.get().description

    assert "Use model_election instead when the desired output is a tallied vote." in council_description
    assert "Use model_council instead when the desired output is a synthesized judgment." in election_description


def test_sleep_tool_is_registered_with_input_schema():
    sleep_tool = tool_registry.get_tool("sleep")

    assert sleep_tool is sleep_module.sleep.get()
    assert sleep_tool.name == "sleep"
    assert sleep_tool.input_schema_openai["type"] == "object"
    assert sleep_tool.input_schema_openai["required"] == ["seconds"]
    assert sleep_tool.input_schema_openai["properties"]["seconds"]["type"] == "integer"
    assert sleep_tool.input_schema_openai["properties"]["note"]["type"] == "string"
