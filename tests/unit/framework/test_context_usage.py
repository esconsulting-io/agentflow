import pytest

from agentflow_core import context_usage
from agentflow_core.context_usage import (
    CONTEXT_USAGE_DETAIL_METRIC_KEY,
    CONTEXT_USAGE_SUMMARY_METRIC_KEY,
    context_usage_detail_from_metrics,
    public_context_usage_from_metrics,
)
from agentflow_core.llm import context_snapshot
from agentflow_core.llm.context_snapshot import build_context_usage_snapshot


def _snapshot_input_tokens(snapshot: dict) -> int:
    return sum(category["tokens"] for category in snapshot["detail"]["categories"])


def test_public_context_usage_uses_primary_input_tokens_and_reconciles_categories():
    summary = {
        "version": 1,
        "context_window_tokens": 200,
        "detail_available": True,
        "categories": [
            {"id": "tools", "label": "Tools", "tokens": 25, "item_count": 1},
            {"id": "conversation", "label": "Conversation", "tokens": 75, "item_count": 2},
        ],
    }

    public = public_context_usage_from_metrics(
        {
            "primary_input_tokens": 40,
            "primary_total_tokens": 100,
            "primary_context_window_size": 200,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: summary,
        }
    )

    assert public is not None
    assert public["input_tokens"] == 40
    assert public["context_window_tokens"] == 200
    assert public["usage_ratio"] == 0.2
    assert public["categories"] == [
        {"id": "tools", "label": "Tools", "tokens": 10, "item_count": 1},
        {"id": "conversation", "label": "Conversation", "tokens": 30, "item_count": 2},
    ]


def test_public_context_usage_rejects_non_canonical_category_labels():
    public = public_context_usage_from_metrics(
        {
            "primary_input_tokens": 25,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "version": 1,
                "context_window_tokens": 200,
                "categories": [{"id": "instructions", "label": "Instructions", "tokens": 25}],
            },
        }
    )

    assert public is None


def test_public_context_usage_requires_provider_input_tokens():
    public = public_context_usage_from_metrics(
        {
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "version": 1,
                "context_window_tokens": 200,
                "categories": [{"id": "instructions", "label": "System instructions", "tokens": 25}],
            },
        }
    )

    assert public is None


def test_public_context_usage_rejects_raw_or_malformed_summary_items():
    public = public_context_usage_from_metrics(
        {
            "primary_input_tokens": 40,
            "primary_context_window_size": 200,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "version": 1,
                "categories": [
                    {"id": "tools", "label": "Tools", "tokens": 25, "content": "raw text"},
                    {"id": "unknown", "label": "Unknown", "tokens": 10},
                    {"id": "conversation", "label": "Conversation", "tokens": False},
                ],
            },
        }
    )

    assert public is None


def test_public_context_usage_omits_unknown_zero_context_window():
    public = public_context_usage_from_metrics(
        {
            "primary_input_tokens": 40,
            "primary_context_window_size": 0,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "version": 1,
                "categories": [{"id": "tools", "label": "Tools", "tokens": 25}],
            },
        }
    )

    assert public is not None
    assert public["input_tokens"] == 40
    assert public["categories"] == [{"id": "tools", "label": "Tools", "tokens": 40}]
    assert "context_window_tokens" not in public
    assert "usage_ratio" not in public


def test_public_context_usage_rejects_float_token_counts():
    public = public_context_usage_from_metrics(
        {
            "primary_input_tokens": 40,
            "primary_context_window_size": 200,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "version": 1,
                "categories": [{"id": "tools", "label": "Tools", "tokens": 25.5}],
            },
        }
    )

    assert public is None


def test_public_context_usage_rejects_unversioned_summary():
    public = public_context_usage_from_metrics(
        {
            "primary_input_tokens": 40,
            "primary_context_window_size": 200,
            CONTEXT_USAGE_SUMMARY_METRIC_KEY: {
                "categories": [{"id": "tools", "label": "Tools", "tokens": 25}],
            },
        }
    )

    assert public is None


def test_context_usage_detail_is_private_raw_shape():
    detail = context_usage_detail_from_metrics(
        {
            "primary_input_tokens": 12,
            CONTEXT_USAGE_DETAIL_METRIC_KEY: {
                "version": 1,
                "model": "openai/gpt-5.4",
                "categories": [
                    {
                        "id": "instructions",
                        "label": "Instructions",
                        "tokens": 12,
                        "items": [
                            {
                                "id": "instructions-1",
                                "label": "System instructions 1",
                                "source_type": "system_message",
                                "tokens": 12,
                                "content": "Follow the instructions.",
                                "metadata": {"tag": "system"},
                                "render_order": 0,
                            }
                        ],
                    }
                ],
            },
        }
    )

    assert detail is not None
    assert detail["categories"][0]["label"] == "System instructions"
    assert detail["categories"][0]["items"][0]["label"] == "System instructions 1"
    assert detail["categories"][0]["items"][0]["content"] == "Follow the instructions."
    assert detail["ordered_items"][0]["id"] == "instructions-1"


def test_context_usage_detail_reconciles_categories_and_items_to_primary_input_tokens():
    detail = context_usage_detail_from_metrics(
        {
            "primary_input_tokens": 40,
            CONTEXT_USAGE_DETAIL_METRIC_KEY: {
                "version": 1,
                "model": "openai/gpt-5.4",
                "categories": [
                    {
                        "id": "prompt_blocks",
                        "label": "Prompt blocks",
                        "tokens": 25,
                        "items": [
                            {
                                "id": "prompt_blocks-1",
                                "label": "Role",
                                "source_type": "prompt_block",
                                "tokens": 10,
                                "content": "<role>Help</role>",
                                "metadata": {},
                                "render_order": 1,
                            },
                            {
                                "id": "prompt_blocks-2",
                                "label": "Tools",
                                "source_type": "prompt_block",
                                "tokens": 15,
                                "content": "<tools>Use tools</tools>",
                                "metadata": {},
                                "render_order": 2,
                            },
                        ],
                    },
                    {
                        "id": "conversation",
                        "label": "Conversation",
                        "tokens": 75,
                        "items": [
                            {
                                "id": "conversation-1",
                                "label": "User message 1",
                                "source_type": "user_message",
                                "tokens": 75,
                                "content": "Hello",
                                "metadata": {},
                                "render_order": 0,
                            }
                        ],
                    },
                ],
            },
        }
    )

    assert detail is not None
    categories = {category["id"]: category for category in detail["categories"]}
    assert categories["prompt_blocks"]["tokens"] == 10
    assert [item["tokens"] for item in categories["prompt_blocks"]["items"]] == [4, 6]
    assert categories["conversation"]["tokens"] == 30
    assert categories["conversation"]["items"][0]["tokens"] == 30
    assert [item["id"] for item in detail["ordered_items"]] == [
        "conversation-1",
        "prompt_blocks-1",
        "prompt_blocks-2",
    ]
    assert sum(item["tokens"] for item in detail["ordered_items"]) == 40


def test_context_usage_detail_requires_version_and_exact_item_fields():
    assert (
        context_usage_detail_from_metrics(
            {
                CONTEXT_USAGE_DETAIL_METRIC_KEY: {
                    "categories": [{"id": "tools", "label": "Tools", "tokens": 12, "items": []}],
                }
            }
        )
        is None
    )

    assert (
        context_usage_detail_from_metrics(
            {
                "primary_input_tokens": 12,
                CONTEXT_USAGE_DETAIL_METRIC_KEY: {
                    "version": 1,
                    "categories": [
                        {
                            "id": "tools",
                            "label": "Tools",
                            "tokens": 12,
                            "items": [
                                {
                                    "label": "Missing stable id",
                                    "source_type": "tool_schema",
                                    "tokens": 12,
                                    "content": "{}",
                                    "metadata": {},
                                }
                            ],
                        }
                    ],
                },
            }
        )
        is None
    )


def test_build_context_usage_snapshot_groups_system_blocks_and_tool_schemas(monkeypatch):
    monkeypatch.setattr(
        context_snapshot.usage_helpers, "count_local_tokens", lambda *, text, **_kwargs: len(text.split())
    )
    monkeypatch.setattr(context_snapshot, "get_model_context_window", lambda _model: 200_000)

    snapshot = build_context_usage_snapshot(
        model="openai/gpt-5.4",
        messages=[
            {"role": "system", "content": "Base instructions\n\n<company_context>\nAcme\n</company_context>"},
            {
                "role": "user",
                "content": (
                    "<turn_context><datetime>Today</datetime></turn_context>\n\n"
                    "<attached_document>Account note</attached_document>\n\n"
                    "Hello"
                ),
            },
        ],
        tools=[{"type": "function", "function": {"name": "search_records", "parameters": {}}}],
    )

    categories = {category["id"]: category for category in snapshot["detail"]["categories"]}
    assert categories["instructions"]["label"] == "System instructions"
    assert categories["instructions"]["tokens"] > 0
    assert categories["prompt_blocks"]["items"][0]["label"] == "Company Context"
    assert categories["turn_context"]["tokens"] > 0
    assert categories["knowledge_files"]["items"][0]["content"] == (
        "<attached_document>Account note</attached_document>"
    )
    assert categories["tools"]["items"][0]["label"] == "search_records"


def test_build_context_usage_snapshot_preserves_outbound_chat_tool_result_identity(monkeypatch):
    monkeypatch.setattr(
        context_snapshot.usage_helpers, "count_local_tokens", lambda *, text, **_kwargs: len(text.split())
    )
    monkeypatch.setattr(context_snapshot, "get_model_context_window", lambda _model: 200_000)

    from agentflow_core.context.message_roles import MessageRole

    snapshot = build_context_usage_snapshot(
        model="openai/gpt-5.4",
        messages=[
            {
                "role": MessageRole.TOOL,
                "tool_call_id": "call_private",
                "name": "private_tool",
                "content": '{"status":"ok","value":"private result"}',
            },
        ],
        tools=[],
    )

    items = snapshot["detail"]["categories"][-1]["items"]
    assert len(items) == 1
    assert items[0]["source_type"] == MessageRole.TOOL.value
    assert items[0]["metadata"] == {
        "message_index": 0,
        "tool_call_id": "call_private",
        "_privacy_scan_version": context_usage.CONTEXT_USAGE_PRIVACY_SCAN_VERSION,
        "_contains_sensitive_data": False,
    }


@pytest.mark.parametrize(
    "message",
    [
        {"role": "tool", "tool_call_id": "call_1", "tool_use_id": "toolu_1", "content": "result"},
        {"role": "tool", "call_id": "call_1", "content": "result"},
        {"role": "assistant", "tool_call_id": "call_1", "content": "result"},
    ],
)
def test_context_usage_rejects_conflicting_or_noncanonical_tool_result_identity(message):
    with pytest.raises(ValueError, match="identity|fields"):
        context_usage._message_identity_metadata(message, index=0)


def test_build_context_usage_snapshot_separates_system_runtime_blocks(monkeypatch):
    monkeypatch.setattr(
        context_snapshot.usage_helpers, "count_local_tokens", lambda *, text, **_kwargs: len(text.split())
    )
    monkeypatch.setattr(context_snapshot, "get_model_context_window", lambda _model: 200_000)

    snapshot = build_context_usage_snapshot(
        model="openai/gpt-5.4",
        messages=[
            {
                "role": "system",
                "content": (
                    "<role>Agent role</role>\n\n"
                    "<current_user>Name: Ada</current_user>\n\n"
                    "<response_preferences>Use concise answers.</response_preferences>"
                ),
            }
        ],
        tools=[],
    )

    detail = context_usage_detail_from_metrics(
        {
            "primary_input_tokens": _snapshot_input_tokens(snapshot),
            CONTEXT_USAGE_DETAIL_METRIC_KEY: snapshot["detail"],
        }
    )

    assert detail is not None
    categories = {category["id"]: category for category in detail["categories"]}
    assert categories["prompt_blocks"]["items"][0]["label"] == "Role"
    assert categories["session_context"]["label"] == "Session context"
    assert categories["session_context"]["items"][0]["label"] == "Current User"
    assert categories["session_context"]["items"][0]["source_type"] == "session_context"
    assert categories["instructions"]["items"][0]["label"] == "Response Preferences"
    assert [item["label"] for item in detail["ordered_items"]] == [
        "Role",
        "Current User",
        "Response Preferences",
    ]


def test_build_context_usage_snapshot_preserves_system_instruction_chunks_around_prompt_blocks(monkeypatch):
    monkeypatch.setattr(
        context_snapshot.usage_helpers, "count_local_tokens", lambda *, text, **_kwargs: len(text.split())
    )
    monkeypatch.setattr(context_snapshot, "get_model_context_window", lambda _model: 200_000)

    snapshot = build_context_usage_snapshot(
        model="openai/gpt-5.4",
        messages=[
            {
                "role": "system",
                "content": "Prefix instructions\n\n<role>Agent role</role>\n\nSuffix instructions",
            }
        ],
        tools=[],
    )

    categories = {category["id"]: category for category in snapshot["detail"]["categories"]}
    instruction_items = categories["instructions"]["items"]
    assert [item["label"] for item in instruction_items] == [
        "System instructions 1",
        "System instructions 2",
    ]
    assert [item["content"] for item in instruction_items] == [
        "Prefix instructions",
        "Suffix instructions",
    ]
    prompt_block = categories["prompt_blocks"]["items"][0]
    assert instruction_items[0]["render_order"] == 0
    assert prompt_block["render_order"] == 1
    assert instruction_items[1]["render_order"] == 2
    assert instruction_items[0]["metadata"]["end_offset"] <= prompt_block["metadata"]["start_offset"]
    assert prompt_block["metadata"]["end_offset"] <= instruction_items[1]["metadata"]["start_offset"]
    assert instruction_items[1]["metadata"]["start_offset"] > instruction_items[0]["metadata"]["end_offset"]

    detail = context_usage_detail_from_metrics(
        {
            "primary_input_tokens": _snapshot_input_tokens(snapshot),
            CONTEXT_USAGE_DETAIL_METRIC_KEY: snapshot["detail"],
        }
    )
    assert detail is not None
    assert [item["label"] for item in detail["ordered_items"]] == [
        "System instructions 1",
        "Role",
        "System instructions 2",
    ]


def test_build_context_usage_snapshot_preserves_user_message_chunks_around_runtime_blocks(monkeypatch):
    monkeypatch.setattr(
        context_snapshot.usage_helpers, "count_local_tokens", lambda *, text, **_kwargs: len(text.split())
    )
    monkeypatch.setattr(context_snapshot, "get_model_context_window", lambda _model: 200_000)

    snapshot = build_context_usage_snapshot(
        model="openai/gpt-5.4",
        messages=[
            {
                "role": "user",
                "content": (
                    "Question intro\n\n"
                    "<turn_context>Runtime state</turn_context>\n\n"
                    "Middle user text\n\n"
                    "<attached_document>Account note</attached_document>\n\n"
                    "Final user text"
                ),
            }
        ],
        tools=[],
    )

    detail = context_usage_detail_from_metrics(
        {
            "primary_input_tokens": _snapshot_input_tokens(snapshot),
            CONTEXT_USAGE_DETAIL_METRIC_KEY: snapshot["detail"],
        }
    )

    assert detail is not None
    assert [item["source_type"] for item in detail["ordered_items"]] == [
        "user_message",
        "runtime_context",
        "user_message",
        "retrieved_context",
        "user_message",
    ]
    assert [item["content"] for item in detail["ordered_items"]] == [
        "Question intro",
        "<turn_context>Runtime state</turn_context>",
        "Middle user text",
        "<attached_document>Account note</attached_document>",
        "Final user text",
    ]


def test_build_context_usage_snapshot_groups_user_routed_prompt_blocks(monkeypatch):
    monkeypatch.setattr(
        context_snapshot.usage_helpers, "count_local_tokens", lambda *, text, **_kwargs: len(text.split())
    )
    monkeypatch.setattr(context_snapshot, "get_model_context_window", lambda _model: 200_000)

    snapshot = build_context_usage_snapshot(
        model="openai/gpt-5.4",
        messages=[
            {
                "role": "user",
                "content": (
                    "<turn_guidance>Prefer CRM records.</turn_guidance>\n\n"
                    "Find the renewal risks.\n\n"
                    "<turn_context>Runtime state</turn_context>\n\n"
                    "<system_reminders><aftercare>Check blockers.</aftercare></system_reminders>"
                ),
            }
        ],
        tools=[],
    )

    detail = context_usage_detail_from_metrics(
        {
            "primary_input_tokens": _snapshot_input_tokens(snapshot),
            CONTEXT_USAGE_DETAIL_METRIC_KEY: snapshot["detail"],
        }
    )

    assert detail is not None
    categories = {category["id"]: category for category in detail["categories"]}
    assert [item["label"] for item in categories["prompt_blocks"]["items"]] == ["Turn Guidance"]
    assert categories["turn_context"]["items"][0]["label"] == "Turn Context"
    assert categories["system_reminders"]["items"][0]["label"] == "System Reminders"
    assert categories["conversation"]["items"][0]["content"] == "Find the renewal risks."
    assert [item["label"] for item in detail["ordered_items"]] == [
        "Turn Guidance",
        "User message 1",
        "Turn Context",
        "System Reminders",
    ]


def test_build_context_usage_snapshot_keeps_request_turn_reminder_and_event_surfaces_distinct(monkeypatch):
    monkeypatch.setattr(
        context_snapshot.usage_helpers, "count_local_tokens", lambda *, text, **_kwargs: len(text.split())
    )
    monkeypatch.setattr(context_snapshot, "get_model_context_window", lambda _model: 200_000)

    snapshot = build_context_usage_snapshot(
        model="openai/gpt-5.4",
        messages=[
            {
                "role": "system",
                "content": "<request_context><datetime>Today</datetime></request_context>",
            },
            {
                "role": "user",
                "content": (
                    "Answer this\n\n"
                    "<turn_context><page_context>Home</page_context></turn_context>\n\n"
                    "<system_context><page_context>Legacy home</page_context></system_context>\n\n"
                    "<system_reminders><context_loading_warnings>None</context_loading_warnings></system_reminders>\n\n"
                    "<system_events><artifact_summary>Report ready</artifact_summary></system_events>"
                ),
            },
        ],
        tools=[],
    )

    detail = context_usage_detail_from_metrics(
        {
            "primary_input_tokens": _snapshot_input_tokens(snapshot),
            CONTEXT_USAGE_DETAIL_METRIC_KEY: snapshot["detail"],
        }
    )

    assert detail is not None
    categories = {category["id"]: category for category in detail["categories"]}
    assert categories["request_context"]["items"][0]["label"] == "Request Context"
    assert categories["turn_context"]["items"][0]["label"] == "Turn Context"
    assert categories["turn_context"]["items"][1]["label"] == "System Context"
    assert categories["system_reminders"]["items"][0]["label"] == "System Reminders"
    assert categories["system_events"]["items"][0]["label"] == "System Events"
    assert "Prompt Blocks" not in [item["label"] for item in categories.get("prompt_blocks", {}).get("items", [])]
