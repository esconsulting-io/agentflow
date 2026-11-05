"""Token budgets must protect model context without repeated tokenization."""

import json

import pytest

from framework.tools.result_bounding import dumps_tool_message


@pytest.mark.parametrize("model", ["openai/gpt-4o", "anthropic/claude-sonnet-4-5"])
@pytest.mark.parametrize(
    "text",
    ["你好世界🙂" * 900, '\\"\n\t' * 2_000, "const x = {key: 123};\n" * 600],
    ids=["multilingual", "escaped", "code"],
)
def test_token_fitting_measures_complete_messages_and_preserves_retrieval(model, text, monkeypatch):
    from framework.tools import result_bounding

    monkeypatch.setattr(result_bounding, "get_model_context_window", lambda _model: 4_000)
    original = {"role": "tool", "tool_call_id": "call_full", "name": "source", "content": dumps_tool_message(text)}
    assert result_bounding.count_tool_message_tokens(original, model=model) > 1_000
    [fitted] = result_bounding.fit_tool_messages_to_model([original], model=model)
    assert result_bounding.count_tool_message_tokens(fitted, model=model) <= 1_000
    envelope = json.loads(fitted["content"])
    assert envelope["budget_tokens"] == 1_000
    assert envelope["retrieval"]["cache_id"] == "call_full"
    assert original["content"] == dumps_tool_message(text)
    assert result_bounding.fit_tool_messages_to_model([fitted], model=model) == [fitted]

    recovered = []
    start = 0
    while start is not None:
        page = result_bounding.result_page(
            text,
            cache_id="call_full",
            path="",
            budget_chars=result_bounding.STORED_RESULT_MAX_CHARS,
            budget_tokens=1_000,
            count_tokens=lambda content: result_bounding.count_tool_message_tokens(
                {**original, "content": content}, model=model
            ),
            offset=None,
            limit=None,
            start_char=start,
        )
        assert (
            result_bounding.count_tool_message_tokens({**original, "content": dumps_tool_message(page)}, model=model)
            <= 1_000
        )
        recovered.append(page["text"])
        following = page["next_start_char"]
        assert following is None or following > start
        start = following
    assert "".join(recovered) == text


def test_low_token_density_result_is_not_cut_just_because_it_has_many_characters(monkeypatch):
    from framework.tools import result_bounding

    monkeypatch.setattr(result_bounding, "get_model_context_window", lambda _model: 8_000)
    message = {"role": "tool", "tool_call_id": "call_full", "content": "a" * 12_000}
    assert result_bounding.count_tool_message_tokens(message, model="openai/gpt-4o") < 2_000
    assert result_bounding.fit_tool_messages_to_model([message], model="openai/gpt-4o") == [message]


def test_missing_token_count_is_an_error_instead_of_a_zero_size_result():
    from framework.tools.result_bounding import fit_tool_messages_to_model

    with pytest.raises(ValueError, match="positive count"):
        fit_tool_messages_to_model(
            [{"role": "tool", "content": "important output"}],
            model="anthropic/claude-sonnet-4-5",
            count_tokens=lambda _message: 0,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["a" * 4_000, "你好🙂" * 5_000], ids=["fits", "needs-preview"])
async def test_history_sizing_and_final_guard_reuse_tool_token_counts(content, monkeypatch):
    from framework.agents import conversation_memory
    from framework.agents.conversation_memory import ConversationMemoryManager
    from framework.tools import result_bounding

    monkeypatch.setattr(result_bounding, "get_model_context_window", lambda _model: 8_000)
    original_counter = conversation_memory._count_message_tokens
    tool_counts = []

    def count(messages, model):
        if len(messages) == 1 and messages[0].get("role") == "tool":
            tool_counts.append(model)
        return original_counter(messages, model)

    monkeypatch.setattr(conversation_memory, "_count_message_tokens", count)
    manager = ConversationMemoryManager()
    plain_chat = [{"role": "user", "content": "hello"}]
    assert await manager.fit_tool_messages_to_model(plain_chat, model="test/no-tool-model-needed") == plain_chat
    assert tool_counts == []
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_full", "type": "function", "function": {"name": "source", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_full", "content": content},
    ]
    for model in ("openai/gpt-5.4", "anthropic/claude-sonnet-4-5"):
        assert await manager.manage_conversation_history(messages, active_model=model) is messages
        calls_after_history = list(tool_counts)
        fitted = await manager.fit_tool_messages_to_model(messages, model=model)
        await manager.count_outbound_context_tokens(fitted, tools=None, model=model)
        assert await manager.fit_tool_messages_to_model(messages, model=model) == fitted
        assert tool_counts == calls_after_history
    if content.startswith("a"):
        assert tool_counts == ["openai/gpt-5.4", "anthropic/claude-sonnet-4-5"]


def test_client_shaped_result_sidecar_cannot_become_provider_evidence():
    from framework.llm.litellm_service import _strip_internal_message_keys
    from framework.models.child_notice import CHILD_NOTICE_RESULT_KEY
    from framework.tools.result_bounding import fit_tool_messages_to_model

    message = {
        "role": "user",
        "content": "User text",
        CHILD_NOTICE_RESULT_KEY: {
            "content": "unvalidated result",
            "tool_call_id": "foreign_call",
            "tool_name": "source",
        },
    }
    with pytest.raises(ValueError, match="canonical child-notice result"):
        fit_tool_messages_to_model([message], model="openai/gpt-5.4-mini")
    with pytest.raises(ValueError, match="canonical child-notice result"):
        _strip_internal_message_keys(dict(message))


def test_receipt_result_refits_from_immutable_source_when_the_model_budget_changes(monkeypatch):
    from framework.models.child_notice import CHILD_NOTICE_RESULT_KEY, ChildNoticeResult, render_child_notice_message
    from framework.tools import result_bounding

    window = 8_000
    monkeypatch.setattr(result_bounding, "get_model_context_window", lambda _model: window)
    result = ChildNoticeResult(
        content=dumps_tool_message({"finding": "你好🙂" * 5_000}), tool_call_id="peer_call", tool_name="Researcher"
    )
    original = {"role": "user", "content": "The peer finished.", CHILD_NOTICE_RESULT_KEY: result}
    [first] = result_bounding.fit_tool_messages_to_model([original], model="openai/gpt-5.4-mini")
    first_result = first[CHILD_NOTICE_RESULT_KEY]
    assert json.loads(first_result.fitted_content)["budget_tokens"] == 2_000
    window = 4_000
    [second] = result_bounding.fit_tool_messages_to_model([first], model="openai/gpt-5.4-mini")
    second_result = second[CHILD_NOTICE_RESULT_KEY]
    assert second_result.content == result.content
    assert json.loads(second_result.fitted_content)["budget_tokens"] == 1_000
    assert json.loads(second_result.fitted_content)["retrieval"]["cache_id"] == "peer_call"
    assert CHILD_NOTICE_RESULT_KEY not in render_child_notice_message(second)
    assert original[CHILD_NOTICE_RESULT_KEY] is result and result.fitted_content is None
