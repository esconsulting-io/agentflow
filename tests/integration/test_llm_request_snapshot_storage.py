"""Request snapshot storage: both write formats, the one-transaction capture, and the orphan sweep, on real Postgres.

Each test names the production failure it detects:

- a snapshot, in either write format, reads back different system/tools/messages/provider request/params than the
  whole-value encoding the previous release stored for the same request (every adapter's request shape);
- the default writer enqueues anything other than the payload the previous release's workers apply, or the enabled
  manifest writer enqueues anything other than a manifest whose pieces commit with it;
- turning manifest writes off again leaves manifest rows unreadable or unreapable;
- a resent message is stored again, or a run resends pieces it already committed;
- the capture commits more than once before dispatch, or applies the snapshot row before returning;
- a disabled capture, or a failed one, loses the parameter receipt or leaves partial rows;
- the orphan sweep deletes a referenced or recently referenced blob, including one a concurrent capture is reusing.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import timedelta
import gzip
import json
import os
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from agentflow_core import request_capture as snapshot_service
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.outbox_contract import HANDLER_RECORD_LLM_REQUEST_SNAPSHOT
from agentflow_core.file_inputs.attachment_images import image_parts_as_references
from agentflow_core.model_requests.provider_request import provider_request_snapshot
from agentflow_core.outbox_service import drain_outbox, enqueue_outbox, get_outbox_retry_policy
from agentflow_core.request_capture import (
    BLOB_REAP_SLACK,
    BLOB_TOUCH_INTERVAL,
    PROVIDER_ELEMENT_FIELDS,
    PROVIDER_WHOLE_FIELDS,
    RUN_BLOB_TTL_S,
    SNAPSHOT_FORMAT_MANIFEST,
    SNAPSHOT_FORMAT_WHOLE_BLOBS,
    _redact_snapshot_value,
    _redacted_canonical_bytes,
    _sha256,
    _system_prefix_messages,
    record_llm_request_snapshot,
)
from agentflow_core.request_snapshots.llm_request_snapshot_service import get_request_snapshots_by_usage_event_keys
from agentflow_core.workers.outbox_handlers import _record_llm_request_snapshot
from agentflow_core.workers.scheduled_job_handlers import _ORPHAN_LLM_REQUEST_BLOBS, handle_llm_request_snapshot_reaper
from tests.fixtures.request_snapshot_payloads import compress_b64
from tests.integration.api.canonical_usage_columns import truncate_exact_usage_events

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("processing_tenant")]

_PIXELS = base64.b64encode(b"\x89PNG unique-private-pixels").decode("ascii")
# Pixels a tool schema declares; the record keeps them, as the whole-value encoding did.
_SCHEMA_PIXELS = base64.b64encode(b"\x89PNG schema-logo-pixels").decode("ascii")


@pytest.fixture(autouse=True)
async def _clean_tables(processing_tenant):
    db = await get_database()
    for phase in ("before", "after"):
        async with db.async_session_factory() as session:
            for statement in (
                "DELETE FROM llm_request_snapshots",
                "DELETE FROM llm_request_blobs",
                "DELETE FROM persistence_outbox",
                "DELETE FROM llm_parameter_receipts",
                "DELETE FROM llm_usage_events",
            ):
                await session.execute(sa.text(statement))
            await truncate_exact_usage_events(session)
            await session.commit()
        snapshot_service._PIECES.clear()
        snapshot_service._RUN_BLOBS.clear()
        if phase == "before":
            yield


@pytest.fixture
def manifest_writes(monkeypatch):
    """Captures write manifest payloads, as an environment with manifest writes enabled does."""
    monkeypatch.setattr(settings, "LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED", True)


@pytest.fixture(params=[SNAPSHOT_FORMAT_WHOLE_BLOBS, SNAPSHOT_FORMAT_MANIFEST], ids=["whole_blobs", "manifest"])
def write_format(request, monkeypatch):
    """Run the test once per write format."""
    monkeypatch.setattr(
        settings, "LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED", request.param == SNAPSHOT_FORMAT_MANIFEST
    )
    return request.param


@pytest.fixture
def conversation_turns():
    """Open successive root turns on one conversation, as the turns of a chat."""
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.execution.root_turn import hold_root_turn
    from agentflow_core.execution.root_turn_authority import bind_root_turn
    from tests.fixtures.principals import canonical_test_user_id

    user_id = canonical_test_user_id("auth0|snapshot-storage")
    state: dict[str, str] = {}

    @asynccontextmanager
    async def turn(call_id: str):
        if "conversation_id" not in state:
            conversation = await ConversationService.create_conversation(owner_user_id=user_id, title="Storage")
            state["conversation_id"] = conversation.id
        run = await ConversationService.create_run(
            conversation_id=state["conversation_id"], root_call_id=call_id, user_id=user_id, message_id=None
        )
        async with hold_root_turn(
            tenant_id=get_current_tenant(), conversation_id=state["conversation_id"], run_id=run.id
        ) as lease:
            with bind_root_turn(lease):
                yield state["conversation_id"]
                await ConversationService.finalize_run(run.id, status="completed")

    return turn


async def _drain() -> None:
    db = await get_database()
    for _ in range(100):
        await asyncio.sleep(0.05)
        async with db.async_session_factory() as session:
            pending = (await session.execute(sa.text("SELECT count(*) FROM persistence_outbox"))).scalar_one()
        if pending == 0:
            return
    raise AssertionError("outbox did not drain")


async def _scalar(sql: str, params: dict | None = None):
    db = await get_database()
    async with db.async_session_factory() as session:
        return (await session.execute(sa.text(sql), params or {})).scalar_one()


async def _blobs() -> dict[bytes, bytes]:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (await session.execute(sa.text("SELECT hash, content FROM llm_request_blobs"))).all()
    return {bytes(row.hash): gzip.decompress(row.content) for row in rows}


def _reference_payload(*, usage_event_key, messages, tools, params, provider_request) -> dict:
    """The outbox payload the previous release enqueued for this request, encoded the way it encoded it.

    Every value is redacted and serialized whole, independently of the per-piece encoder under test.
    """
    referenced = image_parts_as_references(messages)
    if provider_request is not None:
        params = {**params, "provider_request": provider_request_snapshot(provider_request)}
    params = image_parts_as_references(params)
    system_bytes = _redacted_canonical_bytes(_system_prefix_messages(referenced))
    messages_bytes = _redacted_canonical_bytes(referenced)
    payload = {
        "usage_event_key": usage_event_key,
        "conversation_id": None,
        "call_id": usage_event_key,
        "system_hash": _sha256(system_bytes).hex(),
        "system_blob_b64": compress_b64(system_bytes),
        "system_byte_size": len(system_bytes),
        "messages_hash": _sha256(messages_bytes).hex(),
        "messages_blob_b64": compress_b64(messages_bytes),
        "messages_byte_size": len(messages_bytes),
        "params": _redact_snapshot_value(params),
        "history_scope": "conversation",
        "capture_reason": "mid_turn",
    }
    if tools:
        tools_bytes = _redacted_canonical_bytes(tools)
        payload |= {
            "tools_hash": _sha256(tools_bytes).hex(),
            "tools_blob_b64": compress_b64(tools_bytes),
            "tools_byte_size": len(tools_bytes),
        }
    return payload


def _nested(depth: int) -> dict:
    value: dict = {"leaf": "deep"}
    for _ in range(depth):
        value = {"child": value}
    return value


# A tool schema is recorded as declared, image-shaped values included: its whole-value encoding never replaced them.
_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_account",
            "description": f"Fetch an account by id. Logo: data:image/png;base64,{_SCHEMA_PIXELS}",
            "parameters": {
                "type": "object",
                "properties": {"account_id": {"type": "string"}},
                "examples": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_SCHEMA_PIXELS}"}}],
            },
        },
    }
]
_MESSAGES = [
    {"role": "system", "content": "You are precise. Connect with api_key=sk-test-not-a-real-secret-1234567890."},
    {"role": "developer", "content": "Prefer tables.", "name": "style"},
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "Ünïcödé question about 0.1 + 0.2 and 1e-07"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_PIXELS}"}},
        ],
    },
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call_a", "type": "function", "function": {"name": "lookup_account", "arguments": "{}"}}],
    },
    {"role": "tool", "tool_call_id": "call_a", "content": "Result", "metadata": {"password": "hunter2"}},
    {"role": "user", "content": [{"type": "text", "text": "deep", "meta": _nested(70)}], "score": 1.0},
]

# The request shapes every adapter dispatches: LiteLLM kwargs, the Responses API, and native HTTP bodies.
_PROVIDER_REQUESTS = {
    "litellm_chat": {
        "model": "openai/gpt-5.4",
        "messages": _MESSAGES,
        "tools": _TOOLS,
        "api_key": "PRIVATE_CREDENTIAL",
        "extra_headers": {"X-Client-Request-Id": "req-1"},
        "temperature": 0.7,
        "stream": True,
    },
    "responses": {
        "model": "openai/gpt-5.4",
        "input": [
            {"role": "developer", "content": "Be brief."},
            {"type": "function_call", "call_id": "c1", "name": "lookup_account", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": "ok"},
            {"role": "user", "content": [{"type": "input_image", "image_url": f"data:image/png;base64,{_PIXELS}"}]},
        ],
        "tools": [{"type": "function", "name": "lookup_account", "parameters": {"type": "object"}}],
        "reasoning": {"effort": "low"},
        "store": False,
        "api_base": "https://example.test/v1?api_key=PRIVATE_CREDENTIAL",
    },
    "anthropic_native": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "body": {
            "model": "claude-sonnet-4-6",
            "system": [{"type": "text", "text": "System.", "cache_control": {"type": "ephemeral"}}],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _PIXELS}},
                        {"type": "text", "text": "Describe.", "meta": _nested(70)},
                    ],
                },
                {"role": "assistant", "content": [{"type": "thinking", "thinking": "x", "signature": "sig"}]},
            ],
            "tools": [{"name": "lookup_account", "input_schema": {"type": "object"}}],
            "max_tokens": 1024,
        },
    },
    "bedrock_native": {
        "method": "POST",
        "url": "https://bedrock-runtime.us-east-1.amazonaws.com/model/m/converse",
        "body": {
            "messages": [{"role": "user", "content": [{"text": "Hi"}]}],
            "system": [{"text": "System."}],
            "toolConfig": {"tools": [{"toolSpec": {"name": "t", "inputSchema": {"json": {}}}}]},
            "inferenceConfig": {"maxTokens": 10},
        },
    },
    "gemini_native": {
        "method": "POST",
        "url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-pro:streamGenerateContent",
        "body": {
            "contents": [
                # Gemini inline data is not an image shape references recognise, so it is stored as sent.
                {"role": "user", "parts": [{"text": "Hi"}, {"inlineData": {"mimeType": "image/png", "data": "AAAA"}}]},
                {"role": "model", "parts": [{"functionCall": {"name": "lookup_account", "args": {}}}]},
            ],
            "systemInstruction": {"parts": [{"text": "System."}]},
            "tools": [{"functionDeclarations": [{"name": "lookup_account"}]}],
            "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
            "generationConfig": {"temperature": 0.2},
        },
    },
    # The OpenRouter adapter's body: chat messages with replayed reasoning details, usage accounting, routing.
    "openrouter_native": {
        "method": "POST",
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "body": {
            "messages": [
                {"role": "system", "content": "System."},
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_PIXELS}"}}],
                },
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning_details": [{"type": "reasoning.encrypted", "data": "opaque", "id": "r1"}],
                    "tool_calls": [
                        {"id": "c", "type": "function", "function": {"name": "lookup_account", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "c", "content": "ok"},
            ],
            "tools": _TOOLS,
            "reasoning": {"effort": "high"},
            "provider": {"order": ["anthropic"], "allow_fallbacks": False},
            "model": "anthropic/claude-sonnet-4.6",
            "stream": True,
            "usage": {"include": True},
        },
    },
    # The xAI adapter's body: chat messages plus provider-specific fields from ``extra_body``.
    "xai_native": {
        "method": "POST",
        "url": "https://api.x.ai/v1/chat/completions",
        "body": {
            "messages": [{"role": "system", "content": "System."}, {"role": "user", "content": "Latest news?"}],
            "tools": _TOOLS,
            "search_parameters": {"mode": "auto", "sources": [{"type": "web"}]},
            "reasoning_effort": "low",
            "model": "grok-4",
            "stream": False,
        },
    },
    "scalar_fields": {"model": "m", "input": "a plain string input", "instructions": "Be brief.", "tools": []},
}


def _same(left, right) -> None:
    """Equal JSON values with the same key order and the same number types."""
    assert json.dumps(left) == json.dumps(right)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", [*_PROVIDER_REQUESTS, None])
async def test_snapshot_reads_back_exactly_what_the_previous_release_stored(shape, write_format):
    provider_request = _PROVIDER_REQUESTS[shape] if shape is not None else None
    params = {"model": "openai/gpt-5.4", "temperature": 0.7, "response_format": {"type": "json_object"}}
    assert await record_llm_request_snapshot(
        tenant_id=get_current_tenant(),
        context=SimpleNamespace(call_id="captured"),
        usage_event_key="captured",
        messages=_MESSAGES,
        tools=_TOOLS,
        params=params,
        provider_request=provider_request,
    )
    await _drain()
    await _record_llm_request_snapshot(
        _reference_payload(
            usage_event_key="whole",
            messages=_MESSAGES,
            tools=_TOOLS,
            params=params,
            provider_request=provider_request,
        )
    )

    loaded = await get_request_snapshots_by_usage_event_keys(["captured", "whole"])
    captured, whole = loaded["captured"], loaded["whole"]
    for field in ("system", "tools", "request_messages", "provider_request", "params"):
        _same(getattr(captured, field), getattr(whole, field))
    assert (captured.system_hash, captured.tools_hash, captured.messages_hash) == (
        whole.system_hash,
        whole.tools_hash,
        whole.messages_hash,
    )
    stored = json.dumps([captured.request_messages, captured.params])
    assert _PIXELS not in stored and "PRIVATE_CREDENTIAL" not in stored and "hunter2" not in stored
    assert "<max_depth_exceeded>" in stored
    # The tool schema keeps its declared image values; the provider request's copy of it is referenced like a message.
    assert captured.tools[0]["function"]["parameters"]["examples"][0]["type"] == "image_url"
    is_manifest = await _scalar(
        "SELECT request_manifest IS NOT NULL FROM llm_request_snapshots WHERE usage_event_key = 'captured'"
    )
    assert is_manifest is (write_format == SNAPSHOT_FORMAT_MANIFEST)


@pytest.mark.asyncio
async def test_default_writer_enqueues_the_payload_the_previous_release_applies(monkeypatch):
    """With manifest writes off, a capture enqueues exactly the whole-blob payload the previous release enqueued."""
    monkeypatch.setattr(snapshot_service, "schedule_outbox_apply", lambda *_args: None)
    params = {"model": "openai/gpt-5.4", "temperature": 0.7}
    provider_request = _PROVIDER_REQUESTS["litellm_chat"]
    assert await record_llm_request_snapshot(
        tenant_id=get_current_tenant(),
        context=SimpleNamespace(call_id="default"),
        usage_event_key="default",
        messages=_MESSAGES,
        tools=_TOOLS,
        params=params,
        provider_request=provider_request,
    )
    enqueued = await _scalar("SELECT payload FROM persistence_outbox")
    expected = _reference_payload(
        usage_event_key="default", messages=_MESSAGES, tools=_TOOLS, params=params, provider_request=provider_request
    )
    capture_fields = {"created_at", "conversation_id", "call_id", "history_scope", "capture_reason", "usage_event_key"}
    assert set(enqueued) == set(expected) | {"created_at"}
    assert {key: value for key, value in enqueued.items() if key not in capture_fields} == {
        key: value for key, value in expected.items() if key not in capture_fields
    }
    assert await drain_outbox() == 1
    row = await _scalar(
        "SELECT request_manifest IS NULL AND blob_hashes IS NULL AND provider_request_hash IS NOT NULL "
        "FROM llm_request_snapshots WHERE usage_event_key = 'default'"
    )
    assert row is True


@pytest.mark.asyncio
async def test_enabled_writer_commits_a_manifest_and_its_pieces_before_dispatch(manifest_writes, monkeypatch):
    """A capture commits the pieces with a small manifest payload; the outbox row carries no blob content."""
    monkeypatch.setattr(snapshot_service, "schedule_outbox_apply", lambda *_args: None)
    assert await record_llm_request_snapshot(
        tenant_id=get_current_tenant(),
        context=SimpleNamespace(call_id="enabled"),
        usage_event_key="enabled",
        messages=_MESSAGES,
        tools=_TOOLS,
        params={"model": "openai/gpt-5.4", "temperature": 0.7},
        provider_request=_PROVIDER_REQUESTS["litellm_chat"],
    )
    enqueued = await _scalar("SELECT payload FROM persistence_outbox")
    assert enqueued["snapshot_format"] == SNAPSHOT_FORMAT_MANIFEST
    assert not any(key.endswith("_blob_b64") for key in enqueued)
    assert "provider_request" not in enqueued["params"]
    stored = await _blobs()
    assert {bytes.fromhex(blob_hash) for blob_hash in enqueued["blob_hashes"]} <= set(stored)
    assert await drain_outbox() == 1
    row = await _scalar(
        "SELECT request_manifest IS NOT NULL AND blob_hashes IS NOT NULL AND provider_request_hash IS NULL "
        "FROM llm_request_snapshots WHERE usage_event_key = 'enabled'"
    )
    assert row is True


@pytest.mark.asyncio
async def test_manifest_rows_stay_readable_and_reapable_after_manifest_writes_are_turned_off(monkeypatch):
    """Backing out by disabling the setting: new captures are whole-blob, earlier manifests read and reap as before."""
    retention = 30
    captured = {}
    for key, enabled in (("manifest", True), ("whole", False)):
        monkeypatch.setattr(settings, "LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED", enabled)
        captured[key] = [{"role": "system", "content": "Shared."}, {"role": "user", "content": f"only in {key}"}]
        assert await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=SimpleNamespace(call_id=key),
            usage_event_key=key,
            messages=captured[key],
            tools=_TOOLS,
            params={"model": "openai/gpt-5.4"},
            provider_request=_PROVIDER_REQUESTS["litellm_chat"],
        )
        await _drain()
    assert await _scalar(
        "SELECT array_agg(usage_event_key ORDER BY usage_event_key) FROM llm_request_snapshots "
        "WHERE request_manifest IS NOT NULL"
    ) == ["manifest"]
    loaded = await get_request_snapshots_by_usage_event_keys(["manifest", "whole"])
    assert {key: snapshot.request_messages for key, snapshot in loaded.items()} == captured
    assert loaded["manifest"].tools == loaded["whole"].tools
    assert loaded["manifest"].provider_request == loaded["whole"].provider_request

    # The manifest row expires; the reaper deletes it and every blob only it referenced, and nothing the live
    # whole-blob row still needs.
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE llm_request_snapshots SET created_at = now() - make_interval(days => :days) "
                "WHERE usage_event_key = 'manifest'"
            ),
            {"days": retention + 1},
        )
    await _age_blobs(retention + BLOB_REAP_SLACK.days + 1)
    result = await handle_llm_request_snapshot_reaper(os.environ["TENANT"], {"retention_days": retention})
    assert result["deleted_snapshots"] == 1 and result["deleted_blobs"] >= 1
    remaining = await get_request_snapshots_by_usage_event_keys(["manifest", "whole"])
    assert set(remaining) == {"whole"}
    assert remaining["whole"].request_messages == captured["whole"]
    assert not any(b"only in manifest" in content for content in (await _blobs()).values())


def test_decomposed_provider_fields_are_not_credential_keys():
    """A credential key is dropped from the request; decomposing it instead would store it."""
    from agentflow_core.security.redaction import is_sensitive_key

    assert not any(is_sensitive_key(key) for key in ("body", *PROVIDER_ELEMENT_FIELDS, *PROVIDER_WHOLE_FIELDS))


def _tool_round(index: int) -> list[dict]:
    result = f"Row {index}: " + " ".join(f"value-{index}-{column}" for column in range(400))
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{index}",
                    "type": "function",
                    "function": {"name": "lookup_account", "arguments": json.dumps({"account_id": str(index)})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": f"call_{index}", "content": result},
    ]


@pytest.mark.asyncio
async def test_tool_loop_and_later_turns_store_each_message_once_and_send_only_new_pieces(
    conversation_turns, manifest_writes, monkeypatch
):
    sent: list[int] = []
    upsert = snapshot_service.upsert_request_blobs

    async def counting_upsert(session, blobs):
        sent.append(len(blobs))
        await upsert(session, blobs)

    monkeypatch.setattr(snapshot_service, "upsert_request_blobs", counting_upsert)
    system = {"role": "system", "content": "You are an analyst. " * 200}
    history: list[dict] = [system]
    keys = []
    for turn in range(3):
        async with conversation_turns(f"turn_{turn}") as conversation_id:
            history.append({"role": "user", "content": f"Question {turn}"})
            for iteration in range(5):
                key = f"usage_{turn}_{iteration}"
                keys.append(key)
                assert await record_llm_request_snapshot(
                    tenant_id=get_current_tenant(),
                    context=SimpleNamespace(call_id=f"turn_{turn}", conversation_id=conversation_id),
                    usage_event_key=key,
                    messages=history,
                    tools=_TOOLS,
                    params={"model": "openai/gpt-5.4"},
                    provider_request={
                        "model": "openai/gpt-5.4",
                        "messages": history,
                        "tools": _TOOLS,
                        "extra_headers": {"X-Client-Request-Id": key},
                    },
                )
                history.extend(_tool_round(turn * 10 + iteration))
            await _drain()

    stored = await _blobs()
    final_history = history[:-2]  # the last round was appended after the last call
    for message in final_history:
        encoded = json.dumps(image_parts_as_references(message), sort_keys=True, separators=(",", ":"))
        assert sum(content == encoded.encode() for content in stored.values()) == 1
    # Every message once, plus the system list, the tool list as recorded and as sent (it declares image values, which
    # only the sent copy references), and one skeleton per call. The provider request's messages are the same pieces
    # as the recorded ones.
    assert len(stored) == len(final_history) + 3 + len(keys)
    # Within a run, a call sends only what it added: its skeleton and the previous round's two messages.
    first_calls = {0, 5, 10}
    assert all(count == 3 for index, count in enumerate(sent) if index not in first_calls and index % 5 != 0)
    # A new turn is a new run: it resends its pieces, which the database already holds.
    assert all(sent[index] > 3 for index in first_calls)
    loaded = await get_request_snapshots_by_usage_event_keys(keys)
    assert [len(loaded[key].request_messages) for key in keys] == [
        2 + 2 * iteration + turn * 11 for turn in range(3) for iteration in range(5)
    ]


@pytest.mark.asyncio
async def test_a_message_mutated_in_place_is_stored_with_its_new_content(conversation_turns, write_format):
    messages = [{"role": "system", "content": "System."}, {"role": "user", "content": "first wording"}]
    async with conversation_turns("mutation") as conversation_id:
        context = SimpleNamespace(call_id="mutation", conversation_id=conversation_id)
        for key in ("before", "after"):
            assert await record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=context,
                usage_event_key=key,
                messages=messages,
                tools=None,
                params={"model": "m"},
            )
            messages[1]["content"] = "second wording"
        await _drain()
    loaded = await get_request_snapshots_by_usage_event_keys(["before", "after"])
    assert loaded["before"].request_messages[1]["content"] == "first wording"
    assert loaded["after"].request_messages[1]["content"] == "second wording"


@pytest.mark.asyncio
async def test_capture_commits_once_and_defers_the_snapshot_row(conversation_turns, manifest_writes, monkeypatch):
    scheduled: list[str] = []
    monkeypatch.setattr(
        snapshot_service, "schedule_outbox_apply", lambda outbox_id, *_args: scheduled.append(outbox_id)
    )
    db = await get_database()
    commits: list[int] = []

    def on_commit(_connection):
        commits.append(1)

    async with conversation_turns("one_commit") as conversation_id:
        sa.event.listen(db.engine.sync_engine, "commit", on_commit)
        try:
            assert await record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=SimpleNamespace(call_id="one_commit", conversation_id=conversation_id),
                usage_event_key="one_commit",
                messages=[{"role": "system", "content": "S."}, {"role": "user", "content": "Q"}],
                tools=_TOOLS,
                params={"model": "openai/gpt-5.4", "temperature": 0.2},
                provider_request={"model": "openai/gpt-5.4", "messages": [{"role": "user", "content": "Q"}]},
            )
        finally:
            sa.event.remove(db.engine.sync_engine, "commit", on_commit)
        assert len(commits) == 1
        assert len(scheduled) == 1
        assert await _scalar("SELECT count(*) FROM llm_request_snapshots") == 0
        assert await _scalar("SELECT count(*) FROM llm_parameter_receipts WHERE usage_event_key='one_commit'") == 1
        payload_bytes = await _scalar("SELECT octet_length(payload::text) FROM persistence_outbox")
        assert payload_bytes < 2048
        assert await drain_outbox() == 1
    assert await _scalar("SELECT count(*) FROM llm_request_snapshots") == 1


@pytest.mark.asyncio
async def test_disabled_capture_writes_only_the_parameter_receipt(conversation_turns, monkeypatch):
    monkeypatch.setattr(snapshot_service, "LLM_REQUEST_SNAPSHOT_ENABLED", False)
    async with conversation_turns("disabled") as conversation_id:
        assert (
            await record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=SimpleNamespace(call_id="disabled", conversation_id=conversation_id),
                usage_event_key="disabled",
                messages=[{"role": "user", "content": "Q"}],
                tools=None,
                params={"model": "openai/gpt-5.4"},
                provider_request={"messages": []},
            )
            is False
        )
    assert await _scalar("SELECT count(*) FROM llm_parameter_receipts WHERE usage_event_key='disabled'") == 1
    assert await _scalar("SELECT count(*) FROM llm_request_blobs") == 0
    assert await _scalar("SELECT count(*) FROM persistence_outbox") == 0


@pytest.mark.asyncio
async def test_failed_capture_keeps_the_receipt_and_leaves_no_partial_rows(conversation_turns, write_format):
    # A non-finite number has no JSON encoding, so encoding the request fails for real.
    async with conversation_turns("failing") as conversation_id:
        captured = await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=SimpleNamespace(call_id="failing", conversation_id=conversation_id),
            usage_event_key="failing",
            messages=[{"role": "user", "content": "Q", "score": float("nan")}],
            tools=None,
            params={"model": "openai/gpt-5.4"},
        )
    assert captured is False
    assert await _scalar("SELECT count(*) FROM llm_parameter_receipts WHERE usage_event_key='failing'") == 1
    assert await _scalar("SELECT count(*) FROM persistence_outbox") == 0
    assert await _scalar("SELECT count(*) FROM llm_request_blobs") == 0


@pytest.mark.asyncio
async def test_retries_have_their_own_snapshot_and_reapplying_a_payload_is_a_no_op(write_format):
    for key in ("attempt", "attempt:retry:2"):
        assert await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=SimpleNamespace(call_id="attempt"),
            usage_event_key=key,
            messages=[{"role": "user", "content": key}],
            tools=None,
            params={"model": "m"},
        )
    await _drain()
    payload = snapshot_service._prepare_capture(
        [{"role": "user", "content": "attempt"}],
        None,
        {"model": "m"},
        None,
        delegated=False,
        run=None,
        write_format=write_format,
    ).payload | {"usage_event_key": "attempt", "conversation_id": None, "call_id": "attempt"}
    await _record_llm_request_snapshot(payload)
    loaded = await get_request_snapshots_by_usage_event_keys(["attempt", "attempt:retry:2"])
    assert [loaded[key].request_messages[0]["content"] for key in ("attempt", "attempt:retry:2")] == [
        "attempt",
        "attempt:retry:2",
    ]
    assert await _scalar("SELECT count(*) FROM llm_request_snapshots") == 2


@pytest.mark.asyncio
async def test_manifest_payload_whose_blob_is_gone_is_parked_not_written():
    prepared = snapshot_service._prepare_capture(
        [{"role": "user", "content": "lost"}],
        None,
        {"model": "m"},
        None,
        delegated=False,
        run=None,
        write_format=SNAPSHOT_FORMAT_MANIFEST,
    )
    payload = prepared.payload | {"usage_event_key": "lost", "conversation_id": None, "call_id": "lost"}
    await enqueue_outbox(HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, payload, apply_inline=False)
    assert await drain_outbox() == 0
    assert await _scalar("SELECT state FROM persistence_outbox") == "terminal"
    assert await _scalar("SELECT count(*) FROM llm_request_snapshots") == 0


@pytest.mark.asyncio
async def test_whole_blob_payload_queued_by_the_previous_release_is_applied_by_the_worker():
    payload = _reference_payload(
        usage_event_key="queued",
        messages=_MESSAGES,
        tools=_TOOLS,
        params={"model": "m"},
        provider_request=_PROVIDER_REQUESTS["litellm_chat"],
    )
    await enqueue_outbox(HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, payload, apply_inline=False)
    assert await drain_outbox() == 1
    loaded = (await get_request_snapshots_by_usage_event_keys(["queued"]))["queued"]
    assert loaded.request_messages is not None and loaded.provider_request["model"] == "openai/gpt-5.4"
    assert await _scalar("SELECT request_manifest IS NULL FROM llm_request_snapshots") is True


@pytest.mark.asyncio
async def test_prompt_composition_estimates_manifest_and_whole_blob_rows_identically(manifest_writes):
    from agentflow_core.workers import prompt_composition_service as composition

    messages = [
        {"role": "system", "content": "Be helpful."},
        {"role": "user", "content": "Find my account."},
        {"role": "tool", "tool_call_id": "s", "content": "Found account 123."},
    ]
    assert await record_llm_request_snapshot(
        tenant_id=get_current_tenant(),
        context=SimpleNamespace(call_id="composition"),
        usage_event_key="manifest",
        messages=messages,
        tools=_TOOLS,
        params={"model": "openai/gpt-5.4"},
        provider_request={"model": "openai/gpt-5.4", "messages": messages},
    )
    await _drain()
    await _record_llm_request_snapshot(
        _reference_payload(
            usage_event_key="whole",
            messages=messages,
            tools=_TOOLS,
            params={"model": "openai/gpt-5.4"},
            provider_request=None,
        )
    )
    assert await composition.handle_prompt_composition("unused", {}) == {"processed": 2}
    db = await get_database()
    async with db.async_session_factory() as session:
        stored = dict(
            (await session.execute(sa.text("SELECT usage_event_key, prompt_composition FROM llm_request_snapshots")))
            .tuples()
            .all()
        )
    expected = composition.estimate_prompt_composition(model="openai/gpt-5.4", messages=messages, tools=_TOOLS)
    assert expected["status"] == "available"
    assert stored == {"manifest": expected, "whole": expected}


def test_sweep_slack_outlasts_every_unrecorded_reference():
    """A live reference is at most a touch interval, a run's trust window and the outbox retry horizon old."""
    policy = get_outbox_retry_policy(HANDLER_RECORD_LLM_REQUEST_SNAPSHOT)
    retry_horizon = sum(min(2**attempt, 3600) for attempt in range(1, policy.max_attempts))
    assert BLOB_TOUCH_INTERVAL + timedelta(seconds=RUN_BLOB_TTL_S + retry_horizon) < BLOB_REAP_SLACK


async def _age_blobs(days: int, where: str = "TRUE") -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                f"UPDATE llm_request_blobs SET last_referenced_at = now() - make_interval(days => :days) WHERE {where}"
            ),  # noqa: S608
            {"days": days},
        )
        await session.commit()


@pytest.mark.asyncio
async def test_reaper_deletes_only_blobs_unreferenced_past_retention_and_slack(manifest_writes):
    retention = 30
    for key, text in (("expired", "only in the expired call"), ("live", "only in the live call")):
        assert await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=SimpleNamespace(call_id=key),
            usage_event_key=key,
            messages=[{"role": "system", "content": "Shared."}, {"role": "user", "content": text}],
            tools=None,
            params={"model": "m"},
            provider_request={"model": "m", "messages": [{"role": "user", "content": text}]},
        )
    await _record_llm_request_snapshot(
        _reference_payload(
            usage_event_key="whole_live",
            messages=[{"role": "user", "content": "whole live"}],
            tools=None,
            params={"model": "m"},
            provider_request=None,
        )
    )
    await _drain()
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE llm_request_snapshots SET created_at = now() - interval '90 days' "
                "WHERE usage_event_key = 'expired'"
            )
        )
        await session.commit()
    before = await _blobs()
    # Unreferenced, but referenced too recently: within retention plus slack.
    await _age_blobs(retention + 1)
    result = await handle_llm_request_snapshot_reaper(os.environ["TENANT"], {"retention_days": retention})
    assert result["deleted_snapshots"] == 1 and result["deleted_blobs"] == 0
    # Past retention plus slack: only blobs no surviving snapshot references go.
    await _age_blobs(retention + BLOB_REAP_SLACK.days + 1)
    result = await handle_llm_request_snapshot_reaper(os.environ["TENANT"], {"retention_days": retention})
    after = await _blobs()
    expired_only = {blob_hash for blob_hash, content in before.items() if b"only in the expired call" in content}
    assert set(before) - set(after) == expired_only
    # The expired call's user message is one piece: its provider request element encodes to the same bytes. Its
    # skeleton and system prefix are shared with the live call.
    assert result["deleted_blobs"] == len(expired_only) == 1
    loaded = await get_request_snapshots_by_usage_event_keys(["live", "whole_live"])
    assert loaded["live"].request_messages[1]["content"] == "only in the live call"
    assert loaded["whole_live"].request_messages == [{"role": "user", "content": "whole live"}]


async def _stale_orphan(content: str) -> bytes:
    prepared = snapshot_service._prepare_capture(
        [{"role": "user", "content": content}],
        None,
        {"model": "m"},
        None,
        delegated=False,
        run=None,
        write_format=SNAPSHOT_FORMAT_MANIFEST,
    )
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await snapshot_service.upsert_request_blobs(session, prepared.blobs)
    await _age_blobs(400)
    return bytes.fromhex(prepared.payload["blob_hashes"][0])


@pytest.mark.asyncio
async def test_sweep_racing_a_capture_that_reuses_a_stale_blob_never_loses_it(manifest_writes):
    db = await get_database()
    reused = await _stale_orphan("reused content")
    sweep_params = {"days": 30, "slack_seconds": BLOB_REAP_SLACK.total_seconds(), "limit": 100}

    # The sweep claims the blob first: the capture waits for it, then inserts the content again.
    async with db.async_session_factory() as sweep:
        await sweep.begin()
        assert (await sweep.execute(_ORPHAN_LLM_REQUEST_BLOBS, sweep_params)).rowcount >= 1
        capture = asyncio.create_task(
            record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=SimpleNamespace(call_id="race"),
                usage_event_key="race_after_sweep",
                messages=[{"role": "user", "content": "reused content"}],
                tools=None,
                params={"model": "m"},
            )
        )
        await asyncio.sleep(0.5)
        assert not capture.done()
        await sweep.commit()
    assert await capture
    await _drain()
    assert (await get_request_snapshots_by_usage_event_keys(["race_after_sweep"]))["race_after_sweep"].request_messages

    # The capture refreshes the blob first: the sweep, before or after it commits, leaves the blob alone.
    await _age_blobs(400)
    async with db.async_session_factory() as writer:
        await writer.begin()
        prepared = snapshot_service._prepare_capture(
            [{"role": "user", "content": "reused content"}],
            None,
            {"model": "m"},
            None,
            delegated=False,
            run=None,
            write_format=SNAPSHOT_FORMAT_MANIFEST,
        )
        await snapshot_service.upsert_request_blobs(writer, prepared.blobs)
        async with db.async_session_factory() as sweep, sweep.begin():
            await sweep.execute(_ORPHAN_LLM_REQUEST_BLOBS, sweep_params)
        await writer.commit()
    async with db.async_session_factory() as sweep, sweep.begin():
        await sweep.execute(_ORPHAN_LLM_REQUEST_BLOBS, sweep_params)
    assert reused in await _blobs()


@pytest.mark.asyncio
async def test_sweep_plan_probes_every_reference_through_an_index():
    """With sequential scans priced out, every reference check must still be answerable from an index."""
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(sa.text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            row[0]
            for row in (
                await session.execute(
                    sa.text("EXPLAIN " + str(_ORPHAN_LLM_REQUEST_BLOBS)),
                    {"days": 30, "slack_seconds": BLOB_REAP_SLACK.total_seconds(), "limit": 1000},
                )
            ).all()
        )
    for index in (
        "llm_request_blobs_last_referenced_idx",
        "llm_request_snapshots_system_hash_idx",
        "llm_request_snapshots_tools_hash_idx",
        "llm_request_snapshots_provider_hash_idx",
        "llm_request_snapshots_whole_messages_hash_idx",
        "llm_request_snapshots_blob_hashes_idx",
    ):
        assert index in plan, plan
    assert "Seq Scan on llm_request_snapshots" not in plan, plan
