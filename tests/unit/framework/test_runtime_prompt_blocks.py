from __future__ import annotations

import asyncio

import pytest

from framework.agents import _prompt_mixin as prompt_mixin_mod
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import ExecutionContext
from framework.prompts.block_registry import PromptBlockRegistration, PromptBlockRegistry
from framework.prompts.metadata_overrides import effective_prompt_block_override
from framework.prompts.runtime_blocks import (
    RuntimePromptBlockGroups,
    add_registered_prompt_block_groups_to_request_context,
    add_system_blocks_to_request_context,
    add_user_blocks_to_request_context,
    build_user_turn_input_with_runtime_context,
    configured_dynamic_block_names,
    extract_runtime_user_context_blocks,
    get_default_dynamic_block_ids,
    route_configured_registered_prompt_blocks,
    route_prompt_blocks,
    route_registered_prompt_blocks,
)

pytestmark = pytest.mark.unit


def test_route_prompt_blocks_wraps_and_groups_by_message_and_reminder_tag():
    groups = route_prompt_blocks(
        [
            {
                "name": "selected_account",
                "body": "Acme Corp",
                "message": "user",
                "scope": "turn",
                "mode": "real_time",
                "tags": ["evidence"],
                "order": 20,
            },
            {
                "name": "system_hint",
                "body": "Be concise",
                "message": "system",
                "scope": "conversation",
                "mode": "cached",
                "order": 10,
            },
            {
                "name": "datetime",
                "body": "Today",
                "message": "user",
                "scope": "turn",
                "tags": ["reminder"],
                "order": 30,
            },
        ]
    )

    assert groups.sorted_system() == ["<system_hint>\nBe concise\n</system_hint>"]
    assert groups.sorted_user_prefixes() == ["<selected_account>\nAcme Corp\n</selected_account>"]
    assert groups.sorted_user_reminders() == ["<datetime>\nToday\n</datetime>"]


def test_route_prompt_blocks_skips_blank_body_and_avoids_double_wrapping():
    groups = route_prompt_blocks(
        [
            {"name": "legacy_block", "body": "<legacy_block>\nready\n</legacy_block>"},
            {"name": "blank_block", "body": "  "},
        ]
    )

    assert groups.sorted_user_prefixes() == ["<legacy_block>\nready\n</legacy_block>"]


def test_route_registered_prompt_blocks_uses_registry_metadata():
    registry = PromptBlockRegistry()
    registry._register(PromptBlockRegistration(name="stable_context", scope="conversation", order=10))
    registry._register(PromptBlockRegistration(name="turn_context", scope="turn", order=20))
    registry._register(PromptBlockRegistration(name="turn_memory", scope="turn", tags=["reminder"], order=30))

    groups = route_registered_prompt_blocks(
        {
            "turn_memory": "<turn_memory>Remember Apollo</turn_memory>",
            "stable_context": "<stable_context>Always available</stable_context>",
            "turn_context": "<turn_context>Selected account</turn_context>",
        },
        agent_name="TestAgent",
        registry=registry,
    )

    assert groups.sorted_system() == ["<stable_context>Always available</stable_context>"]
    assert groups.sorted_user_prefixes() == ["<turn_context>Selected account</turn_context>"]
    assert groups.sorted_user_reminders() == ["<turn_memory>Remember Apollo</turn_memory>"]


def test_configured_dynamic_block_names_treats_empty_selection_as_authoritative():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(name="optional_context", agents=["TestAgent"], builder=lambda: None, configurable=True)
    )
    registry._register(
        PromptBlockRegistration(
            name="automatic_context", agents=["TestAgent"], builder=lambda: None, configurable=False
        )
    )

    assert get_default_dynamic_block_ids("TestAgent", registry=registry) == ["optional_context"]
    assert configured_dynamic_block_names("TestAgent", None, registry=registry) is None
    assert configured_dynamic_block_names("TestAgent", {}, registry=registry) is None
    assert configured_dynamic_block_names("TestAgent", {"dynamic_block_ids": None}, registry=registry) is None
    assert (
        configured_dynamic_block_names("TestAgent", {"dynamic_block_ids": "optional_context"}, registry=registry)
        is None
    )
    assert configured_dynamic_block_names("TestAgent", {"dynamic_block_ids": []}, registry=registry) == [
        "automatic_context"
    ]


def test_configured_dynamic_block_names_honors_metadata_override_targeting():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="retargeted_context",
            agents=["OtherAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="disabled_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    assert configured_dynamic_block_names(
        "TestAgent",
        {"dynamic_block_ids": ["retargeted_context", "disabled_context"]},
        prompt_block_overrides={
            "retargeted_context": {"agents": ["TestAgent"], "enabled": True, "order": 5},
            "disabled_context": {"enabled": False},
        },
        registry=registry,
    ) == ["retargeted_context"]


def test_configured_dynamic_block_names_ignores_non_targeted_disabled_override():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="shared_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    assert configured_dynamic_block_names(
        "TestAgent",
        {"dynamic_block_ids": ["shared_context"]},
        prompt_block_overrides={"shared_context": {"agents": ["OtherAgent"], "enabled": False}},
        registry=registry,
    ) == ["shared_context"]


def test_default_dynamic_block_ids_honor_metadata_override_targeting():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="retargeted_context",
            agents=["OtherAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="disabled_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    assert get_default_dynamic_block_ids(
        "TestAgent",
        prompt_block_overrides={
            "retargeted_context": {"agents": ["TestAgent"], "enabled": True, "order": 5},
            "disabled_context": {"enabled": False},
        },
        registry=registry,
    ) == ["retargeted_context"]


def test_default_dynamic_block_ids_ignores_non_targeted_disabled_override():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="shared_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    assert get_default_dynamic_block_ids(
        "TestAgent",
        prompt_block_overrides={"shared_context": {"agents": ["OtherAgent"], "enabled": False}},
        registry=registry,
    ) == ["shared_context"]


@pytest.mark.parametrize("agents", [[" TestAgent"], ["TestAgent "], [""], [123]])
def test_prompt_block_override_agent_targets_reject_malformed_entries(agents: list[object]):
    with pytest.raises(ValueError, match="prompt block override agent target"):
        effective_prompt_block_override("TestAgent", {"agents": agents})


def test_route_configured_registered_prompt_blocks_keeps_selected_plus_non_configurable():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(name="optional_context", agents=["TestAgent"], builder=lambda: None, configurable=True)
    )
    registry._register(
        PromptBlockRegistration(name="selected_context", agents=["TestAgent"], builder=lambda: None, configurable=True)
    )
    registry._register(
        PromptBlockRegistration(
            name="automatic_context", agents=["TestAgent"], builder=lambda: None, configurable=False
        )
    )

    groups = route_configured_registered_prompt_blocks(
        {
            "optional_context": "<optional_context>optional</optional_context>",
            "selected_context": "<selected_context>selected</selected_context>",
            "automatic_context": "<automatic_context>automatic</automatic_context>",
        },
        agent_name="TestAgent",
        prompt_config={"dynamic_block_ids": ["selected_context"]},
        registry=registry,
    )

    assert groups.sorted_system() == [
        "<automatic_context>automatic</automatic_context>",
        "<selected_context>selected</selected_context>",
    ]


def test_add_prompt_block_groups_to_request_context():
    request_context = RuntimeContext(runtime_prompt_blocks={"existing": "<existing>x</existing>"})

    add_system_blocks_to_request_context(request_context, ["<system_one>one</system_one>"])
    add_user_blocks_to_request_context(
        request_context,
        prefixes=["<evidence>facts</evidence>"],
        reminders=["<reminder>now</reminder>"],
    )

    assert request_context.runtime_prompt_blocks == {
        "existing": "<existing>x</existing>",
        "prompt_block:0": "<system_one>one</system_one>",
    }
    assert request_context.user_prompt_prefix_blocks == ["<evidence>facts</evidence>"]
    assert request_context.user_prompt_reminder_blocks == ["<reminder>now</reminder>"]


def test_add_registered_prompt_block_groups_to_request_context_routes_all_placements():
    groups = RuntimePromptBlockGroups(
        system_blocks=[(10, "stable_context", "<stable_context>stable</stable_context>")],
        user_prefix_blocks=[(20, "turn_context", "<turn_context>turn</turn_context>")],
        user_reminder_blocks=[(30, "turn_reminder", "<turn_reminder>remember</turn_reminder>")],
    )
    request_context = RuntimeContext(runtime_prompt_blocks={"existing": "<existing>x</existing>"})

    add_registered_prompt_block_groups_to_request_context(request_context, groups)

    assert request_context.runtime_prompt_blocks == {
        "existing": "<existing>x</existing>",
        "stable_context": "<stable_context>stable</stable_context>",
    }
    assert request_context.user_prompt_prefix_blocks == ["<turn_context>turn</turn_context>"]
    assert request_context.user_prompt_reminder_blocks == ["<turn_reminder>remember</turn_reminder>"]


def test_build_user_turn_input_with_runtime_context_persists_model_only_context():
    request_context = RuntimeContext(
        runtime_prompt_blocks={
            "page": "<page_context>Pipeline</page_context>",
            "selection": "<selection_context>Acme Corp</selection_context>",
            "prompt_block:0": "<stable_system_context>not turn input</stable_system_context>",
        }
    )

    replay_input = build_user_turn_input_with_runtime_context(
        "What should I do next?",
        prefixes=["<selected_account>ARR $120k</selected_account>"],
        context_blocks=extract_runtime_user_context_blocks(request_context),
        reminders=["<current_view>Account page</current_view>"],
    )

    assert replay_input == (
        "<selected_account>ARR $120k</selected_account>\n\n"
        "What should I do next?\n\n"
        "<system_context>\n"
        "<page_context>Pipeline</page_context>\n\n"
        "<selection_context>Acme Corp</selection_context>\n"
        "</system_context>\n\n"
        "<system_reminders>\n"
        "<current_view>Account page</current_view>\n"
        "</system_reminders>"
    )


def test_build_user_turn_input_with_runtime_context_preserves_content_parts():
    parts = [{"type": "text", "text": "Analyze this"}, {"type": "image_url", "image_url": {"url": "https://x"}}]

    replay_input = build_user_turn_input_with_runtime_context(
        parts,
        prefixes=["<selected_rows>row 1</selected_rows>"],
        context_blocks=["<page_context>Sheet</page_context>"],
    )

    assert replay_input == [
        {"type": "text", "text": "<selected_rows>row 1</selected_rows>"},
        {"type": "text", "text": "Analyze this"},
        {"type": "image_url", "image_url": {"url": "https://x"}},
        {"type": "text", "text": "<system_context>\n<page_context>Sheet</page_context>\n</system_context>"},
    ]


@pytest.mark.asyncio
async def test_sub_agent_prompt_block_build_has_bounded_timeout(monkeypatch):
    async def _slow_build_blocks(*_args, **_kwargs):
        await asyncio.sleep(1)
        return {"slow_context": "<slow_context>late</slow_context>"}

    monkeypatch.setattr(prompt_mixin_mod, "_SUB_AGENT_PROMPT_BLOCK_BUILD_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr("framework.prompts.block_registry.prompt_block_registry.build_blocks", _slow_build_blocks)

    sub_agent = SubAgent(name="RecordsAgent", llm_service=object())
    execution_context = ExecutionContext(call_id="sub_call", parent_call_id="parent", conversation_id="conv")
    request_context = RuntimeContext(
        db_prompt_block_rows=[{"name": "crm_context", "type": "dynamic", "agents": ["RecordsAgent"]}]
    )

    prepared = await sub_agent._prepare_request_context(request_context, execution_context)

    assert prepared.runtime_prompt_blocks == {}
    assert prepared.context_snapshots["RecordsAgent"] is None
    assert execution_context.get_custom_metrics()["sub_agent_prompt_block_build_timeout"] is True
