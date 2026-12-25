"""Request snapshot metadata on the conversation trace, and the per-usage-event request read, on real Postgres.

Each test names the production failure it detects:

- the trace reports a hash or byte size that differs from the stored content, in either storage format; reads blob
  content; rebuilds conversation history; or issues more than one snapshot query however many calls it lists;
- a legacy row (provider request inline in params, no message blob) or a row that lost a piece describes itself as
  holding content it does not, or the latest-per-call lookup picks an older snapshot;
- ``GET .../calls/{call_id}/request-snapshot?usage_event_key=`` returns a request of another usage event, call or
  conversation, or stops returning the call's latest request without the parameter;
- Agent Lab evidence no longer carries the full request that produced the analysed response, and the baseline
  settings fallback stops reading the trace metadata.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import os
import re
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core import request_capture as snapshot_service
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.conversations.conversation_trace_service import get_conversation_trace
from agentflow_core.app.endpoints import (
    agent_lab,
    agent_lab_evaluations,
    agent_lab_evidence,
    agent_lab_session_state,
    conversations as conversation_endpoints,
)
from agentflow_core.artifacts.json_contract import canonical_json_bytes
from agentflow_core.config.settings import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.outbox_service import drain_outbox
from agentflow_core.request_capture import (
    SNAPSHOT_FORMAT_MANIFEST,
    SNAPSHOT_FORMAT_WHOLE_BLOBS,
    _redacted_canonical_bytes,
    _sha256,
    record_llm_request_snapshot,
)
from agentflow_core.request_snapshots.llm_request_snapshot_service import (
    get_request_snapshot_metadata,
    get_request_snapshots_by_usage_event_keys,
)
from agentflow_core.workers.outbox_handlers import _record_llm_request_snapshot
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.request_snapshot_payloads import compress_b64
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
    truncate_exact_usage_events,
)
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import OWNER, chat  # noqa: F401
from tests.integration.test_llm_request_snapshot_storage import _MESSAGES, _PROVIDER_REQUESTS, _TOOLS

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("processing_tenant"),
    pytest.mark.prepared_catalog("OPENAI_API_KEY"),
]

_PARAMS = {"model": "openai/gpt-5.4", "temperature": 0.7, "response_format": {"type": "json_object"}}


@pytest.fixture(autouse=True)
async def _clean_snapshot_metadata_tables(processing_tenant):
    db = await get_database()
    for phase in ("before", "after"):
        async with db.async_session_factory() as session:
            for statement in (
                "DELETE FROM llm_request_snapshots",
                "DELETE FROM llm_request_blobs",
                "DELETE FROM persistence_outbox",
                "DELETE FROM llm_parameter_receipts",
            ):
                await session.execute(sa.text(statement))
            await truncate_exact_usage_events(session)
            await session.commit()
        snapshot_service._PIECES.clear()
        snapshot_service._RUN_BLOBS.clear()
        if phase == "before":
            yield


async def _conversation() -> str:
    return (await ConversationService.create_conversation(owner_user_id=OWNER, title="Snapshot metadata")).id


async def _usage_event(
    *, usage_event_key: str | None, call_id: str, conversation_id: str, created_at: datetime | None = None
) -> None:
    tenant_name = os.getenv("TENANT", "contoso")
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "INSERT INTO llm_usage_events (tenant_name, principal_type, provider, model_name, pricing_version, "
                "usage_event_key, call_id, conversation_id, success, created_at, "
                + CANONICAL_USAGE_COLUMNS_SQL
                + ") VALUES (:tenant_name, 'human', 'openai', 'openai/gpt-5.4', 'test-pricing', "
                ":usage_event_key, :call_id, :conversation_id, true, COALESCE(:created_at, now()), "
                + CANONICAL_USAGE_VALUES_SQL
                + ")"
            ),
            {
                "tenant_name": tenant_name,
                "usage_event_key": usage_event_key,
                "call_id": call_id,
                "conversation_id": conversation_id,
                "created_at": created_at,
                **canonical_usage_params(tenant_name=tenant_name, created_at=created_at),
            },
        )
        await session.commit()


async def _capture(monkeypatch, write_format: int, usage_event_key: str, call_id: str, provider_request=None) -> None:
    """Capture one request with manifest writes switched to ``write_format`` and apply its snapshot row."""
    monkeypatch.setattr(
        settings, "LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED", write_format == SNAPSHOT_FORMAT_MANIFEST
    )
    assert await record_llm_request_snapshot(
        tenant_id=get_current_tenant(),
        context=SimpleNamespace(call_id=call_id),
        usage_event_key=usage_event_key,
        messages=_MESSAGES,
        tools=_TOOLS,
        params=_PARAMS,
        provider_request=provider_request,
    )
    # The capture schedules the snapshot row's apply; wait for it (or the worker) to land it.
    for _ in range(100):
        if not await _scalar("SELECT count(*) FROM persistence_outbox"):
            break
        await asyncio.sleep(0.05)
    assert await _scalar(
        "SELECT request_manifest IS NOT NULL FROM llm_request_snapshots WHERE usage_event_key = :key",
        key=usage_event_key,
    ) is (write_format == SNAPSHOT_FORMAT_MANIFEST)


async def _scalar(sql: str, **params):
    db = await get_database()
    async with db.async_session_factory() as session:
        return (await session.execute(sa.text(sql), params)).scalar_one()


async def _execute(sql: str, **params) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(sa.text(sql), params)
        await session.commit()


@contextmanager
def _statements(engine) -> Iterator[list[str]]:
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", record)


def _size(value) -> int:
    return len(canonical_json_bytes(value, coerce_unserializable=True))


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["litellm_chat", "responses", "anthropic_native", "bedrock_native", None])
async def test_trace_describes_both_storage_formats_exactly_without_reading_content_or_history(monkeypatch, shape):
    provider_request = _PROVIDER_REQUESTS[shape] if shape is not None else None
    conversation_id = await _conversation()
    for write_format, key in ((SNAPSHOT_FORMAT_WHOLE_BLOBS, "whole"), (SNAPSHOT_FORMAT_MANIFEST, "manifest")):
        await _capture(monkeypatch, write_format, key, f"call-{key}", provider_request)
        await _usage_event(usage_event_key=key, call_id=f"call-{key}", conversation_id=conversation_id)
    assert await _scalar(
        "SELECT count(*) FROM llm_request_snapshots WHERE request_manifest IS NOT NULL AND usage_event_key='manifest'"
    )

    async def no_rebuild(_conversation_id):
        raise AssertionError("The trace must not rebuild conversation history")

    db = await get_database()
    with monkeypatch.context() as patched, _statements(db.engine) as statements:
        patched.setattr("agentflow_core.conversations.history_rebuilder.rebuild", no_rebuild)
        trace = await get_conversation_trace(conversation_id)

    snapshot_reads = [statement for statement in statements if "llm_request_snapshots" in statement]
    assert len(snapshot_reads) == 1, "one query describes every call's snapshot"
    blob_reads = [statement for statement in statements if "llm_request_blobs" in statement]
    assert blob_reads and not any(re.search(r"\bcontent\b", statement) for statement in blob_reads)

    described = {call["usage_event_key"]: call["request_snapshot_metadata"] for call in trace["calls"]}
    assert "request_snapshot" not in trace["calls"][0]
    stored = await get_request_snapshots_by_usage_event_keys(["whole", "manifest"])
    for key in ("whole", "manifest"):
        metadata, full = described[key], stored[key]
        assert {
            field: metadata[field] for field in ("usage_event_key", "call_id", "capture_reason", "history_scope")
        } == {
            "usage_event_key": key,
            "call_id": f"call-{key}",
            "capture_reason": full.capture_reason,
            "history_scope": full.history_scope,
        }
        assert metadata["created_at"] == full.created_at.isoformat()
        assert metadata["params"] == {name: value for name, value in full.params.items() if name != "provider_request"}
        assert (metadata["system_hash"], metadata["tools_hash"], metadata["messages_hash"]) == (
            full.system_hash,
            full.tools_hash,
            full.messages_hash,
        )
        assert metadata["system_bytes"] == _size(full.system)
        assert metadata["tools_bytes"] == _size(full.tools)
        assert metadata["messages_bytes"] == _size(full.request_messages)
        assert metadata["has_request_messages"] is True
        expected_provider_bytes = _size(full.provider_request) if provider_request is not None else None
        assert metadata["provider_request_bytes"] == expected_provider_bytes
    assert described["whole"]["provider_request_hash"] == (
        hashlib.sha256(canonical_json_bytes(stored["whole"].provider_request, coerce_unserializable=True)).hexdigest()
        if provider_request is not None
        else None
    )
    assert described["manifest"]["provider_request_hash"] is None
    for field in ("system_bytes", "tools_bytes", "messages_bytes", "provider_request_bytes", "messages_hash"):
        assert described["whole"][field] == described["manifest"][field], field


@pytest.mark.asyncio
async def test_legacy_and_damaged_rows_describe_only_what_is_stored(monkeypatch):
    conversation_id = await _conversation()
    # A row written before provider-request blobs: the request sits in params, beside the older scope marker.
    await _capture(monkeypatch, SNAPSHOT_FORMAT_WHOLE_BLOBS, "inline", "call-inline", _PROVIDER_REQUESTS["responses"])
    await _execute(
        "UPDATE llm_request_snapshots SET provider_request_hash = NULL, history_scope = NULL, "
        "params = params || jsonb_build_object('provider_request', CAST(:request AS jsonb), "
        "'history_reconstruction', 'scoped_unavailable') WHERE usage_event_key = 'inline'",
        request='{"model": "openai/gpt-5.4", "input": "private request text"}',
    )
    # A row written before exact message capture: only the prefix blob and the messages hash.
    system_bytes = _redacted_canonical_bytes([])
    await _record_llm_request_snapshot(
        {
            "usage_event_key": "no-messages",
            "call_id": "call-no-messages",
            "system_hash": _sha256(system_bytes).hex(),
            "system_blob_b64": compress_b64(system_bytes),
            "system_byte_size": len(system_bytes),
            "messages_hash": "ef" * 32,
            "params": {"model": "openai/gpt-5.4"},
        }
    )
    # A manifest row whose last message piece is gone.
    await _capture(monkeypatch, SNAPSHOT_FORMAT_MANIFEST, "lost-piece", "call-lost-piece")
    for key in ("inline", "no-messages", "lost-piece"):
        await _usage_event(usage_event_key=key, call_id=f"call-{key}", conversation_id=conversation_id)
    # A usage event recorded without a key is described by its call's latest snapshot.
    await _capture(monkeypatch, SNAPSHOT_FORMAT_MANIFEST, "older-keyless", "call-keyless")
    await _capture(monkeypatch, SNAPSHOT_FORMAT_MANIFEST, "newer-keyless", "call-keyless")
    await _execute(
        "UPDATE llm_request_snapshots SET created_at = created_at - interval '1 minute' "
        "WHERE usage_event_key = 'older-keyless'"
    )

    # Deleted after every capture: a later capture of the same messages would store the piece again.
    await _execute(
        "DELETE FROM llm_request_blobs WHERE hash = (SELECT blob_hashes[(request_manifest->'messages'->>-1)::int + 1] "
        "FROM llm_request_snapshots WHERE usage_event_key = 'lost-piece')"
    )

    by_key, by_call_id = await get_request_snapshot_metadata(
        usage_event_keys=["inline", "no-messages", "lost-piece", "absent"], call_ids=["call-keyless", "call-absent"]
    )

    assert set(by_key) == {"inline", "no-messages", "lost-piece"}
    assert set(by_call_id) == {"call-keyless"} and by_call_id["call-keyless"].usage_event_key == "newer-keyless"
    inline = by_key["inline"]
    assert inline.params == _PARAMS
    assert inline.history_scope == "delegated"
    assert (inline.provider_request_hash, inline.provider_request_bytes) == (None, None)
    assert inline.has_request_messages is True and inline.messages_bytes is not None
    no_messages = by_key["no-messages"]
    assert (no_messages.messages_hash, no_messages.messages_bytes, no_messages.has_request_messages) == (
        "ef" * 32,
        None,
        False,
    )
    assert (no_messages.system_bytes, no_messages.tools_hash, no_messages.tools_bytes) == (
        len(system_bytes),
        None,
        None,
    )
    lost = by_key["lost-piece"]
    assert (lost.messages_bytes, lost.has_request_messages) == (None, False)
    assert lost.system_bytes is not None and lost.tools_bytes is not None
    assert (await get_request_snapshots_by_usage_event_keys(["lost-piece"])) == {}, "its content is unreadable"


def _debug_client(principal) -> AsyncClient:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(conversation_endpoints.router, prefix="/api/v1")
    app.dependency_overrides[conversation_endpoints.get_current_principal] = lambda: principal
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


@pytest.mark.asyncio
async def test_each_usage_event_of_a_call_is_readable_and_lab_evidence_reads_the_answering_one(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    monkeypatch,
):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        agent_lab_evidence,
        "tenant_model_payloads",
        AsyncMock(return_value=[{"id": "openai/gpt-5.4", "available": True}]),
    )
    client, agent_id, conversation_id = chat
    other_conversation = await ConversationService.create_conversation(
        owner_user_id=OWNER, agent_id=agent_id, title="Other conversation"
    )
    for target, max_tokens in ((conversation_id, 1234), (other_conversation.id, 4321)):
        response = await client.post(
            f"/api/v1/agents/{agent_id}/chat",
            json={
                "message": "Find the source.",
                "message_id": str(uuid4()),
                "conversation_id": target,
                "max_tokens": max_tokens,
                "stream": False,
                "debug": True,
            },
        )
        assert response.status_code == 200, response.text
    await drain_outbox(limit=100)
    assistant = next(
        part
        for part in await ConversationService.get_conversation_parts(conversation_id)
        if part.part_type == "agent_text" and part.status == "completed" and part.content
    )
    # An earlier provider request of the same call, as a tool loop records before its answering request.
    earlier = datetime.now(timezone.utc) - timedelta(minutes=1)
    await _capture(monkeypatch, SNAPSHOT_FORMAT_MANIFEST, "earlier-request", assistant.call_id)
    await _execute(
        "UPDATE llm_request_snapshots SET created_at = :at WHERE usage_event_key = 'earlier-request'", at=earlier
    )
    await _usage_event(
        usage_event_key="earlier-request",
        call_id=assistant.call_id,
        conversation_id=conversation_id,
        created_at=earlier,
    )
    trace = await get_conversation_trace(conversation_id)
    requests_of_call = [call for call in trace["calls"] if call["call_id"] == assistant.call_id]
    assert len(requests_of_call) == 2
    earlier_key, answered_key = (call["request_snapshot_metadata"]["usage_event_key"] for call in requests_of_call)
    assert earlier_key == "earlier-request" and answered_key != earlier_key
    assert requests_of_call[1]["request_snapshot_metadata"]["params"]["max_tokens"] == 1234
    other_trace = await get_conversation_trace(other_conversation.id)
    other_call = next(call for call in other_trace["calls"] if call["request_snapshot_metadata"])
    other_key = other_call["usage_event_key"]

    principal = authenticated_principal_fixture(
        user_id=OWNER,
        tenant_name=get_current_tenant(),
        token_scopes=("agentflow:conversations:debug", "agentflow:admin"),
    )
    async with _debug_client(principal) as api:
        path = f"/api/v1/conversations/{conversation_id}/calls/{assistant.call_id}/request-snapshot"
        latest = await api.get(path)
        assert latest.status_code == 200, latest.text
        assert set(latest.json()) == {"conversation_id", "call_id", "source", "snapshot"}
        assert latest.json()["source"] == "llm_request_snapshots"
        assert latest.json()["snapshot"]["usage_event_key"] == answered_key
        for key in (earlier_key, answered_key):
            selected = await api.get(path, params={"usage_event_key": key})
            assert selected.status_code == 200, selected.text
            assert selected.json()["call_id"] == assistant.call_id
            assert selected.json()["snapshot"]["usage_event_key"] == key
            assert selected.json()["snapshot"]["request_messages"]
        # A key of another conversation, or of this conversation under another call, is not this call's request.
        for foreign_path, key in (
            (path, other_key),
            (f"/api/v1/conversations/{conversation_id}/calls/another-call/request-snapshot", answered_key),
            (f"/api/v1/conversations/{conversation_id}/calls/{assistant.call_id}/request-snapshot", "unknown-key"),
        ):
            refused = await api.get(foreign_path, params={"usage_event_key": key})
            assert refused.status_code == 404, refused.text
            assert refused.json()["code"] == "conversation_request_snapshot_not_found"

    session = await agent_lab.start_agent_lab_session(
        request=agent_lab_session_state.AgentLabCreateSessionRequest(
            title="Improve",
            candidate_ids=[agent_id],
            seed=agent_lab.AgentLabSeedRequest(
                source_conversation_id=conversation_id,
                source_assistant_part_id=assistant.id,
                source_user_part_id=next(
                    part.id
                    for part in await ConversationService.get_conversation_parts(conversation_id)
                    if part.part_type == "user"
                ),
                source_agent_id=agent_id,
            ),
        ),
        current_user=principal,
    )
    evidence = await agent_lab_evidence._build_agent_lab_recommendation_evidence(
        conversation=await ConversationService.get_conversation(session.id),
        feedback=agent_lab_evidence.AgentLabFeedback(),
        current_user=principal,
    )
    answered = (await get_request_snapshots_by_usage_event_keys([answered_key]))[answered_key]
    assert evidence.observed_request_snapshot_status == "available"
    observed = evidence.observed_request_snapshot
    assert (observed["usage_event_key"], observed["call_id"]) == (answered_key, assistant.call_id)
    assert observed["request_messages"] == answered.request_messages
    assert observed["system"] == answered.system
    # Evidence bounds long strings (tool descriptions); the selected request is still the answering one.
    assert observed["provider_request"].keys() == answered.provider_request.keys()
    assert observed["provider_request"]["input"] == answered.provider_request["input"]
    assert observed["params"]["max_tokens"] == 1234
    source_calls = evidence.source_trace["calls"]
    assert all("request_snapshot" not in call for call in source_calls)
    assert {call["request_snapshot_metadata"]["usage_event_key"] for call in source_calls} >= {
        earlier_key,
        answered_key,
    }

    # Baseline settings fall back to the trace's snapshot settings when no parameter receipt is retained.
    await _execute("DELETE FROM llm_parameter_receipts")
    assert await agent_lab_evaluations._snapshot_parameters(
        other_conversation.id, other_call["call_id"], expected_model="openai/gpt-5.4"
    ) == {"max_tokens": 4321}
    # The source call's two requests were sent with different settings, so its settings are ambiguous.
    with pytest.raises(ApiError) as ambiguous:
        await agent_lab_evaluations._snapshot_parameters(
            conversation_id, assistant.call_id, expected_model="openai/gpt-5.4"
        )
    assert ambiguous.value.status_code == 409
