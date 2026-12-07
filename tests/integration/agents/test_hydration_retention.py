"""Tests for batched hydration retention: stale evictable tool-result payloads
replay as stubs once a scope's persisted watermark covers them.

Pure cases exercise the stale-result predicate and watermark replay. The
database-backed scenarios rebuild real conversations through
``history_rebuilder``, run the turn-start batch decision against persisted
eviction state and recorded model requests, and assert the audit trail
(``conversation_parts``) is untouched while the LLM-facing history is stubbed.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from types import SimpleNamespace
import uuid

import httpx
import pytest
import sqlalchemy as sa

from framework import tool
from framework.agents import history_rebuilder
from framework.agents.conversation_memory import ConversationMemoryManager
from framework.agents.hydration_retention import (
    EVICTION_MIN_REMOVED_TOKENS,
    EVICTION_SIZE_THRESHOLD,
    _stubbed,
    evict_tool_results_at_turn_start,
    stale_tool_results,
)
from framework.agents.message_seq import SEQ_KEY, strip_seq_keys
from framework.billing import dispatch_admission, provider_dispatch_attempt, usage_recording
from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.execution_charges import BillableLineItem, ExecutionCharge
from framework.budget import BudgetContext
from framework.budget.funder_delivery import fence_from_row
from framework.context_usage import build_context_usage_snapshot
from framework.database.base import ConversationPartData
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.llm import litellm_service as llm
from framework.models.enums import MessageRole
from framework.models.executable import ExecutionContext
from framework.prompts.context_aggregation import TURN_INPUT_ENRICHMENT_KEY, build_turn_input_artifact
from framework.registry import TenantToolState, tool_registry
from framework.services.conversation_service import ConversationService
from framework.services.outbox_service import drain_outbox

# These framework tools must be importable so their @tool registrations run
# before parametrized cases below execute the eviction sweep.
import framework.tools.builtins.attachment_reads  # noqa: F401
import framework.tools.builtins.cached_result  # noqa: F401
import framework.tools.builtins.read_conversation  # noqa: F401
import framework.tools.builtins.search_current_conversation  # noqa: F401
import framework.tools.builtins.search_past_conversations  # noqa: F401
from framework.tools.result_bounding import tool_result_budget_tokens
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.conversation_history import insert_historical_conversation_parts
import tools.internal.load_skill  # noqa: F401
import tools.internal.retrieval  # noqa: F401
import tools.knowledge.read_kb_document  # noqa: F401
import tools.research.search_web  # noqa: F401
import tools.research.url_context  # noqa: F401
import tools.youtube.youtube_tools  # noqa: F401

pytestmark = [pytest.mark.integration]

EVICTABLE_TOOL_NAMES: tuple[str, ...] = (
    "get_cached_result",
    "get_url_context",
    "get_youtube_transcript",
    "load_skill",
    "read_attachment",
    "read_conversation",
    # Retired: payloads stored before retirement stay evictable.
    "read_file",
    "read_kb_document",
    "retrieval",
    "search_attachment_text",
    "search_current_conversation",
    "search_past_conversations",
    "search_web",
)


def _big_payload(tool_name: str) -> str:
    body = "x" * (EVICTION_SIZE_THRESHOLD + 256)
    return json.dumps({"tool": tool_name, "body": body})


def _tool_message(tool_name: str, *, tool_call_id: str = "call_1", content: str | None = None) -> dict:
    return {
        "role": MessageRole.TOOL,
        "tool_call_id": tool_call_id,
        "name": tool_name,
        "content": content if content is not None else _big_payload(tool_name),
        SEQ_KEY: 1,
    }


def _evict_all_stale(history: list[dict]) -> None:
    """Stub exactly the results the stale predicate selects, as a batch would."""
    for idx in stale_tool_results(history):
        history[idx] = _stubbed(history[idx])


def _user(text: str) -> dict:
    return {"role": MessageRole.USER, "content": text}


def _three_follow_up_users() -> list[dict]:
    return [_user("second request"), _user("third request"), _user("fourth request")]


def _assistant_with_tool_call(tool_name: str, *, call_id: str = "call_1") -> dict:
    return {
        "role": MessageRole.ASSISTANT,
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": tool_name, "arguments": "{}"},
            }
        ],
    }


def _assert_stub(content: str, *, tool_name: str, call_id: str) -> None:
    assert isinstance(content, str)
    assert content.startswith("[Evicted ")
    assert tool_name in content
    assert call_id in content
    assert "get_cached_result" in content


def _conversation_tokens(messages: list[dict]) -> int:
    snapshot = build_context_usage_snapshot(model="test-model", messages=messages, tools=[])
    categories = {category["id"]: category for category in snapshot["detail"]["categories"]}
    return categories["conversation"]["tokens"]


def test_no_eviction_when_no_user_turn_after():
    tool_name = "retrieval"
    history = [
        _user("first request"),
        _assistant_with_tool_call(tool_name),
        _tool_message(tool_name),
    ]
    original_content = history[2]["content"]

    _evict_all_stale(history)

    assert history[2]["content"] == original_content


@pytest.mark.parametrize("tool_name", EVICTABLE_TOOL_NAMES)
def test_eviction_after_three_real_user_turns(tool_name):
    call_id = f"call_{tool_name}"
    history = [
        _user("first request"),
        _assistant_with_tool_call(tool_name, call_id=call_id),
        _tool_message(tool_name, tool_call_id=call_id),
        *_three_follow_up_users(),
    ]

    _evict_all_stale(history)

    _assert_stub(history[2]["content"], tool_name=tool_name, call_id=call_id)


def test_research_sub_agent_defaults_to_evictable():
    """Sub-agent outputs are large synthesis answers and must default to
    evictable so the hydration sweep stubs them after the next user turn."""
    # Importing the module runs ``@sub_agent`` at decoration time, which
    # populates ``tool_registry`` with the sub-agent's evictable flag.
    import agents.research_agent  # noqa: F401

    assert tool_registry.is_evictable("ResearchAgent") is True


def test_non_evictable_tool_is_never_evicted_regardless_of_size():
    @tool(name="hydration_retention_non_evictable_probe")
    async def hydration_retention_non_evictable_probe() -> str:
        """Fixture hydration retention non evictable probe."""
        return "ok"

    history = [
        _user("first request"),
        _assistant_with_tool_call("hydration_retention_non_evictable_probe", call_id="probe_1"),
        _tool_message("hydration_retention_non_evictable_probe", tool_call_id="probe_1"),
        _user("next request"),
        _user("and another"),
    ]
    original_content = history[2]["content"]
    assert len(original_content) > EVICTION_SIZE_THRESHOLD

    _evict_all_stale(history)

    assert history[2]["content"] == original_content
    # Sanity: the same payload would have been stubbed if the tool opted in.
    registered = tool_registry.get_tool("hydration_retention_non_evictable_probe")
    assert registered is not None
    assert registered.evictable is False


def test_context_usage_snapshot_drops_stubbed_large_tool_payloads(monkeypatch):
    monkeypatch.setattr("framework.context_usage._count_tokens", lambda _model, text: len(text))
    monkeypatch.setattr("framework.context_usage._model_context_window", lambda _model: 200_000)

    tool_names = ("get_url_context", "retrieval", "get_youtube_transcript")
    history = [_user("gather everything")]
    for index, tool_name in enumerate(tool_names, start=1):
        call_id = f"call_large_{index}"
        history.extend(
            [
                _assistant_with_tool_call(tool_name, call_id=call_id),
                _tool_message(tool_name, tool_call_id=call_id),
            ]
        )
    history.extend(_three_follow_up_users())
    before_messages = [dict(message) for message in history]

    _evict_all_stale(history)

    before_tokens = _conversation_tokens(before_messages)
    after_tokens = _conversation_tokens(history)
    expected_drop = sum(
        len(before["content"]) - len(after["content"])
        for before, after in zip(before_messages, history, strict=True)
        if before.get("role") == MessageRole.TOOL
    )

    assert expected_drop > EVICTION_SIZE_THRESHOLD
    assert before_tokens - after_tokens == expected_drop


def test_below_size_threshold_is_skipped():
    small = json.dumps({"tiny": "result"})
    assert len(small) < EVICTION_SIZE_THRESHOLD
    history = [
        _user("first"),
        _assistant_with_tool_call("load_skill"),
        _tool_message("load_skill", content=small),
        _user("next"),
    ]

    _evict_all_stale(history)

    assert history[2]["content"] == small


def test_unregistered_tool_is_never_evicted():
    history = [
        _assistant_with_tool_call("custom_unknown_tool"),
        _tool_message("custom_unknown_tool"),
        _user("next"),
        _user("and another"),
    ]
    original_content = history[1]["content"]

    _evict_all_stale(history)

    assert history[1]["content"] == original_content


def test_string_role_messages_are_handled():
    history = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "name": "load_skill", "content": _big_payload("load_skill"), SEQ_KEY: 1},
        {"role": "user", "content": "second"},
        {"role": "user", "content": "third"},
        {"role": "user", "content": "fourth"},
    ]

    _evict_all_stale(history)

    _assert_stub(history[1]["content"], tool_name="load_skill", call_id="c1")


def test_eviction_does_not_mutate_original_message_dicts():
    original_message = _tool_message("load_skill", tool_call_id="call_load")
    original_content = original_message["content"]
    history = [
        _user("first"),
        _assistant_with_tool_call("load_skill", call_id="call_load"),
        original_message,
        *_three_follow_up_users(),
    ]

    _evict_all_stale(history)

    assert original_message["content"] == original_content
    assert history[2] is not original_message
    _assert_stub(history[2]["content"], tool_name="load_skill", call_id="call_load")


def test_only_old_payloads_evicted_when_recent_call_present():
    big = _big_payload("load_skill")
    history = [
        _user("first"),
        _assistant_with_tool_call("load_skill", call_id="old"),
        _tool_message("load_skill", tool_call_id="old"),
        _user("second"),
        _user("third"),
        _user("fourth"),
        _assistant_with_tool_call("load_skill", call_id="recent"),
        _tool_message("load_skill", tool_call_id="recent"),
    ]

    _evict_all_stale(history)

    _assert_stub(history[2]["content"], tool_name="load_skill", call_id="old")
    assert history[7]["content"] == big


def test_missing_tool_call_id_is_skipped():
    history = [
        _user("first"),
        _assistant_with_tool_call("load_skill"),
        {"role": MessageRole.TOOL, "name": "load_skill", "content": _big_payload("load_skill"), SEQ_KEY: 1},
        _user("next"),
    ]
    original_content = history[2]["content"]

    _evict_all_stale(history)

    assert history[2]["content"] == original_content


def test_system_event_replay_does_not_age_hydration():
    """Durable system-event rows replay as user-role messages. They must not
    count as a user turn, so a sub-agent's own in-flight tool result is not
    evicted just because a compaction/context marker replayed after it."""
    from framework.prompts.system_context import system_event_block

    call_id = "call_sys_event"
    history = [
        _user("first request"),
        _assistant_with_tool_call("load_skill", call_id=call_id),
        _tool_message("load_skill", tool_call_id=call_id),
        # A durable system-event row replays as role=user with a <system_events>
        # envelope — not a real user turn.
        {"role": MessageRole.USER, "content": system_event_block("history_compacted", "summarized")},
    ]
    original_content = history[2]["content"]

    _evict_all_stale(history)

    # The tool result survives: no genuine user turn followed it.
    assert history[2]["content"] == original_content


def test_injected_continuation_does_not_age_hydration():
    """A parent-agent continuation injected mid-task is stamped with the
    internal marker; it must not count as a fresh user turn against the
    sub-agent's own working tool results."""
    from framework.agents.hydration_retention import INJECTED_CONTINUATION_KEY

    call_id = "call_inject"
    history = [
        _user("first request"),
        _assistant_with_tool_call("load_skill", call_id=call_id),
        _tool_message("load_skill", tool_call_id=call_id),
        {"role": MessageRole.USER, "content": "keep going", INJECTED_CONTINUATION_KEY: True},
        _user("second genuine request"),
        _user("third genuine request"),
    ]
    original_content = history[2]["content"]

    _evict_all_stale(history)

    assert history[2]["content"] == original_content

    # A real user turn after the injection DOES age it.
    history.append(_user("genuinely new request"))
    _evict_all_stale(history)
    _assert_stub(history[2]["content"], tool_name="load_skill", call_id=call_id)


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    await close_database()
    yield


_CACHE_MODEL = "anthropic/claude-sonnet-4-5-20250929"
_NO_TTL_MODEL = "openai/gpt-5.4"


async def _turn_start(history: list[dict], conversation_id: str, *, model: str = _CACHE_MODEL):
    return await evict_tool_results_at_turn_start(
        history,
        conversation_id=conversation_id,
        scope_key=None,
        model=model,
        memory_manager=ConversationMemoryManager(),
    )


@pytest.fixture
def _isolated_history_cache(monkeypatch):
    from framework.utils.shared_cache import SharedCache

    fresh = SharedCache(cache_name="hydration_retention_test", ttl_sec=60)
    monkeypatch.setattr(history_rebuilder, "_history_cache", fresh)
    yield


@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_persisted_eviction_replays_as_a_retrievable_stub_and_preserves_audit(
    _isolated_history_cache, owned_agent_runtime
):
    """Fails when a result under the scope's watermark replays in full, cannot be re-fetched, or is mutated."""
    from framework.tools.builtins.cached_result import get_cached_result

    base_ts = utc_now_naive()
    full_output = {
        "conversation_id": "C123",
        "messages": [{"ts": str(index), "user": "U123", "text": "x" * 800} for index in range(8)],
    }
    conv = await ConversationService.create_conversation(
        title="hydration retention integration",
        owner_user_id=owned_agent_runtime.identity.user_id,
        agent_id=owned_agent_runtime.identity.agent_id,
    )
    conversation_id = conv.id

    try:
        parts = [
            ConversationPartData(
                id="p_u1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="please read that page",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id="call_url_context_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="get_url_context",
                input_data={"url": "https://example.com/retention"},
                status="running",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1_resp",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id="call_url_context_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="get_url_context",
                output_data=full_output,
                status="completed",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_a1",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=4,
                call_id="root_1",
                content="read the page",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_u2",
                conversation_id=conversation_id,
                part_type="user",
                seq=5,
                content="summarize that page",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_u3",
                conversation_id=conversation_id,
                part_type="user",
                seq=6,
                content="compare the findings",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_u4",
                conversation_id=conversation_id,
                part_type="user",
                seq=7,
                content="what should I do next?",
                started_at=base_ts,
            ),
        ]
        for part in parts:
            await insert_historical_conversation_parts(part)
        await ConversationService.advance_tool_result_eviction_watermark(conversation_id, None, 3)

        history = await history_rebuilder.rebuild(conversation_id)
        assert await _turn_start(history, conversation_id) is None

        tool_messages = [
            m for m in history if m.get("role") in (MessageRole.TOOL, "tool") and m.get("name") == "get_url_context"
        ]
        assert len(tool_messages) == 1
        _assert_stub(
            tool_messages[0]["content"],
            tool_name="get_url_context",
            call_id="call_url_context_1",
        )
        assert (
            await get_cached_result(
                "call_url_context_1",
                runtime=build_tool_runtime_context(
                    call_id="hydrate-retained",
                    conversation_id=conversation_id,
                    parent_call_id="root_1",
                    root_call_id="root_1",
                    tenant_id=owned_agent_runtime.identity.tenant_id,
                    user_id=owned_agent_runtime.identity.user_id,
                    agent_id=owned_agent_runtime.identity.agent_id,
                    conversation_history=history,
                    result_model="anthropic/claude-sonnet-4-5",
                    result_budget_tokens=tool_result_budget_tokens("anthropic/claude-sonnet-4-5"),
                ),
            )
            == full_output
        )

        active_parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
        response_parts = [
            p for p in active_parts if p.part_type == "tool_response" and p.tool_name == "get_url_context"
        ]
        assert len(response_parts) == 1
        assert response_parts[0].output_data == full_output
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.usefixtures("requires_database")
@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_pre_llm_eviction_keeps_payload_within_same_user_turn(_isolated_history_cache):
    base_ts = utc_now_naive()
    payload_body = "y" * (EVICTION_SIZE_THRESHOLD + 4096)
    full_output = {"hits": [{"text": payload_body}]}
    conv = await ConversationService.create_conversation(
        title="hydration retention same-turn",
    )
    conversation_id = conv.id

    try:
        parts = [
            ConversationPartData(
                id="p_u1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="search the web",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id="call_search_web_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="search_web",
                input_data={"query": "anything"},
                status="running",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1_resp",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id="call_search_web_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="search_web",
                output_data=full_output,
                status="completed",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_a1",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=4,
                call_id="root_1",
                content="here are the results",
                started_at=base_ts,
            ),
        ]
        for part in parts:
            await insert_historical_conversation_parts(part)

        history = await history_rebuilder.rebuild(conversation_id)
        assert await _turn_start(history, conversation_id) is None

        tool_messages = [
            m for m in history if m.get("role") in (MessageRole.TOOL, "tool") and m.get("name") == "search_web"
        ]
        assert len(tool_messages) == 1
        rendered = json.loads(tool_messages[0]["content"])
        assert rendered == full_output
        assert not tool_messages[0]["content"].startswith("[Evicted ")
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.usefixtures("requires_database")
@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_rebuild_cache_snapshot_is_not_polluted_by_eviction(_isolated_history_cache):
    base_ts = utc_now_naive()
    payload_body = "z" * (EVICTION_SIZE_THRESHOLD + 4096)
    full_output = {"skill_id": "bar", "body": payload_body}
    conv = await ConversationService.create_conversation(
        title="hydration retention cache snapshot",
    )
    conversation_id = conv.id

    try:
        parts = [
            ConversationPartData(
                id="p_u1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="please load skill bar",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id="call_load_skill_bar",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="load_skill",
                input_data={"skill_id": "bar"},
                status="running",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1_resp",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id="call_load_skill_bar",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="load_skill",
                output_data=full_output,
                status="completed",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_a1",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=4,
                call_id="root_1",
                content="loaded",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_u2",
                conversation_id=conversation_id,
                part_type="user",
                seq=5,
                content="follow-up question",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_u3",
                conversation_id=conversation_id,
                part_type="user",
                seq=6,
                content="another follow-up",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_u4",
                conversation_id=conversation_id,
                part_type="user",
                seq=7,
                content="final follow-up",
                started_at=base_ts,
            ),
        ]
        for part in parts:
            await insert_historical_conversation_parts(part)
        await ConversationService.advance_tool_result_eviction_watermark(conversation_id, None, 3)

        first_history = await history_rebuilder.rebuild(conversation_id)
        assert await _turn_start(first_history, conversation_id) is None
        first_tool_msg = next(
            m for m in first_history if m.get("role") in (MessageRole.TOOL, "tool") and m.get("name") == "load_skill"
        )
        _assert_stub(
            first_tool_msg["content"],
            tool_name="load_skill",
            call_id="call_load_skill_bar",
        )

        second_history = await history_rebuilder.rebuild(conversation_id)
        second_tool_msg = next(
            m for m in second_history if m.get("role") in (MessageRole.TOOL, "tool") and m.get("name") == "load_skill"
        )
        assert json.loads(second_tool_msg["content"]) == full_output
        assert await _turn_start(second_history, conversation_id) is None
        second_tool_msg = next(
            m for m in second_history if m.get("role") in (MessageRole.TOOL, "tool") and m.get("name") == "load_skill"
        )
        _assert_stub(
            second_tool_msg["content"],
            tool_name="load_skill",
            call_id="call_load_skill_bar",
        )
    finally:
        await ConversationService.delete_conversation(conversation_id)


def _turn_parts(
    conversation_id: str, turn: int, seq: int, *, user_text: str, result: dict | None
) -> list[ConversationPartData]:
    """One persisted turn: the user message, an optional search_web call and result, and the answer."""
    base_ts = utc_now_naive()
    root = f"root_{turn}"
    parts = [
        ConversationPartData(
            id=f"p_u{turn}",
            conversation_id=conversation_id,
            part_type="user",
            seq=seq,
            content=user_text,
            enrichment_data={TURN_INPUT_ENRICHMENT_KEY: build_turn_input_artifact(user_text)},
            started_at=base_ts,
        )
    ]
    if result is not None:
        parts += [
            ConversationPartData(
                id=f"p_req{turn}",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=seq + 1,
                call_id=f"call_search_{turn}",
                parent_call_id=root,
                root_call_id=root,
                tool_name="search_web",
                input_data={"query": f"turn {turn}"},
                status="running",
                started_at=base_ts,
            ),
            ConversationPartData(
                id=f"p_resp{turn}",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=seq + 2,
                call_id=f"call_search_{turn}",
                parent_call_id=root,
                root_call_id=root,
                tool_name="search_web",
                output_data=result,
                status="completed",
                started_at=base_ts,
            ),
        ]
    parts.append(
        ConversationPartData(
            id=f"p_a{turn}",
            conversation_id=conversation_id,
            part_type="agent_text",
            seq=seq + 3,
            call_id=root,
            content=f"answer {turn}",
            started_at=base_ts,
        )
    )
    return parts


def _search_result(turn: int, findings: int) -> dict:
    return {"results": " ".join(f"turn {turn} finding {index} about the market" for index in range(findings))}


def _tool_contents(messages: list[dict]) -> dict[str, str]:
    return {m["tool_call_id"]: m["content"] for m in messages if m.get("role") in (MessageRole.TOOL, "tool")}


@pytest.mark.usefixtures("requires_database")
@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_tool_heavy_conversation_evicts_once_in_one_batch_when_removed_tokens_pay(
    _isolated_history_cache, monkeypatch
):
    """Fails when eviction runs before pending stale tokens reach the threshold, evicts one result at a
    time, rewrites history before the earliest evicted result, or re-renders evicted turns afterwards."""
    from framework.agents import hydration_retention

    increments: list[tuple[str, list[str] | None, dict]] = []
    monkeypatch.setattr(
        hydration_retention,
        "safe_increment",
        lambda metric, tags=None, **kwargs: increments.append((metric, tags, kwargs)),
    )
    conversation = await ConversationService.create_conversation(title="batched eviction")
    conversation_id = conversation.id
    try:
        requests: list[list[dict]] = []
        batches = []
        seq = 1
        for turn in range(1, 7):
            parts = _turn_parts(conversation_id, turn, seq, user_text=f"question {turn}", result=None)
            await insert_historical_conversation_parts(parts[0])
            history = await history_rebuilder.rebuild(conversation_id)
            batches.append(await _turn_start(history, conversation_id))
            requests.append(strip_seq_keys(history))
            completed = _turn_parts(
                conversation_id, turn, seq, user_text=f"question {turn}", result=_search_result(turn, 2400)
            )
            await insert_historical_conversation_parts(*completed[1:])
            seq += 4

        # Turn 4: turn 1's result is stale, but one ~16k-token result removes too little to pay.
        assert batches[:4] == [None, None, None, None]
        assert not any(content.startswith("[Evicted ") for content in _tool_contents(requests[3]).values())

        # Turn 5: turns 1 and 2 are both pending and leave together.
        batch = batches[4]
        assert batch is not None
        assert (batch.trigger, batch.evicted) == ("removable_tokens", 2)
        assert batch.removed_tokens >= EVICTION_MIN_REMOVED_TOKENS
        fifth = _tool_contents(requests[4])
        _assert_stub(fifth["call_search_1"], tool_name="search_web", call_id="call_search_1")
        _assert_stub(fifth["call_search_2"], tool_name="search_web", call_id="call_search_2")
        assert not fifth["call_search_3"].startswith("[Evicted ")
        assert (
            increments
            == [("context_ledger.events", ["decision:eviction", "outcome:applied"], {"include_tenant": False})] * 2
        )

        # Everything before the earliest evicted result is the bytes turn 4 sent.
        change_point = next(
            index for index, message in enumerate(requests[4]) if message.get("tool_call_id") == "call_search_1"
        )
        assert requests[4][:change_point] == requests[3][:change_point]
        assert await ConversationService.get_tool_result_eviction_watermark(conversation_id, None) == 7

        # Turn 6: turn 3 alone is pending again; the evicted turns replay as the same stubs.
        assert batches[5] is None
        assert requests[5][: len(requests[4])] == requests[4]
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.usefixtures("requires_database")
@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_conversation_persisted_before_batching_replays_unchanged(_isolated_history_cache):
    """Fails when an existing conversation's older user turns re-render or its results are evicted
    without a batch decision."""
    conversation = await ConversationService.create_conversation(title="pre-batching conversation")
    conversation_id = conversation.id
    enriched = "<system_reminders>\n<archival_memory>historical context</archival_memory>\n</system_reminders>\n\nq1"
    try:
        first_turn = _turn_parts(conversation_id, 1, 1, user_text="q1", result=_search_result(1, 200))
        first_turn[0] = first_turn[0].model_copy(
            update={"enrichment_data": {TURN_INPUT_ENRICHMENT_KEY: build_turn_input_artifact(enriched)}}
        )
        parts = [*first_turn]
        for turn in range(2, 7):
            parts += _turn_parts(conversation_id, turn, 1 + 4 * (turn - 1), user_text=f"q{turn}", result=None)
        await insert_historical_conversation_parts(*parts[:-1])

        history = await history_rebuilder.rebuild(conversation_id)
        assert await _turn_start(history, conversation_id) is None

        user_contents = [m["content"] for m in history if m.get("role") in (MessageRole.USER, "user")]
        assert len(user_contents) == 6
        assert user_contents[0].endswith(enriched)
        assert not any("<replay_enrichment_omitted" in content for content in user_contents)
        assert json.loads(_tool_contents(history)["call_search_1"]) == _search_result(1, 200)
        assert await ConversationService.get_tool_result_eviction_watermark(conversation_id, None) is None
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.fixture
async def _admitted_funding(processing_tenant, funded_processing_tenant):
    funding, _fence, authority = funded_processing_tenant
    yield funding
    # Historical clocks may cross a month boundary. Remove only this disposable
    # tenant's exact Redis projections, including any prior-period pool it opened.
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    sa.text(
                        "SELECT environment,shard_key,subject_key,period_start,generation,policy_digest,cap_usd "
                        "FROM funder_authorities WHERE tenant_name=:tenant"
                    ),
                    {"tenant": processing_tenant},
                )
            )
            .mappings()
            .all()
        )
    for row in rows:
        fence = fence_from_row(row)
        keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
        if keys:
            await authority.redis.delete(*keys)


async def _record_model_request(
    tenant: str, conversation_id: str, context: ExecutionContext, *, funding: BudgetContext, monkeypatch
) -> None:
    """Settle one admitted provider-receipt charge and land its usage row."""
    attempt = await _arm_dispatch(
        tenant,
        conversation_id,
        "openai/gpt-5.4-mini",
        seconds_ago=0,
        funding=funding,
        monkeypatch=monkeypatch,
        context=context,
    )
    total = Decimal("0.01")
    assert await usage_recording.record_llm_usage_event(
        tenant_id=tenant,
        context=context,
        model="openai/gpt-5.4-mini",
        input_tokens=40,
        output_tokens=8,
        cached_tokens=0,
        cache_write_tokens=0,
        success=True,
        total_cost_usd=total,
        execution_charge=ExecutionCharge(
            source="provider_receipt",
            source_reference=f"receipt:{attempt.usage_event_key}",
            lines=(
                BillableLineItem(
                    meter="request_total",
                    quantity=Decimal(1),
                    unit="request",
                    unit_size=Decimal(1),
                    unit_price=total,
                    amount=total,
                ),
            ),
            total=total,
        ),
        installation_id=None,
        billing_scope_id="local-development",
        credential_version_id="local-development",
        provider_dispatch_attempt=attempt,
        usage_event_key=attempt.usage_event_key,
    )
    db = await get_database()
    for _ in range(100):
        await drain_outbox(limit=50)
        async with db.async_session_factory() as session:
            if not await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")):
                return
        await asyncio.sleep(0.05)
    raise AssertionError("usage outbox did not drain")


async def _arm_dispatch(
    tenant: str,
    conversation_id: str,
    model: str,
    *,
    seconds_ago: int,
    funding: BudgetContext,
    monkeypatch,
    context: ExecutionContext | None = None,
):
    """Exercise PG/Redis admission at a bounded historical dispatch instant."""
    assert type(seconds_ago) is int and 0 <= seconds_ago <= 3600
    captured_at = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)

    class DispatchClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return captured_at.astimezone(tz) if tz is not None else captured_at.replace(tzinfo=None)

    usage_context = (
        context
        if context is not None
        else ExecutionContext(
            call_id=f"hydration-{uuid.uuid4()}",
            conversation_id=conversation_id,
            budget_context=funding,
        )
    )
    params = {"messages": [{"role": "user", "content": "Cache-retention fixture request"}], "max_tokens": 64}
    with monkeypatch.context() as clock:
        clock.setattr(llm, "datetime", DispatchClock)
        clock.setattr(provider_dispatch_attempt, "datetime", DispatchClock)
        clock.setattr(dispatch_admission, "datetime", DispatchClock)
        plan = await llm._capture_chat_charge_plan(
            model=model,
            tenant_id=tenant,
            params=params,
            input_field="messages",
            service_tier=None,
            credentials=SimpleNamespace(
                billing_scope_id="local-development", credential_version_id="local-development"
            ),
        )
        attempt = await llm.arm_provider_dispatch_accounting(
            tenant_id=tenant,
            usage_event_key=uuid.uuid4().hex,
            model=model,
            context=usage_context,
            charge_plan=plan,
            request_params=params,
        )
    assert attempt is not None
    db = await get_database()
    async with db.async_session_factory() as session:
        phase, bound = (
            await session.execute(
                sa.text(
                    "SELECT e.phase,EXISTS(SELECT 1 FROM funder_attempt_bindings b WHERE b.attempt_id=e.attempt_id) "
                    "FROM provider_attempt_evidence e WHERE e.attempt_id=:id"
                ),
                {"id": uuid.UUID(attempt.attempt_id)},
            )
        ).one()
    assert phase == "dispatchable" and bound is True
    return attempt


async def _reject_dispatch(tenant: str, model: str, context: ExecutionContext, attempt):
    from framework.llm.providers.errors import ProviderAuthenticationError, raise_for_provider_status

    response = httpx.Response(401, request=httpx.Request("POST", "https://provider.example.test/messages"))
    with pytest.raises(ProviderAuthenticationError) as error:
        raise_for_provider_status(response, provider=model.split("/", 1)[0])
    no_spend = llm.provider_rejection_proves_no_spend(error.value)
    assert no_spend is True
    assert await llm.record_provider_attempt_failure(
        tenant_id=tenant,
        model=model,
        context=context,
        usage_event_key=attempt.usage_event_key,
        provider_dispatch_attempt=attempt,
        duration_ms=1,
        error_type=type(error.value).__name__,
        operation="chat_completion",
        provider_started=True,
        no_spend_proven=no_spend,
    )


async def _stale_result_conversation() -> str:
    conversation = await ConversationService.create_conversation(title="expired cache eviction")
    parts = _turn_parts(conversation.id, 1, 1, user_text="q1", result=_search_result(1, 200))
    for turn in range(2, 5):
        parts += _turn_parts(conversation.id, turn, 1 + 4 * (turn - 1), user_text=f"q{turn}", result=None)
    await insert_historical_conversation_parts(*parts[:-1])
    return conversation.id


async def _turn_start_result(conversation_id: str, model: str):
    history = await history_rebuilder.rebuild(conversation_id)
    batch = await _turn_start(history, conversation_id, model=model)
    return batch, _tool_contents(history)["call_search_1"]


@pytest.mark.asyncio
async def test_expired_provider_cache_evicts_pending_results_at_turn_start(
    processing_tenant, _admitted_funding, monkeypatch
):
    """Fails when a stale result below the token threshold is kept once the model's cache TTL has passed
    since the conversation's last dispatch to that model, or is evicted for a model with no published TTL."""
    conversation_id = await _stale_result_conversation()
    await _arm_dispatch(
        processing_tenant,
        conversation_id,
        _CACHE_MODEL,
        seconds_ago=360,
        funding=_admitted_funding,
        monkeypatch=monkeypatch,
    )
    await _arm_dispatch(
        processing_tenant,
        conversation_id,
        _NO_TTL_MODEL,
        seconds_ago=3600,
        funding=_admitted_funding,
        monkeypatch=monkeypatch,
    )

    batch, content = await _turn_start_result(conversation_id, _NO_TTL_MODEL)
    assert batch is None and not content.startswith("[Evicted ")

    batch, content = await _turn_start_result(conversation_id, _CACHE_MODEL)
    assert batch is not None
    assert (batch.trigger, batch.evicted) == ("cache_expired", 1)
    assert 0 < batch.removed_tokens < EVICTION_MIN_REMOVED_TOKENS
    _assert_stub(content, tool_name="search_web", call_id="call_search_1")
    assert await ConversationService.get_tool_result_eviction_watermark(conversation_id, None) == 3


@pytest.mark.asyncio
async def test_long_tool_loop_keeps_the_cache_warm(processing_tenant, _admitted_funding, monkeypatch):
    """Fails when a tool loop whose first request is older than the TTL, but whose last request is recent,
    is treated as an expired cache."""
    conversation_id = await _stale_result_conversation()
    for seconds_ago in (900, 600, 300, 30):
        await _arm_dispatch(
            processing_tenant,
            conversation_id,
            _CACHE_MODEL,
            seconds_ago=seconds_ago,
            funding=_admitted_funding,
            monkeypatch=monkeypatch,
        )

    batch, content = await _turn_start_result(conversation_id, _CACHE_MODEL)

    assert batch is None and not content.startswith("[Evicted ")


@pytest.mark.asyncio
@pytest.mark.parametrize("recent_kind", ["other_model", "prepared", "rejected", "unknown"])
async def test_only_cache_eligible_dispatch_evidence_keeps_results_warm(
    processing_tenant, _admitted_funding, monkeypatch, recent_kind
):
    """Preparation and proven no-spend cannot refresh an expired provider cache."""
    conversation_id = await _stale_result_conversation()
    await _arm_dispatch(
        processing_tenant,
        conversation_id,
        _CACHE_MODEL,
        seconds_ago=360,
        funding=_admitted_funding,
        monkeypatch=monkeypatch,
    )
    if recent_kind == "prepared":
        funding = AttemptFundingEvidence(
            tenant_id=processing_tenant,
            captured_at=datetime.now(timezone.utc),
            context=_admitted_funding,
            user_id=None,
            principal_type="system",
        )
        recent = await provider_dispatch_attempt.arm_provider_dispatch_attempt(
            tenant_id=processing_tenant,
            usage_event_key=uuid.uuid4().hex,
            dispatch_evidence={
                "funding": funding.model_dump(mode="json", by_alias=True),
                "provider": "anthropic",
                "model_name": _CACHE_MODEL,
                "operation": "chat_completion",
                "installation_id": None,
                "billing_scope_id": "local-development",
                "credential_version_id": "local-development",
                "principal_type": "system",
                "conversation_id": conversation_id,
                "request_digest": "a" * 64,
            },
        )
    else:
        model = "openai/gpt-5.4-mini" if recent_kind == "other_model" else _CACHE_MODEL
        recent = await _arm_dispatch(
            processing_tenant,
            conversation_id,
            model,
            seconds_ago=5,
            funding=_admitted_funding,
            monkeypatch=monkeypatch,
        )
        if recent_kind == "rejected":
            context = ExecutionContext(
                call_id="rejected-cache", conversation_id=conversation_id, budget_context=_admitted_funding
            )
            await _reject_dispatch(processing_tenant, model, context, recent)
        elif recent_kind == "unknown":
            await llm.record_provider_dispatch_unknown(recent, reason="connection_lost_after_send")
    assert recent is not None
    db = await get_database()
    async with db.async_session_factory() as session:
        phase = await session.scalar(
            sa.text("SELECT phase FROM provider_attempt_evidence WHERE attempt_id=:id"),
            {"id": uuid.UUID(recent.attempt_id)},
        )
    assert (
        phase
        == {"prepared": "pre_dispatch", "rejected": "rejected", "unknown": "unknown", "other_model": "dispatchable"}[
            recent_kind
        ]
    )
    batch, content = await _turn_start_result(conversation_id, _CACHE_MODEL)
    if recent_kind == "unknown":
        assert batch is None and not content.startswith("[Evicted ")
    else:
        assert batch is not None and batch.trigger == "cache_expired"
        _assert_stub(content, tool_name="search_web", call_id="call_search_1")


@pytest.mark.usefixtures("requires_database")
@pytest.mark.asyncio
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_regenerating_an_earlier_turn_keeps_evicted_results_stubbed(_isolated_history_cache):
    """Fails when a regenerate that leaves an evicted result young makes it replay in full (changing bytes
    before the regenerate point), or when it re-stubs later without a batch."""
    conversation = await ConversationService.create_conversation(title="regenerate after eviction")
    conversation_id = conversation.id
    try:
        parts = _turn_parts(conversation_id, 1, 1, user_text="q1", result=_search_result(1, 200))
        for turn in range(2, 6):
            parts += _turn_parts(conversation_id, turn, 1 + 4 * (turn - 1), user_text=f"q{turn}", result=None)
        await insert_historical_conversation_parts(*parts[:-1])
        await ConversationService.advance_tool_result_eviction_watermark(conversation_id, None, 3)
        before = await history_rebuilder.rebuild(conversation_id)
        assert await _turn_start(before, conversation_id) is None
        regenerate_seq = 9
        prefix = strip_seq_keys([m for m in before if (m.get(SEQ_KEY) or 0) < regenerate_seq])

        await ConversationService.mark_parts_replaced_from_seq(conversation_id, regenerate_seq)
        for turn in range(3, 7):
            regenerated = _turn_parts(conversation_id, 10 + turn, 30 + 4 * turn, user_text=f"r{turn}", result=None)
            await insert_historical_conversation_parts(regenerated[0])
            history = await history_rebuilder.rebuild(conversation_id)
            assert await _turn_start(history, conversation_id) is None
            assert strip_seq_keys(history)[: len(prefix)] == prefix
            await insert_historical_conversation_parts(regenerated[1])
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_usage_rows_record_the_history_rewrite_each_request_follows(
    processing_tenant, _admitted_funding, monkeypatch
):
    """Fails when a usage row omits the eviction or compaction its request followed, a failed attempt
    consumes it before the request that succeeds, it keeps being reported on later requests, or tokens are
    lost when an eviction and a compaction precede the same request."""
    conversation = await ConversationService.create_conversation(title="history rewrite usage")
    conversation_id = conversation.id
    context = ExecutionContext(call_id="root_1", conversation_id=conversation_id, budget_context=_admitted_funding)

    context.note_history_rewrite("eviction", 21_000)
    failed_attempt = await _arm_dispatch(
        processing_tenant,
        conversation_id,
        "openai/gpt-5.4-mini",
        seconds_ago=0,
        funding=_admitted_funding,
        monkeypatch=monkeypatch,
        context=context,
    )
    await _reject_dispatch(processing_tenant, "openai/gpt-5.4-mini", context, failed_attempt)
    await _record_model_request(
        processing_tenant, conversation_id, context, funding=_admitted_funding, monkeypatch=monkeypatch
    )
    await _record_model_request(
        processing_tenant, conversation_id, context, funding=_admitted_funding, monkeypatch=monkeypatch
    )
    context.note_history_rewrite("eviction", 300)
    context.note_history_rewrite("compaction", 90_000)
    await _record_model_request(
        processing_tenant, conversation_id, context, funding=_admitted_funding, monkeypatch=monkeypatch
    )

    db = await get_database()
    async with db.async_session_factory() as session:
        rewrites = (
            await session.scalars(
                sa.text(
                    "SELECT metadata -> 'history_rewrite' FROM llm_usage_events "
                    "WHERE conversation_id = :conversation_id ORDER BY created_at, id"
                ),
                {"conversation_id": conversation_id},
            )
        ).all()
    assert rewrites == [
        {"kind": "eviction", "removed_tokens": 21_000},
        {"kind": "eviction", "removed_tokens": 21_000},
        {"kind": "none", "removed_tokens": 0},
        {"kind": "compaction", "removed_tokens": 90_300},
    ]


def _install_tenant_user_tool(tenant_id: str, tool_obj: Tool) -> None:
    """Pin ``tool_obj`` into the tenant's ``TenantToolState._user_tools`` so the
    eviction sweep can resolve it the same way an API-created tool would after
    the per-tenant lazy-load runs."""
    state = tool_registry._tenant_states.get(tenant_id)
    if state is None:
        state = TenantToolState()
        tool_registry._tenant_states[tenant_id] = state
    state._user_tools[tool_obj.name] = tool_obj


def test_api_created_tool_evictable_true_is_stubbed_for_active_tenant():
    """An API-created (TenantToolState._user_tools) tool with ``evictable=True``
    must be stubbed by the sweep when the tenant context matches the tenant
    holding the tool. This is the Bugbot regression: prior to the
    ``is_evictable(tenant_id)`` path the sweep saw only globals and silently
    skipped SDK-registered evictable tools.
    """
    tenant_id = f"hr-tenant-{uuid.uuid4().hex[:8]}"
    user_tool = Tool(
        name=f"api_tool_evictable_{uuid.uuid4().hex[:8]}",
        description="api tool",
        func=lambda: "ok",
        evictable=True,
    )
    _install_tenant_user_tool(tenant_id, user_tool)
    call_id = f"call_{user_tool.name}"
    history = [
        _user("first request"),
        _assistant_with_tool_call(user_tool.name, call_id=call_id),
        _tool_message(user_tool.name, tool_call_id=call_id),
        *_three_follow_up_users(),
    ]

    set_current_tenant(tenant_id)
    try:
        _evict_all_stale(history)
    finally:
        set_current_tenant(None)
        tool_registry._tenant_states.pop(tenant_id, None)

    _assert_stub(history[2]["content"], tool_name=user_tool.name, call_id=call_id)


def test_api_created_tool_evictable_false_is_not_stubbed():
    """The same plumbing must respect ``evictable=False`` (the default for
    API-created tools): the response stays inlined."""
    tenant_id = f"hr-tenant-{uuid.uuid4().hex[:8]}"
    user_tool = Tool(
        name=f"api_tool_non_evictable_{uuid.uuid4().hex[:8]}",
        description="api tool",
        func=lambda: "ok",
        evictable=False,
    )
    _install_tenant_user_tool(tenant_id, user_tool)
    call_id = f"call_{user_tool.name}"
    history = [
        _user("first request"),
        _assistant_with_tool_call(user_tool.name, call_id=call_id),
        _tool_message(user_tool.name, tool_call_id=call_id),
        _user("next request"),
    ]
    original_content = history[2]["content"]
    assert len(original_content) > EVICTION_SIZE_THRESHOLD

    set_current_tenant(tenant_id)
    try:
        _evict_all_stale(history)
    finally:
        set_current_tenant(None)
        tool_registry._tenant_states.pop(tenant_id, None)

    assert history[2]["content"] == original_content


def test_api_created_tool_evictable_scoped_to_owning_tenant():
    """An evictable tool registered to tenant A must NOT cause eviction when
    the sweep runs in tenant B's context, even if tenant B's history contains
    a tool message with the same name."""
    tenant_a = f"hr-tenant-a-{uuid.uuid4().hex[:8]}"
    tenant_b = f"hr-tenant-b-{uuid.uuid4().hex[:8]}"
    shared_name = f"per_tenant_tool_{uuid.uuid4().hex[:8]}"
    tenant_a_tool = Tool(
        name=shared_name,
        description="tenant-a evictable tool",
        func=lambda: "ok",
        evictable=True,
    )
    _install_tenant_user_tool(tenant_a, tenant_a_tool)
    call_id = f"call_{shared_name}"
    history = [
        _user("first request"),
        _assistant_with_tool_call(shared_name, call_id=call_id),
        _tool_message(shared_name, tool_call_id=call_id),
        _user("next request"),
    ]
    original_content = history[2]["content"]

    set_current_tenant(tenant_b)
    try:
        _evict_all_stale(history)
    finally:
        set_current_tenant(None)
        tool_registry._tenant_states.pop(tenant_a, None)

    assert history[2]["content"] == original_content
