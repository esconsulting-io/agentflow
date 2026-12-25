"""Integration contract for the conversation readers executed through ``Tool.run``.

``read_conversation``, ``search_current_conversation`` and ``search_past_conversations`` run against a real,
freshly provisioned, migrated and bootstrapped tenant database. Conversations have actual owner grants; pre-existing
transcript rows are typed ORM business history, not evidence of live writer authority. Nothing in-house is patched.
Every case asserts the model-facing string or the typed error envelope the tool emits.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
import re
from typing import Any
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import event, text

from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.conversation_records import RECALL_RECORDS_PREFACE, format_conversation_recall
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution_contract import SYSTEM_CHAT_ORIGIN_TYPE
from agentflow_core.first_party.builtins.read_conversation import read_conversation
from agentflow_core.first_party.builtins.search_current_conversation import search_current_conversation
from agentflow_core.first_party.builtins.search_past_conversations import search_past_conversations
from agentflow_core.memory.auto_recall import auto_recall_conversations
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.executable import Event, EventType
from agentflow_core.models.settings_patch import SettingsPatch
from agentflow_core.settings.settings_service import SettingsService
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.session_database import clone_migrated_tenant

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]

_TENANT_PREFIX = "processing-test-conversation-tools-"
_USER = canonical_test_user_id("conversation-tools-integration")
_OTHER_USER = canonical_test_user_id("conversation-tools-integration-other")
_T0 = datetime(2026, 8, 31, 23, 50, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Tenant:
    name: str
    agent: str
    other_agent: str


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def conversation_tools_tenant() -> AsyncIterator[Tenant]:
    """Provision, migrate, and bootstrap one disposable tenant database."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("conversation tool integration tests require DATABASE_URL for a disposable tenant database")
    clear_context()
    provisioner = TenantProvisioner()
    name = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    await clone_migrated_tenant(name)
    try:
        async with tenant_context(name):
            db = await get_database()
            await bootstrap_tenant(db)
            main_agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
            research_agent = await AgentDefinitionStore(db).get_agent_by_name("ResearchAgent")
        assert main_agent is not None and research_agent is not None
        yield Tenant(name, main_agent.id, research_agent.id)
    finally:
        entry = _tenant_database_registry.detach_for_testing(name)
        if entry is not None:
            await entry.close()
        await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


async def _conversation(env: Tenant, title: str, *, owner: str = _USER, agent: str | None = None) -> str:
    async with tenant_context(env.name):
        conversation = await ConversationService.create_conversation(
            owner_user_id=owner, agent_id=agent or env.agent, title=title
        )
    return conversation.id


async def _header(env: Tenant, conversation_id: str, title: str) -> str:
    async with tenant_context(env.name):
        conversation = await ConversationService.get_conversation(conversation_id)
    assert conversation is not None
    return (
        f'[Conversation] id="{conversation_id}" title="{title}" '
        f'created_at="{conversation.created_at.isoformat()}" updated_at="{conversation.updated_at.isoformat()}"'
    )


async def _part(env: Tenant, conversation_id: str, seq: int, part_type: str, **fields: Any) -> None:
    async with tenant_context(env.name):
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=f"part_{uuid.uuid4().hex[:16]}",
                conversation_id=conversation_id,
                part_type=part_type,
                seq=seq,
                status=fields.pop("status", "completed"),
                started_at=_T0 + timedelta(minutes=seq),
                **fields,
            )
        )


async def _user(env: Tenant, conversation_id: str, seq: int, content: str, **fields: Any) -> None:
    await _part(env, conversation_id, seq, "user", content=content, status=None, **fields)


async def _assistant(env: Tenant, conversation_id: str, seq: int, content: str, **fields: Any) -> None:
    await _part(env, conversation_id, seq, AGENT_TEXT_PART_TYPE, content=content, call_id="root_1", **fields)


async def _tool_pair(
    env: Tenant,
    conversation_id: str,
    seq: int,
    tool_name: str,
    arguments: dict[str, Any],
    output: dict[str, Any],
    *,
    parent: str = "root_1",
    request_type: str = "tool_request",
    response_type: str = "tool_response",
) -> None:
    common = {
        "call_id": f"call_{uuid.uuid4().hex[:12]}",
        "parent_call_id": parent,
        "root_call_id": "root_1",
        "tool_name": tool_name,
    }
    await _part(env, conversation_id, seq, request_type, input_data=arguments, **common)
    await _part(env, conversation_id, seq + 1, response_type, output_data=output, **common)


async def _run(
    tool: Any,
    arguments: dict[str, Any],
    env: Tenant,
    *,
    conversation_id: str = "conv_current_turn",
    user: str = _USER,
    agent: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    memory_enabled: bool = True,
    chat_search_enabled: bool = True,
) -> list[Event]:
    async with tenant_context(env.name):
        runtime = build_tool_runtime_context(
            call_id=f"call_{uuid.uuid4().hex[:12]}",
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            conversation_id=conversation_id,
            tenant_id=env.name,
            user_id=user,
            agent_id=agent or env.agent,
            request_context=RuntimeContext(memory_enabled=memory_enabled, chat_search_enabled=chat_search_enabled),
        )
        return [event async for event in tool.get().run(arguments, runtime=runtime)]


def _result(events: list[Event]) -> str:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    ends = [event.content for event in events if event.type == EventType.END]
    assert len(ends) == 1
    return ends[0]["result"]


def _error(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    return errors[0]


def _user_id(label: str) -> str:
    """A user of its own per test, so past-conversation search sees only that test's seed."""
    return canonical_test_user_id(f"conversation-tools-{label}-{uuid.uuid4().hex[:8]}")


async def _set_memory(env: Tenant, user: str, *, enabled: bool) -> None:
    async with tenant_context(env.name):
        await SettingsService().update_settings(
            user, SettingsPatch.model_validate({"capabilities": {"memoryEnabled": enabled}})
        )


class _StatementCounter:
    """Count SQL statements on the tenant engine while active."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine.sync_engine
        self.count = 0

    def _on_execute(self, *_args: Any) -> None:
        self.count += 1

    def __enter__(self) -> _StatementCounter:
        event.listen(self.engine, "before_cursor_execute", self._on_execute)
        return self

    def __exit__(self, *_exc: Any) -> None:
        event.remove(self.engine, "before_cursor_execute", self._on_execute)


_PREFACE = RECALL_RECORDS_PREFACE


def _filler(seq: int) -> str:
    return f"Routine fleet logistics note {seq}."


async def _seed_conversation(env: Tenant, user: str, title: str, special: dict[int, tuple[str, str]], size: int) -> str:
    """Seed ``size`` alternating user/assistant records; ``special`` overrides seqs with (role, text)."""
    conversation_id = await _conversation(env, title, owner=user)
    for seq in range(size):
        role, text = special.get(seq, ("user" if seq % 2 == 0 else "assistant", _filler(seq)))
        if role == "user":
            await _user(env, conversation_id, seq, text)
        else:
            await _assistant(env, conversation_id, seq, text)
    return conversation_id


def _user_line(seq: int, text: str, *tags: str) -> str:
    moment = (_T0 + timedelta(minutes=seq)).strftime("%Y-%m-%dT%H:%MZ")
    return "[" + " | ".join((f"seq:{seq}", "User", moment, *tags)) + f"] {text}"


def _assistant_line(seq: int, text: str, *tags: str) -> str:
    return "[" + " | ".join((f"seq:{seq}", "Assistant", *tags)) + f"] {text}"


def _filler_line(seq: int) -> str:
    return _user_line(seq, _filler(seq)) if seq % 2 == 0 else _assistant_line(seq, _filler(seq))


async def _search_current(env: Tenant, query: str, conversation_id: str, user: str, **runtime: Any) -> list[Event]:
    return await _run(
        search_current_conversation, {"query": query}, env, user=user, conversation_id=conversation_id, **runtime
    )


# --------------------------------------------------------------------------- read_conversation


async def test_read_conversation_pages_whole_records_with_exact_markers(conversation_tools_tenant: Tenant) -> None:
    """Fails when a page drifts from the canonical record lines or its [next_seq] cursor."""
    user = _user_id("read-page")
    conversation_id = await _conversation(conversation_tools_tenant, "Kestrel spares", owner=user)
    draft = "Draft: " + " ".join(f"clause-{n}" for n in range(100))
    await _user(conversation_tools_tenant, conversation_id, 0, "List the Kestrel spare parts we stock.")
    await _tool_pair(
        conversation_tools_tenant,
        conversation_id,
        1,
        "search_web",
        {"query": "Kestrel spares", "limit": 3},
        {"type": "search_web_result", "query": "Kestrel spares", "sources": [], "content_trust": "untrusted_web"},
    )
    await _assistant(conversation_tools_tenant, conversation_id, 3, draft)
    await _user(conversation_tools_tenant, conversation_id, 4, "Thanks.")

    first = _result(
        await _run(
            read_conversation,
            {"target_conversation_id": conversation_id, "limit": 3},
            conversation_tools_tenant,
            user=user,
        )
    )
    rest = _result(
        await _run(
            read_conversation,
            {"target_conversation_id": conversation_id, "from_seq": 3},
            conversation_tools_tenant,
            user=user,
        )
    )

    assert len(draft) == 996
    assert first == (
        f"{_PREFACE}\n\n"
        "[seq:0 | User | 2026-08-31T23:50Z] List the Kestrel spare parts we stock.\n"
        '[seq:1 | Tool:search_web] args={"limit": 3, "query": "Kestrel spares"}\n'
        "[seq:2 | ToolResult:search_web | untrusted_web] "
        '{"content_trust": "untrusted_web", "query": "Kestrel spares", "sources": [], "type": "search_web_result"}\n'
        "[next_seq: 3]"
    )
    assert rest == "\n".join(
        [_PREFACE, "", f"[seq:3 | Assistant] {draft}", _user_line(4, "Thanks."), "[end_of_conversation]"]
    )


async def test_read_conversation_omits_the_source_conversations_citation_handles(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when a copied search result keeps a handle that names a different source in the reading conversation."""
    user = _user_id("read-citations")
    conversation_id = await _conversation(conversation_tools_tenant, "Pump research", owner=user)
    kb_citation = {"type": "kb", "id": "chunk-1", "chunk_index": 4}
    neighbor_citation = {"type": "kb", "id": "chunk-2", "chunk_index": 5}
    web_citation = {"type": "web", "url": "https://pumps.test/spec", "title": "Pump spec"}
    await _tool_pair(
        conversation_tools_tenant,
        conversation_id,
        0,
        "retrieval",
        {"query": "pump"},
        {
            "results": [
                {
                    "chunk": {
                        "cite": "c1",
                        "citation": kb_citation,
                        "context_chunks": [{"cite": "c2", "citation": neighbor_citation}],
                    }
                }
            ]
        },
    )
    await _tool_pair(
        conversation_tools_tenant,
        conversation_id,
        2,
        "search_web",
        {"query": "pump"},
        {
            "type": "search_web_result",
            "sources": [{"cite": "c3", "citation": web_citation, "note": {"cite": "c9"}}],
            "content_trust": "untrusted_web",
        },
    )

    page = _result(
        await _run(read_conversation, {"target_conversation_id": conversation_id}, conversation_tools_tenant, user=user)
    )

    retrieval = {"results": [{"chunk": {"citation": kb_citation, "context_chunks": [{"citation": neighbor_citation}]}}]}
    web = {
        "content_trust": "untrusted_web",
        "sources": [{"citation": web_citation, "note": {"cite": "c9"}}],
        "type": "search_web_result",
    }
    assert page == "\n".join(
        [
            _PREFACE,
            "",
            '[seq:0 | Tool:retrieval] args={"query": "pump"}',
            f"[seq:1 | ToolResult:retrieval] {json.dumps(retrieval, sort_keys=True)}",
            '[seq:2 | Tool:search_web] args={"query": "pump"}',
            f"[seq:3 | ToolResult:search_web | untrusted_web] {json.dumps(web, sort_keys=True)}",
            "[end_of_conversation]",
        ]
    )


async def test_read_conversation_reaches_every_character_of_an_oversized_record(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when a record longer than a page loses, repeats, or straddles characters across part_offset pages."""
    user = _user_id("read-offset")
    conversation_id = await _conversation(conversation_tools_tenant, "Long draft", owner=user)
    big = "".join(f"<{n:05d}>" for n in range(2_143))[:15_000]
    medium = "m" * 8_000
    await _user(conversation_tools_tenant, conversation_id, 0, "Write the long draft.")
    await _assistant(conversation_tools_tenant, conversation_id, 1, medium)
    await _assistant(conversation_tools_tenant, conversation_id, 2, big)

    pages: list[str] = []
    arguments: dict[str, Any] = {"target_conversation_id": conversation_id}
    while True:
        page = _result(await _run(read_conversation, arguments, conversation_tools_tenant, user=user))
        pages.append(page)
        marker = page.rsplit("\n", 1)[-1]
        if marker == "[end_of_conversation]":
            break
        cursor = re.fullmatch(r"\[next_seq: (\d+)(?:, part_offset: (\d+))?\]", marker)
        assert cursor is not None, marker
        arguments = {"target_conversation_id": conversation_id, "from_seq": int(cursor[1])}
        if cursor[2]:
            arguments["part_offset"] = int(cursor[2])

    assert len(pages) == 3
    assert pages[0].rsplit("\n", 1)[-1] == "[next_seq: 2]"
    assert re.fullmatch(r"\[next_seq: 2, part_offset: \d+\]", pages[1].rsplit("\n", 1)[-1])
    assert pages[0].endswith(f"[seq:1 | Assistant] {medium}\n[next_seq: 2]")
    slices = []
    for page in pages[1:]:
        body = page.split("\n\n", 1)[1].rsplit("\n", 1)[0]
        head, text = body.split("] ", 1)
        assert head.startswith("[seq:2 | Assistant | chars ")
        slices.append(text)
        assert len(page) <= 12_000 + len("\n[next_seq: 2, part_offset: 99999]")
    assert "".join(slices) == big


async def test_read_conversation_reads_only_the_root_thread(conversation_tools_tenant: Tenant) -> None:
    """Fails when nested sub-agent internals interleave with the root conversation."""
    user = _user_id("read-root")
    conversation_id = await _conversation(conversation_tools_tenant, "Delegated research", owner=user)
    await _user(conversation_tools_tenant, conversation_id, 0, "Research Acme.")
    await _part(
        conversation_tools_tenant,
        conversation_id,
        1,
        "sub_agent_request",
        call_id="sub_1",
        parent_call_id="root_1",
        root_call_id="root_1",
        tool_name="ResearchAgent",
        input_data={"task": "Acme"},
    )
    await _tool_pair(
        conversation_tools_tenant,
        conversation_id,
        2,
        "search_web",
        {"query": "Acme"},
        {"answer": "inner"},
        parent="sub_1",
    )
    await _part(
        conversation_tools_tenant,
        conversation_id,
        4,
        "sub_agent_response",
        call_id="sub_1",
        parent_call_id="root_1",
        root_call_id="root_1",
        tool_name="ResearchAgent",
        output_data={"finding": "Acme renews in May"},
    )

    page = _result(
        await _run(read_conversation, {"target_conversation_id": conversation_id}, conversation_tools_tenant, user=user)
    )

    assert page == (
        f"{_PREFACE}\n\n"
        "[seq:0 | User | 2026-08-31T23:50Z] Research Acme.\n"
        '[seq:1 | Tool:ResearchAgent] args={"task": "Acme"}\n'
        '[seq:4 | ToolResult:ResearchAgent] {"finding": "Acme renews in May"}\n'
        "[end_of_conversation]"
    )


async def test_read_conversation_hides_existence_of_conversations_it_may_not_read(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when another agent's, another user's, or an unknown id gets a different or untyped error."""
    user = _user_id("read-scope")
    own = await _conversation(conversation_tools_tenant, "Own", owner=user)
    other_agent = await _conversation(
        conversation_tools_tenant, "Other agent", owner=user, agent=conversation_tools_tenant.other_agent
    )
    other_user = await _conversation(conversation_tools_tenant, "Other user", owner=_user_id("read-scope-foreign"))
    for conversation_id in (own, other_agent, other_user):
        await _user(conversation_tools_tenant, conversation_id, 0, "Acme renewal")

    assert _result(
        await _run(read_conversation, {"target_conversation_id": own}, conversation_tools_tenant, user=user)
    ).endswith("[end_of_conversation]")
    errors = [
        _error(await _run(read_conversation, {"target_conversation_id": target}, conversation_tools_tenant, user=user))
        for target in (other_agent, other_user, f"conv_{uuid.uuid4().hex[:12]}")
    ]
    assert {(error["error_type"], error["retryable"], error["error_message"]) for error in errors} == {
        (
            "CONVERSATION_NOT_FOUND",
            False,
            "Conversation not found. Use an id from a [Conversation] header returned by search_past_conversations "
            "or search_current_conversation.",
        )
    }


@pytest.mark.parametrize(
    ("arguments", "error_type"),
    [
        ({"limit": 500}, "ToolValidationError"),
        ({"from_seq": -1}, "ToolValidationError"),
        ({"part_offset": -1, "from_seq": 0}, "ToolValidationError"),
        ({"part_offset": 10}, "VALIDATION_ERROR"),
        ({"part_offset": 10_000, "from_seq": 0}, "VALIDATION_ERROR"),
    ],
)
async def test_read_conversation_rejects_out_of_contract_arguments(
    conversation_tools_tenant: Tenant, arguments: dict[str, Any], error_type: str
) -> None:
    """Fails when an out-of-range page argument is accepted or reported with the wrong type."""
    user = _user_id("read-args")
    conversation_id = await _conversation(conversation_tools_tenant, "Args", owner=user)
    await _user(conversation_tools_tenant, conversation_id, 0, "short")

    error = _error(
        await _run(
            read_conversation,
            {"target_conversation_id": conversation_id, **arguments},
            conversation_tools_tenant,
            user=user,
        )
    )

    assert (error["error_type"], error["retryable"]) == (error_type, False)


async def test_read_conversation_rejects_a_padded_id_in_the_schema(conversation_tools_tenant: Tenant) -> None:
    """Fails when a whitespace-padded id reaches the database instead of failing schema validation."""
    error = _error(await _run(read_conversation, {"target_conversation_id": " conv_x "}, conversation_tools_tenant))

    assert (error["error_type"], error["error_info"]["details"]["validation_errors"][0]["field"]) == (
        "ToolValidationError",
        "target_conversation_id",
    )


async def test_read_conversation_honours_chat_search_consent_for_past_conversations_only(
    conversation_tools_tenant: Tenant,
) -> None:
    """The run's history opt-out overrides stored consent without blocking its current conversation."""
    user = _user_id("read-memory")
    past = await _conversation(conversation_tools_tenant, "Past", owner=user)
    current = await _conversation(conversation_tools_tenant, "Current", owner=user)
    await _user(conversation_tools_tenant, past, 0, "past turn")
    await _user(conversation_tools_tenant, current, 0, "current turn")
    await _set_memory(conversation_tools_tenant, user, enabled=True)

    error = _error(
        await _run(
            read_conversation,
            {"target_conversation_id": past},
            conversation_tools_tenant,
            user=user,
            conversation_id=current,
            memory_enabled=False,
            chat_search_enabled=False,
        )
    )
    current_page = _result(
        await _run(
            read_conversation,
            {"target_conversation_id": current},
            conversation_tools_tenant,
            user=user,
            conversation_id=current,
            memory_enabled=False,
            chat_search_enabled=False,
        )
    )

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "CHAT_SEARCH_DISABLED",
        False,
        "Past-chat search is off, so past conversations cannot be read. The current conversation is still readable.",
    )
    assert current_page.endswith("[seq:0 | User | 2026-08-31T23:50Z] current turn\n[end_of_conversation]")


# --------------------------------------------------------------------------- search_current_conversation


async def test_search_current_conversation_returns_merged_match_windows_in_rank_order(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when windows grow past ±2 records, overlapping windows are not merged, or groups lose rank order."""
    user = _user_id("current-windows")
    conversation_id = await _seed_conversation(
        conversation_tools_tenant,
        user,
        "Fleet planning",
        {
            6: ("user", "The Kestrel warranty is 37 months."),
            8: ("user", "The warranty clock starts at delivery."),
            30: ("user", "Kestrel spare parts arrive Tuesday."),
        },
        40,
    )

    body = _result(await _search_current(conversation_tools_tenant, "Kestrel warranty", conversation_id, user))

    assert body == "\n".join(
        [
            _PREFACE,
            "",
            await _header(conversation_tools_tenant, conversation_id, "Fleet planning"),
            _filler_line(4),
            _filler_line(5),
            _user_line(6, "The Kestrel warranty is 37 months.", "match"),
            _filler_line(7),
            _user_line(8, "The warranty clock starts at delivery.", "match"),
            _filler_line(9),
            _filler_line(10),
            "",
            "---",
            "",
            _filler_line(28),
            _filler_line(29),
            _user_line(30, "Kestrel spare parts arrive Tuesday.", "match"),
            _filler_line(31),
            _filler_line(32),
        ]
    )


async def test_search_current_conversation_matches_tool_args_and_keeps_tool_pairs(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when a hit inside tool args is missed or a window edge splits a tool call from its result."""
    user = _user_id("current-tools")
    conversation_id = await _conversation(conversation_tools_tenant, "Invoices", owner=user)
    await _user(conversation_tools_tenant, conversation_id, 0, "Check overdue invoices.")
    await _assistant(conversation_tools_tenant, conversation_id, 1, "Searching now.")
    await _tool_pair(
        conversation_tools_tenant, conversation_id, 2, "search_web", {"query": "kumquat pricing"}, {"answer": "none"}
    )
    await _assistant(conversation_tools_tenant, conversation_id, 4, "No kumquat prices found.")
    await _user(conversation_tools_tenant, conversation_id, 5, "Looks fine to me.")
    await _user(conversation_tools_tenant, conversation_id, 6, "Thanks for checking.")

    by_args = _result(await _search_current(conversation_tools_tenant, "kumquat pricing", conversation_id, user))
    by_text = _result(await _search_current(conversation_tools_tenant, "overdue", conversation_id, user))
    after_result = _result(await _search_current(conversation_tools_tenant, "fine", conversation_id, user))

    tool_lines = [
        '[seq:2 | Tool:search_web] args={"query": "kumquat pricing"}',
        '[seq:3 | ToolResult:search_web] {"answer": "none"}',
    ]
    header = await _header(conversation_tools_tenant, conversation_id, "Invoices")
    assert by_args == "\n".join(
        [
            _PREFACE,
            "",
            header,
            _user_line(0, "Check overdue invoices."),
            _assistant_line(1, "Searching now."),
            '[seq:2 | Tool:search_web | match] args={"query": "kumquat pricing"}',
            tool_lines[1],
            _assistant_line(4, "No kumquat prices found.", "match"),
            _user_line(5, "Looks fine to me."),
            _user_line(6, "Thanks for checking."),
        ]
    )
    assert after_result == "\n".join(
        [
            _PREFACE,
            "",
            header,
            *tool_lines,
            _assistant_line(4, "No kumquat prices found."),
            _user_line(5, "Looks fine to me.", "match"),
            _user_line(6, "Thanks for checking."),
        ]
    )
    assert by_text == "\n".join(
        [
            _PREFACE,
            "",
            header,
            _user_line(0, "Check overdue invoices.", "match"),
            _assistant_line(1, "Searching now."),
            *tool_lines,
        ]
    )


async def test_search_current_conversation_shows_the_match_inside_a_long_record(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when the anchor of a long record omits the matched words or the way to read the whole record."""
    user = _user_id("current-long")
    conversation_id = await _conversation(conversation_tools_tenant, "Contract draft", owner=user)
    long_draft = " ".join(["Standard boilerplate clause text."] * 200) + " The Kestrel warranty runs 37 months. "
    long_draft += " ".join(["Closing boilerplate clause text."] * 30)
    await _user(conversation_tools_tenant, conversation_id, 0, "Draft the contract.")
    await _assistant(conversation_tools_tenant, conversation_id, 1, long_draft.strip())

    body = _result(await _search_current(conversation_tools_tenant, "Kestrel warranty", conversation_id, user))

    anchor = body.split("\n")[4]
    assert anchor.startswith("[seq:1 | Assistant | match] ")
    assert "«Kestrel» «warranty» runs 37 months" in anchor
    assert anchor.endswith(f"[record: {len(long_draft.strip()):,} chars; read_conversation from_seq=1]")
    assert len(anchor) < 1_000


async def test_search_current_conversation_scopes_a_sub_agent_to_its_own_thread(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when a sub-agent sees the parent thread's records, or the root agent misses delegated results."""
    user = _user_id("current-subagent")
    conversation_id = await _conversation(conversation_tools_tenant, "Delegation", owner=user)
    await _user(conversation_tools_tenant, conversation_id, 0, "Look up the zephyr renewal.")
    await _tool_pair(
        conversation_tools_tenant,
        conversation_id,
        10,
        "renewal_lookup",
        {"q": "zephyr"},
        {"marker": "zephyr-tool-result"},
    )
    await _part(
        conversation_tools_tenant,
        conversation_id,
        12,
        "sub_agent_response",
        call_id="sub_call_inner",
        parent_call_id="sub_agent_call_1",
        root_call_id="root_1",
        tool_name="ResearchAgent",
        output_data={"finding": "quasar-sub-agent-result zephyr"},
    )

    root_view = _result(
        await _search_current(
            conversation_tools_tenant, "zephyr", conversation_id, user, parent_call_id="root_2", root_call_id="root_2"
        )
    )
    sub_view = _result(
        await _search_current(
            conversation_tools_tenant,
            "zephyr",
            conversation_id,
            user,
            agent=conversation_tools_tenant.other_agent,
            parent_call_id="sub_agent_call_1",
            root_call_id="root_1",
        )
    )

    assert "zephyr-tool-result" in root_view and "quasar-sub-agent-result" in root_view
    assert sub_view == "\n".join(
        [
            _PREFACE,
            "",
            await _header(conversation_tools_tenant, conversation_id, "Delegation"),
            '[seq:12 | ToolResult:ResearchAgent | match] {"finding": "quasar-sub-agent-result zephyr"}',
        ]
    )


async def test_search_current_conversation_never_shows_hidden_records(conversation_tools_tenant: Tenant) -> None:
    """Fails when hidden, UI-hidden or injected records appear as match or window context."""
    user = _user_id("current-hidden")
    conversation_id = await _conversation(conversation_tools_tenant, "Hidden", owner=user)
    await _user(conversation_tools_tenant, conversation_id, 0, "When does Acme renewal close?")
    for seq, flag in enumerate(("ui_hidden", "hidden", "injected"), start=1):
        await _user(
            conversation_tools_tenant,
            conversation_id,
            seq,
            f"Private Acme renewal record for {flag}",
            extra_metadata={flag: True},
        )
    await _assistant(conversation_tools_tenant, conversation_id, 4, "It closes in May.")

    body = _result(await _search_current(conversation_tools_tenant, "Acme renewal", conversation_id, user))

    assert body == "\n".join(
        [
            _PREFACE,
            "",
            await _header(conversation_tools_tenant, conversation_id, "Hidden"),
            _user_line(0, "When does Acme renewal close?", "match"),
            _assistant_line(4, "It closes in May."),
        ]
    )


async def test_search_current_conversation_reports_left_out_groups(conversation_tools_tenant: Tenant) -> None:
    """Fails when groups beyond the 6,000-char budget are dropped silently or cut mid-line."""
    user = _user_id("current-budget")
    anchors = (2, 12, 22, 32, 42)
    special = {
        seq: ("user" if seq % 2 == 0 else "assistant", f"Long context record {seq}. {'y' * 640}")
        for anchor in anchors
        for seq in range(anchor - 2, anchor + 3)
    }
    special.update({seq: ("user", f"Nimbus checkpoint {seq}. {'x' * 640}") for seq in anchors})
    conversation_id = await _seed_conversation(conversation_tools_tenant, user, "Budget", special, 46)

    body = _result(await _search_current(conversation_tools_tenant, "Nimbus checkpoint", conversation_id, user))

    lines = body.split("\n")
    assert "\n---\n" not in body
    assert [line.split(" | ", 1)[0] for line in lines[3:-1]] == [f"[seq:{seq}" for seq in range(0, 5)]
    assert lines[-1] == (
        "[omitted: 4 more matching groups; narrow the query or call "
        f'read_conversation(target_conversation_id="{conversation_id}", from_seq=12)]'
    )
    assert len(body) <= 6_000


async def test_search_current_conversation_loads_windows_in_constant_statements(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when the window load issues one query per match instead of one for all matches."""
    user = _user_id("current-statements")
    special = {seq: ("user", f"Orion milestone {seq}.") for seq in (2, 12, 22, 32, 42)}
    five = await _seed_conversation(conversation_tools_tenant, user, "Five", special, 46)
    one = await _seed_conversation(conversation_tools_tenant, user, "One", {2: ("user", "Orion milestone 2.")}, 46)
    async with tenant_context(conversation_tools_tenant.name):
        db = await get_database()

    with _StatementCounter(db.engine) as five_matches:
        five_body = _result(await _search_current(conversation_tools_tenant, "Orion milestone", five, user))
    with _StatementCounter(db.engine) as one_match:
        one_body = _result(await _search_current(conversation_tools_tenant, "Orion milestone", one, user))

    assert five_body.count("| match]") == 5 and one_body.count("| match]") == 1
    assert five_matches.count == one_match.count


async def test_search_current_conversation_errors(conversation_tools_tenant: Tenant) -> None:
    """Fails when an unreadable runtime conversation reads as 'no match' or blank queries pass the schema."""
    user = _user_id("current-errors")
    foreign = await _conversation(conversation_tools_tenant, "Foreign", owner=_user_id("current-errors-foreign"))
    await _user(conversation_tools_tenant, foreign, 0, "Foreign renewal secret")
    own = await _conversation(conversation_tools_tenant, "Own", owner=user)
    await _user(conversation_tools_tenant, own, 0, "Nothing relevant here.")

    foreign_error = _error(await _search_current(conversation_tools_tenant, "renewal secret", foreign, user))
    no_match = _result(await _search_current(conversation_tools_tenant, "renewal secret", own, user))
    blank_errors = [_error(await _search_current(conversation_tools_tenant, query, own, user)) for query in ("", "   ")]

    assert (foreign_error["error_type"], foreign_error["retryable"], foreign_error["error_message"]) == (
        "CONVERSATION_NOT_FOUND",
        False,
        "Conversation not found.",
    )
    assert no_match == (
        "No matching records in the current conversation. Earlier conversations are not searched here; "
        "use search_past_conversations for them."
    )
    assert [
        (error["error_type"], error["error_info"]["details"]["validation_errors"][0]["field"]) for error in blank_errors
    ] == [("ToolValidationError", "query")] * 2


# --------------------------------------------------------------------------- search_past_conversations


async def _search_past(env: Tenant, arguments: dict[str, Any], user: str, **runtime: Any) -> list[Event]:
    return await _run(search_past_conversations, arguments, env, user=user, **runtime)


async def _acme_conversation(env: Tenant, user: str, *, agent: str | None = None, title: str = "Acme renewal") -> str:
    conversation_id = await _conversation(env, title, owner=user, agent=agent)
    await _user(env, conversation_id, 0, "What discount did Acme get?")
    await _assistant(env, conversation_id, 1, "Acme renewal pricing: 8% discount for a two-year term.")
    await _user(env, conversation_id, 2, "Thanks.")
    return conversation_id


async def _acme_section(env: Tenant, conversation_id: str, title: str = "Acme renewal") -> str:
    return "\n".join(
        [
            await _header(env, conversation_id, title),
            _user_line(0, "What discount did Acme get?"),
            _assistant_line(1, "Acme renewal pricing: 8% discount for a two-year term.", "match"),
            _user_line(2, "Thanks."),
        ]
    )


async def test_search_past_conversations_returns_the_scoped_section(conversation_tools_tenant: Tenant) -> None:
    """Fails when the section drifts from the canonical shape or another agent's or user's conversation leaks."""
    user = _user_id("past-scope")
    own = await _acme_conversation(conversation_tools_tenant, user)
    await _acme_conversation(conversation_tools_tenant, user, agent=conversation_tools_tenant.other_agent)
    await _acme_conversation(conversation_tools_tenant, _user_id("past-scope-foreign"))

    body = _result(await _search_past(conversation_tools_tenant, {"query": "Acme renewal pricing"}, user))

    assert body == f"{_PREFACE}\n\n{await _acme_section(conversation_tools_tenant, own)}"


async def test_search_past_conversations_ranks_all_term_matches_first_and_signals_more(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when a single-term match outranks an all-terms match or unrendered matches go unsignalled."""
    user = _user_id("past-rank")
    # Repeating two of the three terms out-scores one mention of all three on ts_rank alone.
    for index in range(3):
        conversation_id = await _conversation(conversation_tools_tenant, f"Orchard {index}", owner=user)
        await _user(conversation_tools_tenant, conversation_id, 0, " ".join(["Acme orchard"] * 50))
    all_terms = await _conversation(conversation_tools_tenant, "Kumquat", owner=user)
    await _user(conversation_tools_tenant, all_terms, 0, "Acme orchard kumquat order placed.")

    body = _result(await _search_past(conversation_tools_tenant, {"query": "acme kumquat orchard"}, user))

    sections = body.split("\n\n---\n\n")
    assert len(sections) == 3
    assert f'id="{all_terms}"' in sections[0]
    assert body.endswith("\n[more_matches_omitted: narrow the query or add start_datetime/end_datetime]")


async def test_search_past_conversations_date_window_and_current_exclusion(conversation_tools_tenant: Tenant) -> None:
    """Fails when the date window mis-filters or the current conversation is searched."""
    user = _user_id("past-window")
    past = await _acme_conversation(conversation_tools_tenant, user)
    current = await _conversation(conversation_tools_tenant, "Current", owner=user)
    await _user(conversation_tools_tenant, current, 0, "Zephyrine codename only here.")
    empty = (
        "No matching past conversations. The current conversation is not searched here; "
        "use search_current_conversation for it."
    )

    inside = _result(
        await _search_past(
            conversation_tools_tenant, {"query": "Acme renewal", "end_datetime": "2026-09-01T00:00:00Z"}, user
        )
    )
    outside = _result(
        await _search_past(
            conversation_tools_tenant, {"query": "Acme renewal", "start_datetime": "2026-09-01T00:00:00Z"}, user
        )
    )
    only_current = _result(
        await _search_past(conversation_tools_tenant, {"query": "Zephyrine"}, user, conversation_id=current)
    )

    assert inside == f"{_PREFACE}\n\n{await _acme_section(conversation_tools_tenant, past)}"
    assert (outside, only_current) == (empty, empty)


@pytest.mark.parametrize(
    ("arguments", "error_type"),
    [
        ({"query": "   "}, "ToolValidationError"),
        ({"query": "Acme", "start_datetime": "2026-09-01T00:00:00"}, "VALIDATION_ERROR"),
        (
            {"query": "Acme", "start_datetime": "2026-09-02T00:00:00Z", "end_datetime": "2026-09-01T00:00:00Z"},
            "VALIDATION_ERROR",
        ),
    ],
)
async def test_search_past_conversations_rejects_invalid_arguments(
    conversation_tools_tenant: Tenant, arguments: dict[str, Any], error_type: str
) -> None:
    """Fails when a blank query, naive datetime, or inverted window is accepted."""
    error = _error(await _search_past(conversation_tools_tenant, arguments, _user_id("past-args")))

    assert (error["error_type"], error["retryable"]) == (error_type, False)


async def test_search_past_conversations_refuses_when_the_runs_chat_search_is_off(
    conversation_tools_tenant: Tenant,
) -> None:
    """Stored saved-memory consent cannot override a run's past-chat opt-out."""
    user = _user_id("past-memory")
    await _acme_conversation(conversation_tools_tenant, user)
    await _set_memory(conversation_tools_tenant, user, enabled=True)

    error = _error(
        await _search_past(conversation_tools_tenant, {"query": "Acme renewal"}, user, chat_search_enabled=False)
    )

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "CHAT_SEARCH_DISABLED",
        False,
        "Past-chat search is off. The user can enable Search past chats in Memory settings.",
    )


async def test_search_past_conversations_fails_loudly_when_no_match_can_be_rebuilt(
    conversation_tools_tenant: Tenant,
) -> None:
    """Fails when matches whose history cannot be rebuilt come back as the 'no match' sentinel."""
    user = _user_id("past-corrupt")
    conversation_id = await _acme_conversation(conversation_tools_tenant, user)
    await _tool_pair(conversation_tools_tenant, conversation_id, 3, "search_web", {"query": "acme"}, {"answer": "8%"})
    async with tenant_context(conversation_tools_tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE conversation_parts SET input_data = '\"not an object\"'::jsonb "
                    "WHERE conversation_id = :conversation_id AND part_type = 'tool_request'"
                ),
                {"conversation_id": conversation_id},
            )
            await session.commit()

    error = _error(await _search_past(conversation_tools_tenant, {"query": "Acme renewal"}, user))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "CONVERSATION_RECALL_FAILED",
        True,
        "Matching past conversations were found but could not be reconstructed. Retry the search.",
    )


async def test_auto_recall_shares_scope_and_record_shape_with_the_tool(conversation_tools_tenant: Tenant) -> None:
    """Fails when per-turn auto-recall crosses agents or renders a different record shape than the tool."""
    user = _user_id("auto-recall")
    own = await _acme_conversation(conversation_tools_tenant, user)
    other = await _acme_conversation(conversation_tools_tenant, user, agent=conversation_tools_tenant.other_agent)
    policy = MemoryPolicy(conversation_auto_recall=True)

    async with tenant_context(conversation_tools_tenant.name):
        own_recall = await auto_recall_conversations(
            memory_policy=policy, user_id=user, agent_id=conversation_tools_tenant.agent, query="Acme renewal pricing"
        )
        other_recall = await auto_recall_conversations(
            memory_policy=policy,
            user_id=user,
            agent_id=conversation_tools_tenant.other_agent,
            query="Acme renewal pricing",
        )
        own_matches, other_matches = list(own_recall.matches), list(other_recall.matches)
        reminder = await format_conversation_recall(own_matches, max_total_chars=3_000, max_matches=1)

    assert [match.conversation.id for match in own_matches] == [own]
    assert [match.conversation.id for match in other_matches] == [other]
    assert reminder == f"{_PREFACE}\n\n{await _acme_section(conversation_tools_tenant, own)}"

    for seq in range(3, 10):
        await _user(conversation_tools_tenant, own, seq, f"Unrelated planning turn {seq}")
    await _user(conversation_tools_tenant, own, 10, "The final approver is Mira.")
    async with tenant_context(conversation_tools_tenant.name):
        excerpt = await format_conversation_recall(own_matches, max_total_chars=500, max_matches=1)
        system = await ConversationService.create_conversation(
            owner_user_id=user, agent_id=conversation_tools_tenant.agent, origin_type=SYSTEM_CHAT_ORIGIN_TYPE
        )
        await ConversationService.add_user_message_part(
            conversation_id=system.id, content="Acme renewal pricing", seq=0
        )
        excluded = await auto_recall_conversations(
            memory_policy=policy,
            user_id=user,
            agent_id=conversation_tools_tenant.agent,
            query="Acme renewal pricing",
            exclude_conversation_id=own,
        )
    assert excerpt is not None
    assert re.findall(r'\[Conversation\] id="([^"]+)"', excerpt) == [own]
    assert "The final approver is Mira." not in excerpt
    page = _result(await _run(read_conversation, {"target_conversation_id": own}, conversation_tools_tenant, user=user))
    assert "The final approver is Mira." in page and page.endswith("[end_of_conversation]")
    assert excluded.matches == ()


async def test_current_search_bounds_one_large_merged_window(conversation_tools_tenant: Tenant) -> None:
    """Dense matches must not turn one merged window into an unbounded tool result."""
    user = _user_id("dense-budget")
    special = {seq: ("user", f"Ordinary context {seq}. " + "x" * 640) for seq in range(21)}
    special.update({seq: ("user", f"Nimbus checkpoint {seq}. " + "x" * 640) for seq in (2, 6, 10, 14, 18)})
    conversation_id = await _seed_conversation(conversation_tools_tenant, user, "Dense" * 100, special, 21)

    body = _result(await _search_current(conversation_tools_tenant, "Nimbus checkpoint", conversation_id, user))

    assert len(body) <= 6_000
    assert f'[Conversation] id="{conversation_id}"' in body
    assert "Nimbus checkpoint" in body and "| match]" in body
    assert "[omitted:" in body and "read_conversation(" in body


async def test_current_search_drill_in_reads_only_the_delegated_thread(conversation_tools_tenant: Tenant) -> None:
    """The child must be able to read a search hit without gaining access to root records."""
    user = _user_id("delegated-drill")
    conversation_id = await _conversation(conversation_tools_tenant, "Root and delegate", owner=user)
    await _user(conversation_tools_tenant, conversation_id, 0, "Root private planning")
    await _part(
        conversation_tools_tenant,
        conversation_id,
        10,
        AGENT_TEXT_PART_TYPE,
        content="Nimbus delegated fact. " + "z" * 900,
        parent_call_id="delegate_1",
        root_call_id="root_1",
        call_id="delegate_1",
    )
    await _part(
        conversation_tools_tenant,
        conversation_id,
        11,
        AGENT_TEXT_PART_TYPE,
        content="Sibling private planning",
        parent_call_id="delegate_2",
        root_call_id="root_1",
        call_id="delegate_2",
    )
    runtime = {
        "conversation_id": conversation_id,
        "agent": conversation_tools_tenant.other_agent,
        "parent_call_id": "delegate_1",
        "root_call_id": "root_1",
    }
    body = _result(await _search_current(conversation_tools_tenant, "Nimbus delegated", user=user, **runtime))
    assert f'id="{conversation_id}"' in body and "read_conversation from_seq=10" in body

    page = _result(
        await _run(
            read_conversation,
            {"target_conversation_id": conversation_id, "from_seq": 10},
            conversation_tools_tenant,
            user=user,
            **runtime,
        )
    )
    assert "Nimbus delegated fact. " + "z" * 900 in page
    assert "Root private planning" not in page and "Sibling private planning" not in page
    whole_thread = _result(
        await _run(
            read_conversation,
            {"target_conversation_id": conversation_id},
            conversation_tools_tenant,
            user=user,
            **runtime,
        )
    )
    assert "Root private planning" not in whole_thread and "Sibling private planning" not in whole_thread
    assert "Nimbus delegated fact." in whole_thread
