"""Tests for the hydration-retention sweep that stubs stale evictable
tool-result payloads in working memory.

Unit cases exercise the pure ``evict_stale_tool_results`` function. The
integration scenario rebuilds a real conversation through ``history_rebuilder``
and asserts the audit trail (``conversation_parts``) is untouched while the
LLM-facing history is stubbed.
"""

import json
import os
import uuid

import pytest

from framework import tool
from framework.agents import history_rebuilder
from framework.agents.hydration_retention import (
    EVICTION_SIZE_THRESHOLD,
    evict_stale_tool_results,
)
from framework.database.base import ConversationPartData
from framework.database.connection import close_database, get_database
from framework.models.enums import MessageRole
from framework.registry import tool_registry
from framework.services.conversation_service import ConversationService
from framework.utils.datetime_utils import utc_now_naive

# These six framework tools must be importable so their @tool registrations run
# before parametrized cases below execute the eviction sweep.
import tools.basic.file_operations  # noqa: F401
import tools.internal.cached_result  # noqa: F401
import tools.internal.load_skill  # noqa: F401
import tools.internal.retrieval  # noqa: F401
import tools.research.deep_research  # noqa: F401
import tools.research.search_web  # noqa: F401

pytestmark = [pytest.mark.integration]

EVICTABLE_TOOL_NAMES: tuple[str, ...] = (
    "deep_research",
    "get_cached_result",
    "load_skill",
    "read_file",
    "retrieval",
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
    }


def _user(text: str) -> dict:
    return {"role": MessageRole.USER, "content": text}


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


@pytest.mark.parametrize("tool_name", EVICTABLE_TOOL_NAMES)
def test_no_eviction_when_no_user_turn_after(tool_name):
    history = [
        _user("first request"),
        _assistant_with_tool_call(tool_name),
        _tool_message(tool_name),
    ]
    original_content = history[2]["content"]

    evict_stale_tool_results(history)

    assert history[2]["content"] == original_content


@pytest.mark.parametrize("tool_name", EVICTABLE_TOOL_NAMES)
def test_eviction_after_one_user_turn(tool_name):
    call_id = f"call_{tool_name}"
    history = [
        _user("first request"),
        _assistant_with_tool_call(tool_name, call_id=call_id),
        _tool_message(tool_name, tool_call_id=call_id),
        _user("next request"),
    ]

    evict_stale_tool_results(history, conversation_id="conv-test")

    _assert_stub(history[2]["content"], tool_name=tool_name, call_id=call_id)


@pytest.mark.parametrize("tool_name", EVICTABLE_TOOL_NAMES)
def test_framework_tools_declare_evictable(tool_name):
    """The framework tools that produce large un-summarized payloads must
    self-declare ``evictable=True`` so the hydration sweep stubs them."""
    registered = tool_registry.get_tool(tool_name)
    assert registered is not None, f"{tool_name} not registered"
    assert registered.evictable is True


def test_non_evictable_tool_is_never_evicted_regardless_of_size():
    @tool(name="hydration_retention_non_evictable_probe")
    async def hydration_retention_non_evictable_probe() -> str:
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

    evict_stale_tool_results(history)

    assert history[2]["content"] == original_content
    # Sanity: the same payload would have been stubbed if the tool opted in.
    registered = tool_registry.get_tool("hydration_retention_non_evictable_probe")
    assert registered is not None
    assert registered.evictable is False


def test_below_size_threshold_is_skipped():
    small = json.dumps({"tiny": "result"})
    assert len(small) < EVICTION_SIZE_THRESHOLD
    history = [
        _user("first"),
        _assistant_with_tool_call("load_skill"),
        _tool_message("load_skill", content=small),
        _user("next"),
    ]

    evict_stale_tool_results(history)

    assert history[2]["content"] == small


def test_idempotent_on_second_pass():
    history = [
        _assistant_with_tool_call("retrieval"),
        _tool_message("retrieval"),
        _user("next"),
    ]

    evict_stale_tool_results(history)
    stubbed_first_pass = history[1]["content"]
    assert stubbed_first_pass.startswith("[Evicted ")

    evict_stale_tool_results(history)

    assert history[1]["content"] == stubbed_first_pass


def test_unregistered_tool_is_never_evicted():
    history = [
        _assistant_with_tool_call("custom_unknown_tool"),
        _tool_message("custom_unknown_tool"),
        _user("next"),
        _user("and another"),
    ]
    original_content = history[1]["content"]

    evict_stale_tool_results(history)

    assert history[1]["content"] == original_content


def test_string_role_messages_are_handled():
    history = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "name": "load_skill", "content": _big_payload("load_skill")},
        {"role": "user", "content": "next"},
    ]

    evict_stale_tool_results(history)

    _assert_stub(history[1]["content"], tool_name="load_skill", call_id="c1")


def test_eviction_does_not_mutate_original_message_dicts():
    original_message = _tool_message("load_skill", tool_call_id="call_load")
    original_content = original_message["content"]
    history = [
        _user("first"),
        _assistant_with_tool_call("load_skill", call_id="call_load"),
        original_message,
        _user("next"),
    ]

    evict_stale_tool_results(history)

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
        _assistant_with_tool_call("load_skill", call_id="recent"),
        _tool_message("load_skill", tool_call_id="recent"),
    ]

    evict_stale_tool_results(history)

    _assert_stub(history[2]["content"], tool_name="load_skill", call_id="old")
    assert history[5]["content"] == big


def test_missing_tool_call_id_is_skipped():
    history = [
        _user("first"),
        _assistant_with_tool_call("load_skill"),
        {"role": MessageRole.TOOL, "name": "load_skill", "content": _big_payload("load_skill")},
        _user("next"),
    ]
    original_content = history[2]["content"]

    evict_stale_tool_results(history)

    assert history[2]["content"] == original_content


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    await close_database()
    yield


@pytest.fixture
def _isolated_history_cache(monkeypatch):
    from framework.utils.shared_cache import SharedCache

    fresh = SharedCache(cache_name="hydration_retention_test", ttl_sec=60)
    monkeypatch.setattr(history_rebuilder, "_history_cache", fresh)
    yield


@pytest.mark.asyncio
@pytest.mark.slow
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_rebuild_evicts_stale_tool_payload_but_preserves_audit(_isolated_history_cache):
    db = await get_database()
    conversation_id = f"test-hydration-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()
    payload_body = "x" * (EVICTION_SIZE_THRESHOLD + 4096)
    full_output = {"skill_id": "foo", "body": payload_body}

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="hydration retention integration",
    )

    try:
        parts = [
            ConversationPartData(
                id="p_u1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="please load skill foo",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id="call_load_skill_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="load_skill",
                input_data={"skill_id": "foo"},
                status="running",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1_resp",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id="call_load_skill_1",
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
                content="loaded skill foo",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_u2",
                conversation_id=conversation_id,
                part_type="user",
                seq=5,
                content="what was step 3 of foo?",
                started_at=base_ts,
            ),
        ]
        for part in parts:
            await db.create_conversation_part(part)

        history = await history_rebuilder.rebuild(conversation_id)

        tool_messages = [
            m for m in history if m.get("role") in (MessageRole.TOOL, "tool") and m.get("name") == "load_skill"
        ]
        assert len(tool_messages) == 1
        _assert_stub(
            tool_messages[0]["content"],
            tool_name="load_skill",
            call_id="call_load_skill_1",
        )

        active_parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
        response_parts = [p for p in active_parts if p.part_type == "tool_response" and p.tool_name == "load_skill"]
        assert len(response_parts) == 1
        assert response_parts[0].output_data == full_output
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.slow
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_rebuild_keeps_payload_within_same_user_turn(_isolated_history_cache):
    db = await get_database()
    conversation_id = f"test-hydration-same-turn-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()
    payload_body = "y" * (EVICTION_SIZE_THRESHOLD + 4096)
    full_output = {"hits": [{"text": payload_body}]}

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="hydration retention same-turn",
    )

    try:
        parts = [
            ConversationPartData(
                id="p_u1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="search the kb",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id="call_retrieval_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="retrieval",
                input_data={"query": "anything"},
                status="running",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1_resp",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id="call_retrieval_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="retrieval",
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
            await db.create_conversation_part(part)

        history = await history_rebuilder.rebuild(conversation_id)

        tool_messages = [
            m for m in history if m.get("role") in (MessageRole.TOOL, "tool") and m.get("name") == "retrieval"
        ]
        assert len(tool_messages) == 1
        rendered = json.loads(tool_messages[0]["content"])
        assert rendered == full_output
        assert not tool_messages[0]["content"].startswith("[Evicted ")
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.slow
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_rebuild_cache_snapshot_is_not_polluted_by_eviction(_isolated_history_cache):
    db = await get_database()
    conversation_id = f"test-hydration-cache-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()
    payload_body = "z" * (EVICTION_SIZE_THRESHOLD + 4096)
    full_output = {"skill_id": "bar", "body": payload_body}

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="hydration retention cache snapshot",
    )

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
        ]
        for part in parts:
            await db.create_conversation_part(part)

        first_history = await history_rebuilder.rebuild(conversation_id)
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
        _assert_stub(
            second_tool_msg["content"],
            tool_name="load_skill",
            call_id="call_load_skill_bar",
        )
    finally:
        await ConversationService.delete_conversation(conversation_id)
