"""Integration tests for durable LLM request-input snapshots.

Exercises the end-to-end contract against a real tenant Postgres:
- ``record_llm_request_snapshot`` -> outbox -> ``_record_llm_request_snapshot``
  writes one ``llm_request_snapshots`` row plus the content-addressed
  ``llm_request_blobs`` rows for the prompt prefix and tool schema.
- Content-addressed blob dedup: two snapshots sharing a prompt prefix store the
  prefix blob once (``ON CONFLICT (hash) DO NOTHING``).
- Snapshot rows are idempotent on ``usage_event_key`` (handler retry is a no-op).
- ``tools_hash`` is NULL for calls without tools.
- Redaction is applied before hashing/storing - secrets never reach a blob.
- The read path decompresses the prefix blob and verifies the reconstructed
  message array against ``messages_hash`` (match vs. drift).

Mirrors ``test_outbox_llm_usage.py``: skipped when ``DATABASE_URL`` isn't
configured; truncates the target tables before/after each test for isolation.
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from framework.database.connection import get_database, set_current_tenant
from framework.observability.request_debug import request_debug_capture
from framework.services.llm_request_snapshot_service import (
    _canonical_bytes,
    _compress_b64,
    _sha256,
    _system_prefix_messages,
    get_request_snapshot,
    get_request_snapshots,
    record_llm_request_snapshot,
)
from framework.services.outbox_handlers import (
    HANDLER_RECORD_LLM_REQUEST_SNAPSHOT,
    _record_llm_request_snapshot,
)
from framework.services.outbox_service import enqueue_outbox
from framework.workers.scheduled_job_handlers import handle_llm_request_snapshot_reaper
from tools.basic.calculator import calculator

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(os.getenv("TENANT", "syncly"))
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
def _debug_capture_enabled():
    """These tests exercise the write path, so opt into debug capture.

    The recorder gates on the request-scoped ``request_debug_capture`` flag (set
    by the chat/direct-run handlers). Off-handler callers such as these tests
    must opt in explicitly or the recorder no-ops.
    """
    token = request_debug_capture.set(True)
    try:
        yield
    finally:
        request_debug_capture.reset(token)


@pytest.fixture(autouse=True)
async def _cleanup_tables():
    db = await get_database()
    statements = (
        "DELETE FROM llm_request_snapshots",
        "DELETE FROM llm_request_blobs",
        "DELETE FROM persistence_outbox",
    )
    for _phase in ("before", "after"):
        async with db.async_session_factory() as session:
            for stmt in statements:
                await session.execute(sa.text(stmt))
            await session.commit()
        if _phase == "before":
            yield


def _payload(*, messages, tools=None, usage_event_key="usage_snap_1", call_id="call_snap_1") -> dict:
    """Build a handler payload exactly as ``record_llm_request_snapshot`` would."""
    system_bytes = _canonical_bytes(_system_prefix_messages(messages))
    messages_bytes = _canonical_bytes(messages)
    payload = {
        "usage_event_key": usage_event_key,
        "call_id": call_id,
        "system_hash": _sha256(system_bytes).hex(),
        "messages_hash": _sha256(messages_bytes).hex(),
        "params": {"model": "openai/gpt-5.4", "temperature": 1.0},
        "system_blob_b64": _compress_b64(system_bytes),
        "system_byte_size": len(system_bytes),
    }
    if tools:
        tools_bytes = _canonical_bytes(tools)
        payload["tools_hash"] = _sha256(tools_bytes).hex()
        payload["tools_blob_b64"] = _compress_b64(tools_bytes)
        payload["tools_byte_size"] = len(tools_bytes)
    return payload


async def _fetch_snapshots() -> list[dict]:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                "SELECT usage_event_key, call_id, system_hash, tools_hash, messages_hash, params, created_at "
                "FROM llm_request_snapshots ORDER BY created_at ASC"
            )
        )
        return [dict(row) for row in result.mappings().all()]


async def _count_blobs() -> int:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(sa.text("SELECT COUNT(*) FROM llm_request_blobs"))
        return int(result.scalar_one())


class TestRecordLlmRequestSnapshotHandler:
    @pytest.mark.asyncio
    async def test_direct_handler_writes_snapshot_and_blobs(self):
        messages = [{"role": "system", "content": "Be helpful."}, {"role": "user", "content": "Hi"}]
        tools = [{"type": "function", "function": {"name": "search", "parameters": {}}}]
        await _record_llm_request_snapshot(_payload(messages=messages, tools=tools))

        rows = await _fetch_snapshots()
        assert len(rows) == 1
        row = rows[0]
        assert row["usage_event_key"] == "usage_snap_1"
        assert row["call_id"] == "call_snap_1"
        assert row["system_hash"] is not None
        assert row["tools_hash"] is not None
        assert row["params"] == {"model": "openai/gpt-5.4", "temperature": 1.0}
        # Prefix + tools blobs both landed.
        assert await _count_blobs() == 2

    @pytest.mark.asyncio
    async def test_no_tools_leaves_tools_hash_null_and_one_blob(self):
        messages = [{"role": "system", "content": "Be helpful."}, {"role": "user", "content": "Hi"}]
        await _record_llm_request_snapshot(_payload(messages=messages))

        rows = await _fetch_snapshots()
        assert len(rows) == 1
        assert rows[0]["tools_hash"] is None
        assert await _count_blobs() == 1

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
        # Two calls, identical prompt prefix, no tools -> exactly one blob.
        assert await _count_blobs() == 1

    @pytest.mark.asyncio
    async def test_stable_prefix_and_tools_hashes_match_across_consecutive_requests(self):
        system = {"role": "system", "content": "Stable system prefix."}
        tools = [{"type": "function", "function": {"name": "weather", "parameters": {"type": "object"}}}]
        first_messages = [system, {"role": "user", "content": "Average the weather."}]
        second_messages = [
            system,
            {"role": "user", "content": "Average the weather."},
            {"role": "assistant", "content": "I will check."},
            {"role": "tool", "tool_call_id": "call_weather", "content": '{"temp":72}'},
        ]

        await _record_llm_request_snapshot(
            _payload(messages=first_messages, tools=tools, usage_event_key="usage_first", call_id="call_first")
        )
        await _record_llm_request_snapshot(
            _payload(messages=second_messages, tools=tools, usage_event_key="usage_second", call_id="call_second")
        )

        first, second = await _fetch_snapshots()
        assert first["system_hash"] == second["system_hash"]
        assert first["tools_hash"] == second["tools_hash"]
        assert first["messages_hash"] != second["messages_hash"]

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


class TestRequestSnapshotRedaction:
    @pytest.mark.asyncio
    async def test_secret_is_redacted_before_storage(self):
        messages = [
            {"role": "system", "content": "Connect with api_key=fake-not-a-real-credential-value then proceed."},
            {"role": "user", "content": "go"},
        ]
        ctx = SimpleNamespace(call_id="call_redact")
        await record_llm_request_snapshot(
            tenant_id=os.getenv("TENANT", "syncly"),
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
            tenant_id=os.getenv("TENANT", "syncly"),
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
        tool_schema = calculator._tool.get_tool_definition()
        expected_tools_hash = _sha256(_canonical_bytes([tool_schema]))

        ctx = SimpleNamespace(call_id="call_calculator_schema")
        await record_llm_request_snapshot(
            tenant_id=os.getenv("TENANT", "syncly"),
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
            "Performs basic calculations with two numbers using standard mathematical operators"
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
            tenant_id=os.getenv("TENANT", "syncly"),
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
        assert snapshot.messages_hash_matches is True
        assert snapshot.reconstructed_messages == [{"role": "system", "content": "Be helpful and concise."}]

    @pytest.mark.asyncio
    async def test_developer_prefix_reconstruction_preserves_role(self):
        messages = [{"role": "developer", "content": "Use the tenant support style.", "name": "tenant_style"}]
        ctx = SimpleNamespace(call_id="call_developer_prefix")
        await record_llm_request_snapshot(
            tenant_id=os.getenv("TENANT", "syncly"),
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
        assert snapshot.messages_hash_matches is True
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
            tenant_id=os.getenv("TENANT", "syncly"),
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
        # messages_hash verifies against a faithful (system-only) reconstruction.
        assert snapshot.messages_hash_matches is True
        assert snapshot.params == {"model": "openai/gpt-5.4", "temperature": 0.0}

    @pytest.mark.asyncio
    async def test_missing_user_turn_flags_drift(self):
        # A user message was sent but cannot be reconstructed (no parts), so this is drift.
        messages = [
            {"role": "system", "content": "Be helpful."},
            {"role": "user", "content": "What is the capital of France?"},
        ]
        ctx = SimpleNamespace(call_id="call_drift")
        await record_llm_request_snapshot(
            tenant_id=os.getenv("TENANT", "syncly"),
            context=ctx,
            usage_event_key="usage_drift",
            messages=messages,
            tools=None,
            params={"model": "openai/gpt-5.4"},
        )
        await _drain_until_clear()

        snapshot = await get_request_snapshot("call_drift")
        assert snapshot is not None
        assert snapshot.messages_hash_matches is False

    @pytest.mark.asyncio
    async def test_unknown_call_id_returns_none(self):
        assert await get_request_snapshot("call_does_not_exist") is None

    @pytest.mark.asyncio
    async def test_missing_snapshot_blob_returns_none(self):
        await record_llm_request_snapshot(
            tenant_id=os.getenv("TENANT", "syncly"),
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
                tenant_id=os.getenv("TENANT", "syncly"),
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
    async def test_batch_load_empty_input_returns_empty(self):
        assert await get_request_snapshots([]) == {}


class TestSnapshotReaper:
    @pytest.mark.asyncio
    async def test_reaper_deletes_aged_snapshots_and_orphan_blobs_only(self):
        shared_system = [{"role": "system", "content": "Shared prompt."}]
        # Aged snapshot with a prefix blob also used by a fresh snapshot.
        await _record_llm_request_snapshot(
            _payload(
                messages=[*shared_system, {"role": "user", "content": "old"}], usage_event_key="k_old", call_id="c_old"
            )
        )
        # Fresh snapshot sharing the same prefix blob.
        await _record_llm_request_snapshot(
            _payload(
                messages=[*shared_system, {"role": "user", "content": "new"}], usage_event_key="k_new", call_id="c_new"
            )
        )
        # Aged snapshot whose prefix blob is referenced by nothing else (orphan after prune).
        await _record_llm_request_snapshot(
            _payload(
                messages=[{"role": "system", "content": "Lonely prompt."}, {"role": "user", "content": "x"}],
                usage_event_key="k_lonely",
                call_id="c_lonely",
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
            await session.commit()

        result = await handle_llm_request_snapshot_reaper("syncly", {"retention_days": 30})
        assert result == {"deleted_snapshots": 2, "deleted_blobs": 1}

        rows = await _fetch_snapshots()
        assert {r["usage_event_key"] for r in rows} == {"k_new"}
        # Shared blob survives (still referenced by k_new); lonely blob swept.
        assert await _count_blobs() == 1


async def _drain_until_clear() -> None:
    db = await get_database()
    for _ in range(50):
        await asyncio.sleep(0.05)
        async with db.async_session_factory() as session:
            pending = int((await session.execute(sa.text("SELECT COUNT(*) FROM persistence_outbox"))).scalar_one())
        if pending == 0:
            return
    raise AssertionError("outbox did not drain")
