from __future__ import annotations

import pytest

from framework.prompts.block_registry import PromptBlockRegistration, PromptBlockRegistry
from framework.prompts.runtime_blocks import (
    add_system_blocks_to_request_context,
    add_user_blocks_to_request_context,
    build_user_turn_input_with_runtime_context,
    extract_runtime_user_context_blocks,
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


def test_add_prompt_block_groups_to_request_context():
    request_context = {"runtime_prompt_blocks": {"existing": "<existing>x</existing>"}}

    add_system_blocks_to_request_context(request_context, ["<system_one>one</system_one>"])
    add_user_blocks_to_request_context(
        request_context,
        prefixes=["<evidence>facts</evidence>"],
        reminders=["<reminder>now</reminder>"],
    )

    assert request_context["runtime_prompt_blocks"] == {
        "existing": "<existing>x</existing>",
        "prompt_block:0": "<system_one>one</system_one>",
    }
    assert request_context["_user_prompt_prefix_blocks"] == ["<evidence>facts</evidence>"]
    assert request_context["_user_prompt_reminder_blocks"] == ["<reminder>now</reminder>"]


def test_build_user_turn_input_with_runtime_context_persists_model_only_context():
    request_context = {
        "runtime_prompt_blocks": {
            "page": "<page_context>Pipeline</page_context>",
            "selection": "<selection_context>Acme Corp</selection_context>",
            "prompt_block:0": "<stable_system_context>not turn input</stable_system_context>",
        }
    }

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
