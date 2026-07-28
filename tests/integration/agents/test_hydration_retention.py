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
from framework.context_usage import build_context_usage_snapshot
from framework.database.base import ConversationPartData
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.models.enums import MessageRole
from framework.registry import TenantToolState, tool_registry
from framework.services.conversation_service import ConversationService
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool
from framework.utils.datetime_utils import utc_now_naive

# These framework tools must be importable so their @tool registrations run
# before parametrized cases below execute the eviction sweep.
import tools.basic.file_operations  # noqa: F401
import tools.calls.call_tools  # noqa: F401
import tools.conversations.read_conversation  # noqa: F401
import tools.conversations.search_current_conversation  # noqa: F401
import tools.conversations.search_past_conversations  # noqa: F401
import tools.emails.emails_tools  # noqa: F401
import tools.internal.cached_result  # noqa: F401
import tools.internal.load_skill  # noqa: F401
import tools.internal.retrieval  # noqa: F401
import tools.research.account_research.account_summary  # noqa: F401
import tools.research.account_research.activity_timeline  # noqa: F401
import tools.research.account_research.company_news  # noqa: F401
import tools.research.deep_research  # noqa: F401
import tools.research.search_web  # noqa: F401
import tools.research.url_context  # noqa: F401
import tools.slack.slack_tools  # noqa: F401
import tools.youtube.youtube_tools  # noqa: F401

pytestmark = [pytest.mark.integration]

EVICTABLE_TOOL_NAMES: tuple[str, ...] = (
    "account_summary",
    "deep_research",
    "company_news",
    "get_account_activity_timeline",
    "get_contact_activity_timeline",
    "get_cached_result",
    "get_opportunity_activity_timeline",
    "get_slack_channel_history",
    "get_slack_thread_replies",
    "get_url_context",
    "get_youtube_transcript",
    "load_skill",
    "read_file",
    "read_conversation",
    "retrieval",
    "search_current_conversation",
    "search_past_conversations",
    "search_slack_messages",
    "search_web",
)

NON_EVICTABLE_ACTION_TOOL_NAMES: tuple[str, ...] = (
    "make_call",
    "manage_email",
    "post_meeting_notes_to_slack",
    "send_email",
    "send_slack_dm",
    "send_slack_message",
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


def _conversation_tokens(messages: list[dict]) -> int:
    snapshot = build_context_usage_snapshot(model="test-model", messages=messages, tools=[])
    categories = {category["id"]: category for category in snapshot["detail"]["categories"]}
    return categories["conversation"]["tokens"]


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


@pytest.mark.parametrize("tool_name", NON_EVICTABLE_ACTION_TOOL_NAMES)
def test_action_tools_remain_non_evictable(tool_name):
    registered = tool_registry.get_tool(tool_name)
    assert registered is not None, f"{tool_name} not registered"
    assert registered.evictable is False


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


def test_slack_channel_history_payload_is_stubbed_after_one_user_turn():
    call_id = "call_slack_history_1"
    history = [
        _user("load the channel history"),
        _assistant_with_tool_call("get_slack_channel_history", call_id=call_id),
        _tool_message("get_slack_channel_history", tool_call_id=call_id),
        _user("now summarize it"),
    ]

    evict_stale_tool_results(history, conversation_id="conv-slack-history")

    _assert_stub(history[2]["content"], tool_name="get_slack_channel_history", call_id=call_id)


def test_context_usage_snapshot_drops_stubbed_large_tool_payloads(monkeypatch):
    monkeypatch.setattr("framework.context_usage._count_tokens", lambda _model, text: len(text))
    monkeypatch.setattr("framework.context_usage._model_context_window", lambda _model: 200_000)

    tool_names = ("get_slack_channel_history", "get_account_activity_timeline", "get_youtube_transcript")
    history = [_user("gather everything")]
    for index, tool_name in enumerate(tool_names, start=1):
        call_id = f"call_large_{index}"
        history.extend(
            [
                _assistant_with_tool_call(tool_name, call_id=call_id),
                _tool_message(tool_name, tool_call_id=call_id),
            ]
        )
    history.append(_user("what matters?"))
    before_messages = [dict(message) for message in history]

    evict_stale_tool_results(history, conversation_id="conv-size-check")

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
async def test_pre_llm_eviction_stubs_stale_tool_payload_but_preserves_audit(_isolated_history_cache):
    from tools.internal.cached_result import get_cached_result

    db = await get_database()
    base_ts = utc_now_naive()
    full_output = {
        "conversation_id": "C123",
        "messages": [{"ts": str(index), "user": "U123", "text": "x" * 300} for index in range(8)],
    }
    conv = await ConversationService.create_conversation(
        title="hydration retention integration",
    )
    conversation_id = conv.id

    try:
        parts = [
            ConversationPartData(
                id="p_u1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="please load Slack channel history",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id="call_slack_history_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="get_slack_channel_history",
                input_data={"channel_id": "C123"},
                status="running",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_tr1_resp",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id="call_slack_history_1",
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="get_slack_channel_history",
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
                content="loaded Slack channel history",
                started_at=base_ts,
            ),
            ConversationPartData(
                id="p_u2",
                conversation_id=conversation_id,
                part_type="user",
                seq=5,
                content="summarize that channel history",
                started_at=base_ts,
            ),
        ]
        for part in parts:
            await db.create_conversation_part(part)

        history = await history_rebuilder.rebuild(conversation_id)
        evict_stale_tool_results(history, conversation_id=conversation_id)

        tool_messages = [
            m
            for m in history
            if m.get("role") in (MessageRole.TOOL, "tool") and m.get("name") == "get_slack_channel_history"
        ]
        assert len(tool_messages) == 1
        _assert_stub(
            tool_messages[0]["content"],
            tool_name="get_slack_channel_history",
            call_id="call_slack_history_1",
        )
        assert (
            await get_cached_result(
                "call_slack_history_1",
                runtime=build_tool_runtime_context(call_id="hydrate-retained", conversation_id=conversation_id),
            )
            == full_output
        )

        active_parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
        response_parts = [
            p for p in active_parts if p.part_type == "tool_response" and p.tool_name == "get_slack_channel_history"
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
    db = await get_database()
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
        evict_stale_tool_results(history, conversation_id=conversation_id)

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
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
async def test_rebuild_cache_snapshot_is_not_polluted_by_eviction(_isolated_history_cache):
    db = await get_database()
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
        ]
        for part in parts:
            await db.create_conversation_part(part)

        first_history = await history_rebuilder.rebuild(conversation_id)
        evict_stale_tool_results(first_history, conversation_id=conversation_id)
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
        evict_stale_tool_results(second_history, conversation_id=conversation_id)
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
        _user("next request"),
    ]

    set_current_tenant(tenant_id)
    try:
        evict_stale_tool_results(history, conversation_id="conv-api-tool")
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
        evict_stale_tool_results(history, conversation_id="conv-api-tool")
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
        evict_stale_tool_results(history, conversation_id="conv-cross-tenant")
    finally:
        set_current_tenant(None)
        tool_registry._tenant_states.pop(tenant_a, None)

    assert history[2]["content"] == original_content
