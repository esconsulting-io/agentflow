"""Integration tests for durable LLM request-input snapshots.

Exercises the end-to-end contract against a real tenant Postgres:
- ``record_llm_request_snapshot`` -> outbox -> ``_record_llm_request_snapshot``
  writes one ``llm_request_snapshots`` row plus the content-addressed
  ``llm_request_blobs`` rows for the prompt prefix, exact messages, and tool schema.
- Content-addressed blob dedup: two snapshots sharing a prompt prefix store the
  prefix blob once (``ON CONFLICT (hash) DO NOTHING``).
- Snapshot rows are idempotent on ``usage_event_key`` (handler retry is a no-op).
- ``tools_hash`` is NULL for calls without tools.
- Redaction is applied before hashing/storing - secrets never reach a blob.
- The read path decompresses the prefix and exact message blobs and verifies
  the request without relying on mutable conversation history.

Runs against a disposable migrated tenant created by the shared integration
fixture, then clears only this module's tables before/after each test.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import gzip
import json
import os
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from agentflow_core.bundled.tools.basic.calculator import calculator
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.outbox_contract import HANDLER_RECORD_LLM_REQUEST_SNAPSHOT
from agentflow_core.outbox_service import enqueue_outbox
from agentflow_core.request_capture import (
    _redacted_canonical_bytes,
    _sha256,
    _system_prefix_messages,
    record_llm_request_snapshot,
)
from agentflow_core.request_snapshots.llm_request_snapshot_service import (
    get_request_snapshot,
    get_request_snapshots,
    get_request_snapshots_by_usage_event_keys,
)
from agentflow_core.workers.outbox_handlers import _record_llm_request_snapshot
from agentflow_core.workers.scheduled_job_handlers import handle_llm_request_snapshot_reaper
from tests.fixtures.request_snapshot_payloads import compress_b64
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
    truncate_exact_usage_events,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("processing_tenant"),
]


@pytest.fixture(autouse=True)
async def _cleanup_tables(processing_tenant):
    # The shared fixture guarantees this is a disposable, migrated tenant. These
    # tables are owned by this module's tests, so clear them between cases.
    db = await get_database()
    statements = (
        "DELETE FROM llm_request_snapshots",
        "DELETE FROM llm_request_blobs",
        "DELETE FROM persistence_outbox",
        "DELETE FROM llm_usage_events",
    )
    for _phase in ("before", "after"):
        async with db.async_session_factory() as session:
            for stmt in statements:
                await session.execute(sa.text(stmt))
            await truncate_exact_usage_events(session)
            await session.commit()
        if _phase == "before":
            yield


@pytest.fixture
def snapshot_writer():
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.execution.recording import ExecutionService
    from agentflow_core.execution.root_turn import hold_root_turn
    from agentflow_core.execution.root_turn_authority import bind_root_turn
    from tests.fixtures.principals import canonical_test_user_id

    @asynccontextmanager
    async def opened(call_id, *, parent_call_id=None):
        user_id = canonical_test_user_id("auth0|snapshot-writer")
        conversation = await ConversationService.create_conversation(owner_user_id=user_id, title="Snapshot fidelity")
        root = parent_call_id if parent_call_id is not None else call_id
        run = await ConversationService.create_run(
            conversation_id=conversation.id, root_call_id=root, user_id=user_id, message_id=None
        )
        async with hold_root_turn(
            tenant_id=get_current_tenant(), conversation_id=conversation.id, run_id=run.id
        ) as lease:
            with bind_root_turn(lease):
                if parent_call_id is not None:
                    await ExecutionService.start_execution_part(
                        call_id=call_id,
                        conversation_id=conversation.id,
                        tool_name="DefaultSubAgent",
                        part_type="sub_agent_request",
                        input_data={"task": "Snapshot context"},
                        parent_call_id=parent_call_id,
                        root_call_id=root,
                        seq=0,
                    )
                yield conversation.id
                await ConversationService.finalize_run(run.id, status="completed")

    return opened


def _payload(
    *,
    messages,
    tools=None,
    usage_event_key="usage_snap_1",
    call_id="call_snap_1",
    capture_reason=None,
    history_scope="conversation",
    params=None,
) -> dict:
    """Build a handler payload exactly as ``record_llm_request_snapshot`` would."""
    system_bytes = _redacted_canonical_bytes(_system_prefix_messages(messages))
    messages_bytes = _redacted_canonical_bytes(messages)
    payload = {
        "usage_event_key": usage_event_key,
        "conversation_id": None,
        "call_id": call_id,
        "system_hash": _sha256(system_bytes).hex(),
        "messages_hash": _sha256(messages_bytes).hex(),
        "messages_blob_b64": compress_b64(messages_bytes),
        "messages_byte_size": len(messages_bytes),
        "capture_reason": capture_reason,
        "history_scope": history_scope,
        "params": params if params is not None else {"model": "openai/gpt-5.4", "temperature": 1.0},
        "system_blob_b64": compress_b64(system_bytes),
        "system_byte_size": len(system_bytes),
    }
    if tools:
        tools_bytes = _redacted_canonical_bytes(tools)
        payload["tools_hash"] = _sha256(tools_bytes).hex()
        payload["tools_blob_b64"] = compress_b64(tools_bytes)
        payload["tools_byte_size"] = len(tools_bytes)
    return payload


async def _fetch_snapshots() -> list[dict]:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                "SELECT usage_event_key, call_id, system_hash, tools_hash, messages_hash, "
                "capture_reason, history_scope, provider_request_hash, params, created_at "
                "FROM llm_request_snapshots ORDER BY created_at ASC"
            )
        )
        return [dict(row) for row in result.mappings().all()]


async def _insert_usage_event(*, usage_event_key: str, call_id: str, conversation_id: str) -> None:
    """Seed the ``llm_usage_events`` row the read path joins to for ``conversation_id``."""
    db = await get_database()
    tenant_name = os.getenv("TENANT", "contoso")
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                INSERT INTO llm_usage_events (
                    tenant_name, principal_type, provider, model_name, pricing_version,
                    usage_event_key, call_id, conversation_id, success,
                    """
                + CANONICAL_USAGE_COLUMNS_SQL
                + """
                ) VALUES (
                    :tenant_name, 'human', 'openai', 'openai/gpt-5.4', 'test-pricing',
                    :usage_event_key, :call_id, :conversation_id, true,
                    """
                + CANONICAL_USAGE_VALUES_SQL
                + """
                )
                """
            ),
            {
                "tenant_name": tenant_name,
                "usage_event_key": usage_event_key,
                "call_id": call_id,
                "conversation_id": conversation_id,
                # Without a budget subject this row is fenced: a migrated
                # database has the canonical schema active from the start.
                **canonical_usage_params(tenant_name=tenant_name, created_at=None),
            },
        )
        await session.commit()


async def _count_blobs() -> int:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(sa.text("SELECT COUNT(*) FROM llm_request_blobs"))
        return int(result.scalar_one())


class TestRecordLlmRequestSnapshotHandler:
    """Whole-blob payloads, as the previous release enqueues them, applied by this release's handler."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_tools", [False, True])
    async def test_direct_handler_writes_snapshot_and_blobs(self, with_tools):
        messages = [{"role": "system", "content": "Be helpful."}, {"role": "user", "content": "Hi"}]
        tools = [{"type": "function", "function": {"name": "search", "parameters": {}}}]
        payload = _payload(messages=messages, tools=tools if with_tools else None, capture_reason="verified")
        db = await get_database()
        blob_inserts = []

        def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
            if statement.startswith("INSERT INTO llm_request_blobs"):
                blob_inserts.append(statement)

        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
        try:
            await _record_llm_request_snapshot(payload)
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
        assert len(blob_inserts) == 1
        async with db.async_session_factory() as session:
            stored = (await session.execute(sa.text("SELECT hash, content, byte_size FROM llm_request_blobs"))).all()
        expected = {
            bytes.fromhex(payload[f"{kind}_hash"]): (
                base64.b64decode(payload[f"{kind}_blob_b64"]),
                payload[f"{kind}_byte_size"],
            )
            for kind in (["system", "messages", "tools"] if with_tools else ["system", "messages"])
        }
        assert {row.hash: (row.content, row.byte_size) for row in stored} == expected
        assert all(len(gzip.decompress(row.content)) == row.byte_size for row in stored)

        rows = await _fetch_snapshots()
        assert len(rows) == 1
        row = rows[0]
        assert row["usage_event_key"] == "usage_snap_1"
        assert row["call_id"] == "call_snap_1"
        assert row["system_hash"] is not None
        assert row["tools_hash"] == (bytes.fromhex(payload["tools_hash"]) if with_tools else None)
        assert row["params"] == {"model": "openai/gpt-5.4", "temperature": 1.0}
        assert row["capture_reason"] == "verified"
        assert row["history_scope"] == "conversation"
        # Prefix, exact messages, and tools blobs all landed.
        assert await _count_blobs() == (3 if with_tools else 2)

    @pytest.mark.asyncio
    async def test_no_tools_leaves_tools_hash_null_and_one_blob(self):
        messages = [{"role": "system", "content": "Be helpful."}, {"role": "user", "content": "Hi"}]
        await _record_llm_request_snapshot(_payload(messages=messages))

        rows = await _fetch_snapshots()
        assert len(rows) == 1
        assert rows[0]["tools_hash"] is None
        assert await _count_blobs() == 2

    @pytest.mark.asyncio
    async def test_shared_system_blob_is_deduped(self):
        shared_system = [{"role": "system", "content": "Be helpful."}]
        await _record_llm_request_snapshot(
            _payload(messages=[*shared_system, {"role": "user", "content": "A"}], usage_event_key="k1", call_id="c1")
        )
        await _record_llm_request_snapshot(
            _payload(messages=[*shared_system, {"role": "user", "content": "B"}], usage_event_key="k2", call_id="c2")
        )

        assert len(await _fetch_snapshots()) == 2
        # Two calls, identical prompt prefix, and distinct exact messages.
        assert await _count_blobs() == 3

    @pytest.mark.asyncio
    async def test_duplicate_usage_event_key_is_idempotent(self):
        messages = [{"role": "system", "content": "Be helpful."}, {"role": "user", "content": "Hi"}]
        payload = _payload(messages=messages, usage_event_key="usage_dupe")
        await _record_llm_request_snapshot(payload)
        await _record_llm_request_snapshot(payload)

        rows = await _fetch_snapshots()
        assert len(rows) == 1
        assert rows[0]["usage_event_key"] == "usage_dupe"

    @pytest.mark.asyncio
    async def test_missing_required_field_raises(self):
        payload = _payload(messages=[{"role": "system", "content": "x"}])
        del payload["system_blob_b64"]
        with pytest.raises(KeyError, match="missing required fields"):
            await _record_llm_request_snapshot(payload)
        assert await _fetch_snapshots() == []

    @pytest.mark.asyncio
    async def test_invalid_history_scope_raises(self):
        with pytest.raises(ValueError, match="history_scope has invalid value"):
            await _record_llm_request_snapshot(
                _payload(messages=[{"role": "system", "content": "x"}], history_scope="other")
            )
        assert await _fetch_snapshots() == []

    @pytest.mark.asyncio
    async def test_missing_blob_size_fields_raise_key_error(self):
        payload = _payload(
            messages=[{"role": "system", "content": "x"}],
            tools=[
                {
                    "type": "function",
                    "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}},
                }
            ],
        )
        del payload["system_byte_size"]
        with pytest.raises(KeyError, match="system_byte_size"):
            await _record_llm_request_snapshot(payload)

        payload = _payload(
            messages=[{"role": "system", "content": "x"}],
            tools=[
                {
                    "type": "function",
                    "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}},
                }
            ],
        )
        del payload["tools_byte_size"]
        with pytest.raises(KeyError, match="tools_byte_size"):
            await _record_llm_request_snapshot(payload)

        assert await _fetch_snapshots() == []

    @pytest.mark.asyncio
    async def test_native_retry_receipts_survive_outbox_apply_without_auth_or_pixels(
        self, monkeypatch, admitted_budget_context
    ):
        from tests.component.llm.test_native_request_provenance import exercise_native_request_provenance

        async def persist(kwargs):
            await record_llm_request_snapshot(
                **(kwargs | {"tenant_id": get_current_tenant(), "context": SimpleNamespace(call_id="native-pg")})
            )

        receipts, _wire = await exercise_native_request_provenance(
            "bedrock/anthropic.claude-sonnet-5-5", monkeypatch, persist=persist
        )
        await _drain_until_clear()
        loaded = await get_request_snapshots_by_usage_event_keys([key for key, _ in receipts])
        assert set(loaded) == {"native-attempt", "native-attempt:retry:2"}
        for key, params in receipts:
            assert loaded[key].provider_request == params["provider_request"]
            assert loaded[key].params["provider_request_representation"] == "native_http_json_request"
            assert loaded[key].call_id == "native-pg"
            serialized = json.dumps(loaded[key].provider_request)
            assert "opaque-signed-replay" in serialized
            assert "image_omitted" in serialized
            assert "private-api-key" not in serialized and "dW5pcXVlLXByaXZhdGUtcGl4ZWxz" not in serialized

    @pytest.mark.asyncio
    async def test_end_to_end_via_outbox_inline_apply(self):
        messages = [{"role": "system", "content": "Be helpful."}, {"role": "user", "content": "Hi"}]
        await enqueue_outbox(HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, _payload(messages=messages), apply_inline=True)

        db = await get_database()
        pending = None
        for _ in range(50):
            await asyncio.sleep(0.05)
            async with db.async_session_factory() as session:
                pending = int((await session.execute(sa.text("SELECT COUNT(*) FROM persistence_outbox"))).scalar_one())
            if pending == 0:
                break
        assert pending == 0
        assert len(await _fetch_snapshots()) == 1

    @pytest.mark.asyncio
    async def test_delegated_scope_is_persisted_and_read_without_legacy_marker(self, snapshot_writer):
        async with snapshot_writer("call_delegated_scope", parent_call_id="call_parent") as conversation_id:
            await _insert_usage_event(
                usage_event_key="usage_delegated_scope",
                call_id="call_delegated_scope",
                conversation_id=conversation_id,
            )
            await record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=SimpleNamespace(
                    call_id="call_delegated_scope",
                    parent_call_id="call_parent",
                    conversation_id=conversation_id,
                ),
                usage_event_key="usage_delegated_scope",
                messages=[
                    {"role": "system", "content": "Child system."},
                    {"role": "user", "content": "Delegated task."},
                ],
                tools=None,
                params={"model": "openai/gpt-5.4"},
            )
            await _drain_until_clear()

            snapshot = await get_request_snapshot("call_delegated_scope")
            assert snapshot is not None
            assert snapshot.history_scope == "delegated"
            assert "history_reconstruction" not in snapshot.params
            assert snapshot.reconstructed_messages == [{"role": "system", "content": "Child system."}]
            assert snapshot.fidelity == "unknown"

    @pytest.mark.asyncio
    async def test_conversation_call_outside_any_turn_records_no_snapshot(self):
        from agentflow_core.conversation_management.conversation_service import ConversationService
        from tests.fixtures.principals import canonical_test_user_id

        conversation = await ConversationService.create_conversation(
            owner_user_id=canonical_test_user_id("auth0|snapshot-title"), title="Untitled"
        )
        captured = await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=SimpleNamespace(call_id=f"title_{conversation.id}_abc", conversation_id=conversation.id),
            usage_event_key="usage_title_outside_turn",
            messages=[{"role": "system", "content": "Title this."}, {"role": "user", "content": "Hello"}],
            tools=None,
            params={"model": "openai/gpt-5.4-nano"},
        )

        assert captured is False
        db = await get_database()
        async with db.async_session_factory() as session:
            outbox = (await session.execute(sa.text("SELECT COUNT(*) FROM persistence_outbox"))).scalar_one()
        assert outbox == 0
        assert await _fetch_snapshots() == []

    @pytest.mark.asyncio
    async def test_legacy_delegated_marker_is_read_as_explicit_scope(self):
        await _insert_usage_event(
            usage_event_key="usage_legacy_scope",
            call_id="call_legacy_scope",
            conversation_id="conv_legacy_scope",
        )
        await _record_llm_request_snapshot(
            _payload(
                messages=[{"role": "system", "content": "Legacy child."}],
                usage_event_key="usage_legacy_scope",
                call_id="call_legacy_scope",
                history_scope=None,
                params={"model": "openai/gpt-5.4", "history_reconstruction": "scoped_unavailable"},
            )
        )

        snapshot = await get_request_snapshot("call_legacy_scope")
        assert snapshot is not None
        assert snapshot.history_scope == "delegated"


class TestRequestSnapshotRedaction:
    @pytest.mark.asyncio
    async def test_secret_is_redacted_before_storage(self):
        messages = [
            {"role": "system", "content": "Connect with api_key=fake-not-a-real-credential-value then proceed."},
            {"role": "user", "content": "go"},
        ]
        ctx = SimpleNamespace(call_id="call_redact")
        await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=ctx,
            usage_event_key="usage_redact",
            messages=messages,
            tools=None,
            params={"model": "openai/gpt-5.4"},
        )
        await _drain_until_clear()

        snapshot = await get_request_snapshot("call_redact")
        assert snapshot is not None
        system_text = " ".join(str(message.get("content")) for message in snapshot.system)
        assert "fake-not-a-real-credential-value" not in system_text
        assert "[REDACTED]" in system_text

    @pytest.mark.asyncio
    async def test_deep_params_are_not_truncated_by_diagnostic_redaction_bounds(self):
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "deep_contract",
                "schema": {
                    "type": "object",
                    "properties": {
                        "outer": {
                            "type": "object",
                            "properties": {
                                "middle": {
                                    "type": "object",
                                    "properties": {
                                        "inner": {
                                            "type": "object",
                                            "properties": {"value": {"type": "string"}},
                                            "required": ["value"],
                                        }
                                    },
                                }
                            },
                        }
                    },
                    "required": ["outer"],
                },
            },
        }

        ctx = SimpleNamespace(call_id="call_deep_params")
        await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=ctx,
            usage_event_key="usage_deep_params",
            messages=[{"role": "system", "content": "Return structured output."}],
            tools=None,
            params={"model": "openai/gpt-5.4", "response_format": response_format},
        )
        await _drain_until_clear()

        snapshot = await get_request_snapshot("call_deep_params")
        assert snapshot is not None
        assert snapshot.params["response_format"] == response_format

    @pytest.mark.asyncio
    async def test_calculator_tool_description_survives_snapshot_redaction(self):
        tool_schema = calculator.get().get_tool_definition()
        expected_tools_hash = _sha256(_redacted_canonical_bytes([tool_schema]))

        ctx = SimpleNamespace(call_id="call_calculator_schema")
        await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=ctx,
            usage_event_key="usage_calculator_schema",
            messages=[{"role": "system", "content": "Use tools when useful."}],
            tools=[tool_schema],
            params={"model": "openai/gpt-5.4"},
        )
        await _drain_until_clear()

        snapshot = await get_request_snapshot("call_calculator_schema")
        assert snapshot is not None
        assert snapshot.tools == [tool_schema]
        assert snapshot.tools[0]["function"]["description"] == (
            "Compute one arithmetic step exactly: number1 <operator> number2 for +, -, *, / or ^ (power), or the "
            "square root of number1 for sqrt. Returns 'Result: <value>'. For multi-step formulas, statistics or data, "
            "use python_analysis or python_stats instead. Errors (VALIDATION_ERROR): division by zero, square root of "
            "a negative number."
        )

        rows = await _fetch_snapshots()
        assert rows[0]["tools_hash"] == expected_tools_hash


class TestGetRequestSnapshotReadPath:
    @pytest.mark.asyncio
    async def test_system_only_reconstruction_matches(self):
        # No conversation_id (no usage event) means rebuilt history is empty, so a
        # system-only request reconstructs exactly and the hash matches.
        messages = [{"role": "system", "content": "Be helpful and concise."}]
        ctx = SimpleNamespace(call_id="call_match")
        await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=ctx,
            usage_event_key="usage_match",
            messages=messages,
            tools=None,
            params={"model": "openai/gpt-5.4"},
        )
        await _drain_until_clear()

        snapshot = await get_request_snapshot("call_match")
        assert snapshot is not None
        assert snapshot.conversation_id is None
        assert snapshot.system == [{"role": "system", "content": "Be helpful and concise."}]
        assert snapshot.capture_reason == "verified"
        assert snapshot.fidelity == "verified_at_capture"
        assert snapshot.reconstructed_messages == [{"role": "system", "content": "Be helpful and concise."}]

    @pytest.mark.asyncio
    async def test_developer_prefix_reconstruction_preserves_role(self):
        messages = [{"role": "developer", "content": "Use the tenant support style.", "name": "tenant_style"}]
        ctx = SimpleNamespace(call_id="call_developer_prefix")
        await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=ctx,
            usage_event_key="usage_developer_prefix",
            messages=messages,
            tools=None,
            params={"model": "openai/gpt-5.4"},
        )
        await _drain_until_clear()

        snapshot = await get_request_snapshot("call_developer_prefix")
        assert snapshot is not None
        assert snapshot.system == messages
        assert snapshot.capture_reason == "verified"
        assert snapshot.fidelity == "verified_at_capture"
        assert snapshot.reconstructed_messages == messages

    @pytest.mark.asyncio
    async def test_blobs_decompress_to_exact_original_content(self):
        # Round-trip the actual values (not just row counts): the system + tool
        # blobs must decompress to byte-for-byte the original content, and a
        # faithful reconstruction must verify against the stored messages_hash.
        system_prompt = "You are a precise analyst. Cite sources. Never speculate."
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "lookup_account",
                    "description": "Fetch an account by id.",
                    "parameters": {
                        "type": "object",
                        "properties": {"account_id": {"type": "string"}},
                        "required": ["account_id"],
                    },
                },
            }
        ]
        messages = [{"role": "system", "content": system_prompt}]
        ctx = SimpleNamespace(call_id="call_roundtrip")
        await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=ctx,
            usage_event_key="usage_roundtrip",
            messages=messages,
            tools=tools,
            params={"model": "openai/gpt-5.4", "temperature": 0.0},
        )
        await _drain_until_clear()

        snapshot = await get_request_snapshot("call_roundtrip")
        assert snapshot is not None
        # Prefix blob decompresses to the exact original system message.
        assert snapshot.system == [{"role": "system", "content": system_prompt}]
        # Tool blob decompresses to the exact original tool schema.
        assert snapshot.tools == tools
        assert snapshot.request_messages == messages
        assert snapshot.messages_hash_matches is True
        # messages_hash verifies against a faithful (system-only) reconstruction.
        assert snapshot.capture_reason == "verified"
        assert snapshot.fidelity == "verified_at_capture"
        assert snapshot.params == {"model": "openai/gpt-5.4", "temperature": 0.0}

    @pytest.mark.asyncio
    async def test_missing_user_turn_flags_mismatch_at_capture_and_preserves_exact_request(self):
        # A user message was sent but the capture-time rebuild (no conversation,
        # so no parts) cannot reproduce it: real drift caught at capture. The
        # exact request remains available for replay without persisted parts.
        messages = [
            {"role": "system", "content": "Be helpful."},
            {"role": "user", "content": "What is the capital of France?"},
        ]
        ctx = SimpleNamespace(call_id="call_drift")
        await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=ctx,
            usage_event_key="usage_drift",
            messages=messages,
            tools=None,
            params={"model": "openai/gpt-5.4"},
        )
        await _drain_until_clear()

        snapshot = await get_request_snapshot("call_drift")
        assert snapshot is not None
        assert snapshot.request_messages == messages
        assert snapshot.messages_hash_matches is False
        assert snapshot.capture_reason == "mismatch"
        assert snapshot.fidelity == "mismatch_at_capture"

    @pytest.mark.asyncio
    async def test_broken_rebuild_flips_verdict_to_mismatch_at_capture(self, monkeypatch, snapshot_writer):
        async with snapshot_writer("call_broken") as conversation_id:
            # An intentionally-broken rebuilder that drops the user turn must flip the
            # stored capture-time verdict to False (real drift), independent of the
            # read-path re-check.
            import agentflow_core.conversations.history_rebuilder as history_rebuilder

            async def _broken_rebuild(conversation_id, *args, **kwargs):
                return []  # drops every turn

            monkeypatch.setattr(history_rebuilder, "rebuild", _broken_rebuild)

            await _insert_usage_event(
                usage_event_key="usage_broken", call_id="call_broken", conversation_id=conversation_id
            )
            messages = [{"role": "system", "content": "Be helpful."}, {"role": "user", "content": "hello"}]
            await record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=SimpleNamespace(call_id="call_broken", conversation_id=conversation_id),
                usage_event_key="usage_broken",
                messages=messages,
                tools=None,
                params={"model": "openai/gpt-5.4"},
            )
            await _drain_until_clear()

            rows = await _fetch_snapshots()
            assert rows[0]["capture_reason"] == "mismatch"
            snapshot = await get_request_snapshot("call_broken")
            assert snapshot is not None
            assert snapshot.capture_reason == "mismatch"
            assert snapshot.fidelity == "mismatch_at_capture"

    @pytest.mark.asyncio
    async def test_advanced_conversation_reports_conversation_advanced(self, monkeypatch, snapshot_writer):
        async with snapshot_writer("call_adv") as conversation_id:
            # The rebuild reproduces the sent history at capture (verdict True), but by
            # read time the conversation has advanced, so the read-path re-check differs.
            # That is benign advancement, not drift.
            import agentflow_core.conversations.history_rebuilder as history_rebuilder

            sent_history = [{"role": "user", "content": "q1"}]
            advanced_history = [
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "q2"},
            ]
            calls = {"n": 0}

            async def _advancing_rebuild(conversation_id, *args, **kwargs):
                calls["n"] += 1
                return sent_history if calls["n"] == 1 else advanced_history

            monkeypatch.setattr(history_rebuilder, "rebuild", _advancing_rebuild)

            await _insert_usage_event(usage_event_key="usage_adv", call_id="call_adv", conversation_id=conversation_id)
            messages = [{"role": "system", "content": "Be helpful."}, *sent_history]
            await record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=SimpleNamespace(call_id="call_adv", conversation_id=conversation_id),
                usage_event_key="usage_adv",
                messages=messages,
                tools=None,
                params={"model": "openai/gpt-5.4"},
            )
            await _drain_until_clear()

            snapshot = await get_request_snapshot("call_adv")
            assert snapshot is not None
            assert snapshot.capture_reason == "verified"
            assert snapshot.fidelity == "conversation_advanced"

    @pytest.mark.asyncio
    async def test_unknown_call_id_returns_none(self):
        assert await get_request_snapshot("call_does_not_exist") is None

    @pytest.mark.asyncio
    async def test_missing_snapshot_blob_returns_none(self):
        await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=SimpleNamespace(call_id="call_missing_blob"),
            usage_event_key="usage_missing_blob",
            messages=[{"role": "system", "content": "This blob will disappear."}],
            tools=None,
            params={"model": "openai/gpt-5.4"},
        )
        await _drain_until_clear()

        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    """
                    DELETE FROM llm_request_blobs
                    WHERE hash = (
                        SELECT system_hash
                        FROM llm_request_snapshots
                        WHERE usage_event_key = 'usage_missing_blob'
                    )
                    """
                )
            )
            await session.commit()

        assert await get_request_snapshot("call_missing_blob") is None

    @pytest.mark.asyncio
    async def test_batch_load_returns_snapshot_per_present_call(self):
        # The batch loader resolves several calls in one pass and, like the
        # single-call form, omits calls that have no stored snapshot.
        for call_id, usage_key, prompt in (
            ("call_batch_a", "usage_batch_a", "Prompt A."),
            ("call_batch_b", "usage_batch_b", "Prompt B."),
        ):
            await record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=SimpleNamespace(call_id=call_id),
                usage_event_key=usage_key,
                messages=[{"role": "system", "content": prompt}],
                tools=None,
                params={"model": "openai/gpt-5.4"},
            )
        await _drain_until_clear()

        snapshots = await get_request_snapshots(["call_batch_a", "call_batch_b", "call_batch_missing"])

        assert set(snapshots) == {"call_batch_a", "call_batch_b"}
        assert snapshots["call_batch_a"].system == [{"role": "system", "content": "Prompt A."}]
        assert snapshots["call_batch_b"].system == [{"role": "system", "content": "Prompt B."}]

    @pytest.mark.asyncio
    async def test_usage_event_lookup_preserves_multiple_snapshots_for_one_call_id(self):
        for usage_event_key, provider_input in (
            ("usage_same_call_1", "first delta"),
            ("usage_same_call_2", "second delta"),
        ):
            await record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=SimpleNamespace(call_id="call_same_call"),
                usage_event_key=usage_event_key,
                messages=[{"role": "system", "content": "Prompt."}],
                tools=None,
                params={"model": "openai/gpt-5.4"},
                provider_request={"input": provider_input},
            )
        await _drain_until_clear()

        # Rows written before provider requests had their own blob store the redacted request inline.
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    """UPDATE llm_request_snapshots
                       SET provider_request_hash = NULL, blob_hashes = NULL, request_manifest = NULL,
                           params = params || '{"provider_request":{"input":"first delta"}}'::jsonb
                       WHERE usage_event_key = 'usage_same_call_1'"""
                )
            )
            await session.commit()

        snapshots = await get_request_snapshots_by_usage_event_keys(["usage_same_call_1", "usage_same_call_2"])

        assert set(snapshots) == {"usage_same_call_1", "usage_same_call_2"}
        assert snapshots["usage_same_call_1"].provider_request["input"] == "first delta"
        assert snapshots["usage_same_call_2"].provider_request["input"] == "second delta"


class TestSnapshotReaper:
    @pytest.mark.asyncio
    async def test_reaper_deletes_aged_snapshots_and_orphan_blobs_only(self):
        shared_system = [{"role": "system", "content": "Shared prompt."}]
        shared_params = {"provider_request": {"input": "shared redacted wire request"}}
        # Aged snapshot with a prefix blob also used by a fresh snapshot.
        await _record_llm_request_snapshot(
            _payload(
                messages=[*shared_system, {"role": "user", "content": "old"}],
                usage_event_key="k_old",
                call_id="c_old",
                params=shared_params,
            )
        )
        # Fresh snapshot sharing the same prefix blob.
        await _record_llm_request_snapshot(
            _payload(
                messages=[*shared_system, {"role": "user", "content": "new"}],
                usage_event_key="k_new",
                call_id="c_new",
                params=shared_params,
            )
        )
        # Aged snapshot whose prefix blob is referenced by nothing else (orphan after prune).
        await _record_llm_request_snapshot(
            _payload(
                messages=[{"role": "system", "content": "Lonely prompt."}, {"role": "user", "content": "x"}],
                usage_event_key="k_lonely",
                call_id="c_lonely",
                params={"provider_request": {"input": "aged private request"}},
            )
        )

        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE llm_request_snapshots SET created_at = now() - interval '90 days' "
                    "WHERE usage_event_key IN ('k_old', 'k_lonely')"
                )
            )
            # No blob has been referenced since the aged snapshots were written.
            await session.execute(
                sa.text("UPDATE llm_request_blobs SET last_referenced_at = now() - interval '90 days'")
            )
            await session.commit()

        stored = {row["usage_event_key"]: row for row in await _fetch_snapshots()}
        assert stored["k_old"]["provider_request_hash"] == stored["k_new"]["provider_request_hash"]
        assert all("provider_request" not in row["params"] for row in stored.values())
        result = await handle_llm_request_snapshot_reaper(os.environ["TENANT"], {"retention_days": 30})
        assert result == {"deleted_snapshots": 2, "deleted_blobs": 4, "backlog_may_remain": False}

        rows = await _fetch_snapshots()
        assert {r["usage_event_key"] for r in rows} == {"k_new"}
        assert await _count_blobs() == 3
        snapshot = await get_request_snapshot("c_new")
        assert snapshot is not None
        assert snapshot.provider_request == shared_params["provider_request"]


async def _drain_until_clear() -> None:
    db = await get_database()
    for _ in range(50):
        await asyncio.sleep(0.05)
        async with db.async_session_factory() as session:
            pending = int((await session.execute(sa.text("SELECT COUNT(*) FROM persistence_outbox"))).scalar_one())
        if pending == 0:
            return
    raise AssertionError("outbox did not drain")


@pytest.mark.asyncio
async def test_prompt_composition_backfills_snapshots_and_reports_only_authorized_text_coverage(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from agentflow_core.app.endpoints.usage_models import PromptCompositionDay
    from agentflow_core.workers import prompt_composition_service as composition

    messages = [
        {"role": "system", "content": "Be helpful."},
        {"role": "developer", "content": "Use the tools."},
        {"role": "user", "content": "<turn_context>Page context</turn_context>\nFind my account."},
        {"role": "assistant", "content": "Checking."},
        {"role": "tool", "tool_call_id": "search_1", "content": "Found account 123."},
    ]
    tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object", "properties": {}}}}]
    await _record_llm_request_snapshot(_payload(messages=messages, tools=tools, usage_event_key="composition_text"))
    await _record_llm_request_snapshot(
        _payload(
            messages=[{"role": "user", "content": [{"type": "image_omitted", "sha256": "redacted"}]}],
            usage_event_key="composition_media",
        )
    )
    monkeypatch.setattr(composition, "BATCH_SIZE", 1)
    assert await composition.handle_prompt_composition("unused", {}) == {"processed": 1}
    assert await composition.handle_prompt_composition("unused", {}) == {"processed": 1}
    assert await composition.handle_prompt_composition("unused", {}) == {"processed": 0}
    expected = composition.estimate_prompt_composition(model="openai/gpt-5.4", messages=messages, tools=tools)
    assert expected["system_tokens"] > 0 and expected["tool_tokens"] > 0 and expected["conversation_tokens"] > 0
    assert sum(expected[key] for key in ("system_tokens", "tool_tokens", "conversation_tokens")) == (
        composition.count_local_tokens(model="openai/gpt-5.4", messages=messages, tools=tools)
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        stored = (
            await session.execute(sa.text("SELECT usage_event_key, prompt_composition FROM llm_request_snapshots"))
        ).all()
        assert dict(stored) == {
            "composition_text": expected,
            "composition_media": {"version": 1, "status": "unavailable", "reason": "media_not_retained"},
        }
        # A compact temporary ledger isolates reporting predicates from unrelated billing admission contracts.
        await session.execute(
            sa.text("""CREATE TEMP TABLE llm_usage_events (
            id text, tenant_name text, created_at timestamptz DEFAULT now(), usage_event_key text,
            input_tokens bigint, attribution_subject_key text, budget_reporting_lineage jsonb DEFAULT '[]',
            metadata jsonb DEFAULT '{}'
        ) ON COMMIT DROP""")
        )
        await session.execute(
            sa.text("""INSERT INTO llm_usage_events
            (id,tenant_name,usage_event_key,input_tokens,attribution_subject_key,metadata) VALUES
            ('text','visible','composition_text',100,'selected','{}'),
            ('media','visible','composition_media',200,'selected','{}'),
            ('missing','visible','missing',300,'selected','{}'),
            ('embedding','visible','embedding',9999,'selected','{"operation":"embedding"}'),
            ('other-scope','visible','other-scope',9999,'other','{}'),
            ('other-tenant','other','other-tenant',9999,'selected','{}')""")
        )
        now = datetime.now(timezone.utc)
        rows = (
            (
                await session.execute(
                    composition.prompt_composition_query(" AND attribution_subject_key=ANY(CAST(:keys AS text[]))"),
                    {
                        "tenant": "visible",
                        "since": now - timedelta(days=1),
                        "until": now + timedelta(seconds=1),
                        "keys": ["selected"],
                    },
                )
            )
            .mappings()
            .all()
        )
        assert len(rows) == 1
        assert PromptCompositionDay(**rows[0]).model_dump() == {
            "date": now.strftime("%Y-%m-%d"),
            "requests": 3,
            "captured_requests": 2,
            "estimated_requests": 1,
            "pending_requests": 0,
            "input_tokens": 600,
            "covered_input_tokens": 100,
            **{key: expected[key] for key in ("system_tokens", "tool_tokens", "conversation_tokens")},
        }
