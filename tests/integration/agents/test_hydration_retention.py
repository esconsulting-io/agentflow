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
    HYDRATION_TTL_USER_TURNS,
    EvictionOutcome,
    evict_stale_tool_results,
)
from framework.context_usage import build_context_usage_snapshot
from framework.database.base import ConversationPartData
from framework.database.connection import close_database, set_current_tenant
from framework.models.enums import MessageRole
from framework.registry import TenantToolState, tool_registry
from framework.services.conversation_service import ConversationService
from framework.tools.result_bounding import tool_result_budget_tokens
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.conversation_history import insert_historical_conversation_parts

# These framework tools must be importable so their @tool registrations run
# before parametrized cases below execute the eviction sweep.
import tools.basic.attachment_tools  # noqa: F401
import tools.conversations.read_conversation  # noqa: F401
import tools.conversations.search_current_conversation  # noqa: F401
import tools.conversations.search_past_conversations  # noqa: F401
import tools.internal.cached_result  # noqa: F401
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
    }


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

    evict_stale_tool_results(history)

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

    evict_stale_tool_results(history)

    _assert_stub(history[2]["content"], tool_name=tool_name, call_id=call_id)


def test_a_result_is_newly_evicted_on_exactly_one_turn_start_pass():
    """Each turn rebuilds history from the durable originals and re-evicts; only the pass
    on which a result crosses the TTL may report it as new, or the response chain would be
    dropped (and full history re-sent) on every later turn."""
    tool_name = "retrieval"
    payload = _big_payload(tool_name)

    def rebuilt(later_user_turns: int) -> list[dict]:
        return [
            _user("first request"),
            _assistant_with_tool_call(tool_name),
            _tool_message(tool_name, content=payload),
            *(_user(f"request {turn}") for turn in range(later_user_turns)),
        ]

    outcomes = [
        evict_stale_tool_results(rebuilt(turns))
        for turns in (HYDRATION_TTL_USER_TURNS - 1, HYDRATION_TTL_USER_TURNS, HYDRATION_TTL_USER_TURNS + 1)
    ]
    assert outcomes == [
        EvictionOutcome(evicted=0, newly_evicted=0, newly_evicted_chars=0),
        EvictionOutcome(evicted=1, newly_evicted=1, newly_evicted_chars=len(payload)),
        EvictionOutcome(evicted=1, newly_evicted=0, newly_evicted_chars=0),
    ]

    # A pass that opens no real user turn (mid-turn, or a replayed system event) sees
    # the ages the previous pass already saw.
    mid_turn = [*rebuilt(HYDRATION_TTL_USER_TURNS), _assistant_with_tool_call(tool_name, call_id="call_2")]
    assert evict_stale_tool_results(mid_turn) == EvictionOutcome(evicted=1, newly_evicted=0, newly_evicted_chars=0)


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

    evict_stale_tool_results(history)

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

    evict_stale_tool_results(history)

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

    evict_stale_tool_results(history)

    assert history[2]["content"] == small


def test_idempotent_on_second_pass():
    history = [
        _assistant_with_tool_call("retrieval"),
        _tool_message("retrieval"),
        *_three_follow_up_users(),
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
        {"role": "user", "content": "second"},
        {"role": "user", "content": "third"},
        {"role": "user", "content": "fourth"},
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
        *_three_follow_up_users(),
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
        _user("third"),
        _user("fourth"),
        _assistant_with_tool_call("load_skill", call_id="recent"),
        _tool_message("load_skill", tool_call_id="recent"),
    ]

    evict_stale_tool_results(history)

    _assert_stub(history[2]["content"], tool_name="load_skill", call_id="old")
    assert history[7]["content"] == big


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

    evict_stale_tool_results(history)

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

    evict_stale_tool_results(history)

    assert history[2]["content"] == original_content

    # A real user turn after the injection DOES age it.
    history.append(_user("genuinely new request"))
    evict_stale_tool_results(history)
    _assert_stub(history[2]["content"], tool_name="load_skill", call_id=call_id)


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
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_pre_llm_eviction_stubs_stale_tool_payload_but_preserves_audit(
    _isolated_history_cache, owned_agent_runtime
):
    from tools.internal.cached_result import get_cached_result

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

        history = await history_rebuilder.rebuild(conversation_id)
        evict_stale_tool_results(history)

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
        evict_stale_tool_results(history)

        tool_messages = [
            m for m in history if m.get("role") in (MessageRole.TOOL, "tool") and m.get("name") == "search_web"
        ]
        assert len(tool_messages) == 1
        rendered = json.loads(tool_messages[0]["content"])
        assert rendered == full_output
        assert not tool_messages[0]["content"].startswith("[Evicted ")
    finally:
        await ConversationService.delete_conversation(conversation_id)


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

        first_history = await history_rebuilder.rebuild(conversation_id)
        evict_stale_tool_results(first_history)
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
        evict_stale_tool_results(second_history)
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
        evict_stale_tool_results(history)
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
        evict_stale_tool_results(history)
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
        evict_stale_tool_results(history)
    finally:
        set_current_tenant(None)
        tool_registry._tenant_states.pop(tenant_a, None)

    assert history[2]["content"] == original_content
