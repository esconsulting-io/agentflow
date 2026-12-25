"""Request snapshot blob writes under concurrency, and the edge inputs the capture must survive, on real Postgres.

Each test names the production failure it detects:

- concurrent captures that share committed blobs (system prefix, tool schema) queue on each other's row locks
  before their provider calls, or fail while refreshing the same stale blobs;
- a capture's blobs stay stale because a concurrent refresh it relied on rolled back, so the sweep deletes them
  before the snapshot row is applied;
- a capture concurrent with an orphan-sweep batch waits past its bounded timeout, or blocks the call;
- a blob a sweep deletes just before the capture locks it is lost;
- the outbox apply checks a manifest's blobs and a sweep deletes one before the snapshot row commits;
- a parameter receipt that cannot be written loses the snapshot;
- a first capture with more pieces than one statement can bind is never stored;
- one malformed manifest stalls prompt composition for every row;
- NUL characters are stored differently from what each apply path documents;
- the encoded-piece cache holds far more process memory than its bound.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import tracemalloc
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.util import await_only

from agentflow_core import request_capture as snapshot_service
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.nested_leases import allow_nested_lease
from agentflow_core.database.outbox_contract import HANDLER_RECORD_LLM_REQUEST_SNAPSHOT
from agentflow_core.outbox_service import drain_outbox, enqueue_outbox
from agentflow_core.request_capture import (
    BLOB_REAP_SLACK,
    SNAPSHOT_FORMAT_MANIFEST,
    record_llm_request_snapshot,
    upsert_request_blobs,
)
from agentflow_core.request_snapshots.llm_request_snapshot_service import get_request_snapshots_by_usage_event_keys
from agentflow_core.workers.outbox_handlers import _record_llm_request_snapshot
from agentflow_core.workers.scheduled_job_handlers import _ORPHAN_LLM_REQUEST_BLOBS
from tests.integration import test_llm_request_snapshot_storage as storage

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("processing_tenant")]

# The storage module's fixtures: its table cleanup, conversation turns, and write-format selection.
_clean_tables = storage._clean_tables
conversation_turns = storage.conversation_turns
manifest_writes = storage.manifest_writes
write_format = storage.write_format
_drain = storage._drain
_scalar = storage._scalar

_SHARED_SYSTEM = {"role": "system", "content": "A shared system prompt. " * 50}
_SHARED_TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
_SWEEP = {"days": 30, "slack_seconds": BLOB_REAP_SLACK.total_seconds(), "limit": 1000}
# REQUEST_CAPTURE's lock bound, plus scheduling slack on a loaded machine.
_LOCK_BOUND_S = 1.0
_SLACK_S = 1.5


async def _capture(key: str, conversation_id: str | None, content: str, **kwargs) -> bool:
    return await record_llm_request_snapshot(
        tenant_id=get_current_tenant(),
        context=SimpleNamespace(call_id=key, conversation_id=conversation_id),
        usage_event_key=key,
        messages=[_SHARED_SYSTEM, {"role": "user", "content": content}],
        tools=_SHARED_TOOLS,
        params=kwargs.pop("params", {"model": "openai/gpt-5.4"}),
        provider_request={"model": "openai/gpt-5.4", "messages": [_SHARED_SYSTEM], "tools": _SHARED_TOOLS},
        **kwargs,
    )


async def _age_all_blobs(days: int) -> None:
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("UPDATE llm_request_blobs SET last_referenced_at = now() - make_interval(days => :days)"),
            {"days": days},
        )


def _prepared(content: str):
    return snapshot_service._prepare_capture(
        [{"role": "user", "content": content}],
        None,
        {"model": "m"},
        None,
        delegated=False,
        run=None,
        write_format=SNAPSHOT_FORMAT_MANIFEST,
    )


def _shared_capture_blobs():
    return snapshot_service._prepare_capture(
        [_SHARED_SYSTEM, {"role": "user", "content": "first"}],
        _SHARED_TOOLS,
        {"model": "openai/gpt-5.4"},
        {"model": "openai/gpt-5.4", "messages": [_SHARED_SYSTEM], "tools": _SHARED_TOOLS},
        delegated=False,
        run=None,
        write_format=SNAPSHOT_FORMAT_MANIFEST,
    ).blobs


@pytest.mark.asyncio
async def test_concurrent_captures_sharing_committed_blobs_do_not_wait_on_each_other(write_format):
    # Calls outside a turn have no run, so every capture writes all of its blobs rather than trusting a run's record.
    assert await _capture("first", None, "first")
    await _drain()
    db = await get_database()
    async with db.async_session_factory() as holder:
        await holder.begin()
        # An open writer referencing the same stored blobs, as a capture between its blob writes and its commit.
        await upsert_request_blobs(holder, _shared_capture_blobs())
        started = time.monotonic()
        captured = await asyncio.gather(*(_capture(f"concurrent_{index}", None, "first") for index in range(4)))
        elapsed = time.monotonic() - started
        await holder.commit()
    await _drain()
    assert captured == [True] * 4
    assert elapsed < _LOCK_BOUND_S
    loaded = await get_request_snapshots_by_usage_event_keys([f"concurrent_{index}" for index in range(4)])
    assert all(snapshot.request_messages[1]["content"] == "first" for snapshot in loaded.values())


@pytest.mark.asyncio
async def test_concurrent_captures_refreshing_the_same_stale_blobs_all_commit_and_refresh_them(write_format):
    assert await _capture("first", None, "first")
    await _drain()
    await _age_all_blobs(2)
    captured = await asyncio.gather(*(_capture(f"refresh_{index}", None, "first") for index in range(4)))
    await _drain()
    assert captured == [True] * 4
    assert (
        await _scalar("SELECT count(*) FROM llm_request_blobs WHERE last_referenced_at < now() - interval '1 day'") == 0
    )


@pytest.mark.asyncio
async def test_a_concurrent_refresh_that_rolls_back_does_not_leave_the_capture_s_blobs_to_the_sweep(
    manifest_writes, monkeypatch
):
    """The capture's own refresh must commit with its reference: another transaction's refresh may roll back."""
    monkeypatch.setattr(snapshot_service, "schedule_outbox_apply", lambda *_args: None)
    stale = _prepared("refreshed by a transaction that rolls back")
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await upsert_request_blobs(session, stale.blobs)
    await _age_all_blobs(400)
    async with db.async_session_factory() as refresher:
        await refresher.begin()
        # Transaction A refreshes the stale blobs and holds their no-key update locks, as a capture about to hit its
        # lock bound or an outbox apply about to fail does.
        await upsert_request_blobs(refresher, stale.blobs)
        capture = asyncio.create_task(
            record_llm_request_snapshot(
                tenant_id=get_current_tenant(),
                context=SimpleNamespace(call_id="after_rollback"),
                usage_event_key="after_rollback",
                messages=[{"role": "user", "content": "refreshed by a transaction that rolls back"}],
                tools=None,
                params={"model": "m"},
            )
        )
        await asyncio.wait({capture}, timeout=_LOCK_BOUND_S / 3)
        await refresher.rollback()
    assert await capture
    # Every blob in this tenant is the capture's.
    assert (
        await _scalar("SELECT count(*) FROM llm_request_blobs WHERE last_referenced_at < now() - interval '1 hour'")
        == 0
    )
    async with db.async_session_factory() as sweep, sweep.begin():
        assert (await sweep.execute(_ORPHAN_LLM_REQUEST_BLOBS, _SWEEP)).rowcount == 0
    assert await drain_outbox() == 1
    assert await _scalar("SELECT count(*) FROM persistence_outbox") == 0
    loaded = await get_request_snapshots_by_usage_event_keys(["after_rollback"])
    assert loaded["after_rollback"].request_messages == [
        {"role": "user", "content": "refreshed by a transaction that rolls back"}
    ]


@pytest.mark.asyncio
async def test_capture_behind_a_sweep_batch_never_waits_past_its_bound(conversation_turns, write_format):
    """A manifest capture writes blobs before dispatch, so it fails within its bound; a whole-blob capture writes
    none, and the outbox apply stores its blobs once the batch has committed."""
    async with conversation_turns("before") as conversation_id:
        assert await _capture("before", conversation_id, "reused")
        await _drain()
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(sa.text("DELETE FROM llm_request_snapshots"))
    await _age_all_blobs(400)
    async with conversation_turns("behind") as conversation_id:
        async with db.async_session_factory() as sweep:
            await sweep.begin()
            assert (await sweep.execute(_ORPHAN_LLM_REQUEST_BLOBS, _SWEEP)).rowcount >= 1
            started = time.monotonic()
            captured = await _capture("behind", conversation_id, "reused")
            elapsed = time.monotonic() - started
            await sweep.commit()
        assert elapsed < _LOCK_BOUND_S + _SLACK_S
        assert await _scalar("SELECT count(*) FROM llm_parameter_receipts WHERE usage_event_key='behind'") == 1
        if write_format == SNAPSHOT_FORMAT_MANIFEST:
            assert captured is False
            assert await _scalar("SELECT count(*) FROM persistence_outbox") == 0
        else:
            assert captured is True
            await _drain()
            loaded = await get_request_snapshots_by_usage_event_keys(["behind"])
            assert loaded["behind"].request_messages[1]["content"] == "reused"
    # Once the batch has committed, the same content is captured again from scratch.
    async with conversation_turns("after") as conversation_id:
        assert await _capture("after", conversation_id, "reused")
        await _drain()
    loaded = await get_request_snapshots_by_usage_event_keys(["after"])
    assert loaded["after"].request_messages[1]["content"] == "reused"


@pytest.mark.asyncio
async def test_blob_a_sweep_deletes_before_the_capture_locks_it_is_inserted_again(manifest_writes):
    stale = _prepared("swept in between")
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await upsert_request_blobs(session, stale.blobs)
    await _age_all_blobs(400)
    swept: list[int] = []

    async def sweep_now() -> None:
        with allow_nested_lease("a concurrent sweep batch, interleaved inside the capture's transaction"):
            async with db.async_session_factory() as sweep, sweep.begin():
                swept.append((await sweep.execute(_ORPHAN_LLM_REQUEST_BLOBS, _SWEEP)).rowcount)

    def between_insert_and_lock(_conn, _cursor, statement, *_args):
        if "FOR KEY SHARE" in statement and "last_referenced_at < now()" in statement and not swept:
            await_only(sweep_now())

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", between_insert_and_lock)
    try:
        assert await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=SimpleNamespace(call_id="in_between"),
            usage_event_key="in_between",
            messages=[{"role": "user", "content": "swept in between"}],
            tools=None,
            params={"model": "m"},
        )
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", between_insert_and_lock)
    await _drain()
    assert swept and swept[0] >= 1
    loaded = await get_request_snapshots_by_usage_event_keys(["in_between"])
    assert loaded["in_between"].request_messages == [{"role": "user", "content": "swept in between"}]


@pytest.mark.asyncio
async def test_apply_holds_its_blobs_against_a_sweep_until_the_snapshot_row_commits():
    prepared = _prepared("held by the apply")
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await upsert_request_blobs(session, prepared.blobs)
    await _age_all_blobs(400)
    payload = prepared.payload | {"usage_event_key": "held", "conversation_id": None, "call_id": "held"}
    async with db.async_session_factory() as apply:
        await apply.begin()
        await _record_llm_request_snapshot(payload, session=apply)
        async with db.async_session_factory() as sweep, sweep.begin():
            assert (await sweep.execute(_ORPHAN_LLM_REQUEST_BLOBS, _SWEEP)).rowcount == 0
        await apply.commit()
    async with db.async_session_factory() as sweep, sweep.begin():
        assert (await sweep.execute(_ORPHAN_LLM_REQUEST_BLOBS, _SWEEP)).rowcount == 0
    loaded = await get_request_snapshots_by_usage_event_keys(["held"])
    assert loaded["held"].request_messages == [{"role": "user", "content": "held by the apply"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["lock_timeout", "missing_model"])
async def test_receipt_that_cannot_be_written_does_not_lose_the_snapshot(conversation_turns, write_format, failure):
    db = await get_database()
    async with conversation_turns("receipt") as conversation_id:
        async with db.async_session_factory() as blocker:
            await blocker.begin()
            params = {"model": "openai/gpt-5.4"}
            if failure == "lock_timeout":
                # An uncommitted receipt for the same call: the capture's receipt insert waits on it past its bound.
                await blocker.execute(
                    sa.text(
                        "INSERT INTO llm_parameter_receipts (usage_event_key, conversation_id, call_id, model_id) "
                        "VALUES ('receipt', :conversation_id, 'receipt', 'openai/gpt-5.4')"
                    ),
                    {"conversation_id": conversation_id},
                )
            else:
                params = {"temperature": 0.1}
            assert await _capture("receipt", conversation_id, "receipt", params=params)
            await blocker.rollback()
        await _drain()
    loaded = await get_request_snapshots_by_usage_event_keys(["receipt"])
    assert loaded["receipt"].request_messages[1]["content"] == "receipt"


@pytest.mark.asyncio
async def test_first_capture_with_more_pieces_than_one_statement_binds_is_stored(manifest_writes):
    messages = [{"role": "user" if index % 2 else "assistant", "content": f"m{index}"} for index in range(12_000)]
    assert await record_llm_request_snapshot(
        tenant_id=get_current_tenant(),
        context=SimpleNamespace(call_id="long"),
        usage_event_key="long",
        messages=messages,
        tools=None,
        params={"model": "m"},
    )
    await _drain()
    loaded = await get_request_snapshots_by_usage_event_keys(["long"])
    assert loaded["long"].request_messages == messages
    assert await _scalar("SELECT count(*) FROM llm_request_blobs") >= 12_000


@pytest.mark.asyncio
async def test_one_malformed_manifest_is_estimated_unavailable_without_stalling_the_batch(manifest_writes):
    from agentflow_core.workers import prompt_composition_service as composition

    for key in ("good", "malformed"):
        assert await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=SimpleNamespace(call_id=key),
            usage_event_key=key,
            messages=[{"role": "user", "content": key}],
            tools=None,
            params={"model": "openai/gpt-5.4"},
        )
    await _drain()
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE llm_request_snapshots SET request_manifest = '{\"messages\": [7]}' "
                "WHERE usage_event_key = 'malformed'"
            )
        )
    assert await composition.handle_prompt_composition("unused", {}) == {"processed": 2}
    async with db.async_session_factory() as session:
        stored = dict(
            (await session.execute(sa.text("SELECT usage_event_key, prompt_composition FROM llm_request_snapshots")))
            .tuples()
            .all()
        )
    assert stored["malformed"] == {"version": 1, "status": "unavailable", "reason": "malformed_snapshot"}
    assert stored["good"]["status"] == "available"


@pytest.mark.asyncio
async def test_nul_characters_per_apply_path(conversation_turns, write_format):
    """NUL survives in blob-stored values; values the outbox payload carries as JSON are stored with U+FFFD.

    Messages and the tool schema are blobs in both formats. The whole-blob format carries the provider request
    inside the payload's ``params``, so its NUL is replaced like every other ``params`` value; the manifest format
    stores the provider request as blobs, so it keeps the NUL.
    """
    messages = [{"role": "system", "content": "S\x00ystem"}, {"role": "user", "content": "nul\x00here"}]
    async with conversation_turns("nul") as conversation_id:
        assert await record_llm_request_snapshot(
            tenant_id=get_current_tenant(),
            context=SimpleNamespace(call_id="nul", conversation_id=conversation_id),
            usage_event_key="nul",
            messages=messages,
            tools=[{"type": "function", "function": {"name": "t\x00ool"}}],
            params={"model": "openai/gpt-5.4", "user": "u\x00ser"},
            provider_request={"model": "openai/gpt-5.4", "messages": messages},
        )
        await _drain()
    snapshot = (await get_request_snapshots_by_usage_event_keys(["nul"]))["nul"]
    assert snapshot.request_messages == messages
    assert snapshot.system == messages[:1]
    assert snapshot.tools[0]["function"]["name"] == "t\x00ool"
    assert snapshot.params["user"] == "u�ser"
    sent = snapshot.provider_request["messages"][1]["content"]
    assert sent == ("nul\x00here" if write_format == SNAPSHOT_FORMAT_MANIFEST else "nul�here")


@pytest.mark.asyncio
async def test_whole_blob_payload_with_nul_is_applied_through_the_outbox():
    """A payload enqueued with NUL in its JSON values is applied, as the previous release's payloads are."""
    payload = storage._reference_payload(
        usage_event_key="queued_nul",
        messages=[{"role": "user", "content": "a\x00b"}],
        tools=None,
        params={"model": "m", "user": "u\x00"},
        provider_request={"model": "m", "input": "i\x00"},
    )
    await enqueue_outbox(HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, payload, apply_inline=False)
    await _drain_outbox_now()
    snapshot = (await get_request_snapshots_by_usage_event_keys(["queued_nul"]))["queued_nul"]
    assert snapshot.request_messages == [{"role": "user", "content": "a\x00b"}]
    assert snapshot.provider_request["input"] == "i�"


async def _drain_outbox_now() -> None:
    assert await drain_outbox() == 1


def test_piece_cache_bound_covers_the_memory_each_entry_holds():
    entries = 20_000
    cache = snapshot_service._PieceCache(1 << 40)
    contents = [b'{"role":"user","content":"%d"}' % index for index in range(entries)]
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for index, content in enumerate(contents):
            key = hashlib.sha256(b"key%d" % index).digest()
            cache.put(key, snapshot_service._Piece(hash=hashlib.sha256(content).digest(), content=content))
        held = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    # ``contents`` was allocated before tracing, so every traced byte is the cache's own per-entry cost.
    assert held / entries <= snapshot_service._PIECE_ENTRY_OVERHEAD_BYTES
    bounded = snapshot_service._PieceCache(1 << 20)
    for index, content in enumerate(contents):
        bounded.put(hashlib.sha256(b"key%d" % index).digest(), snapshot_service._Piece(hash=b"h" * 32, content=content))
    assert len(bounded) * snapshot_service._PIECE_ENTRY_OVERHEAD_BYTES <= 1 << 20


def test_blob_rows_bind_within_one_statement_limit():
    """Three bind parameters per row: a chunk of rows stays under asyncpg's 32767 parameters per statement."""
    assert snapshot_service._BLOB_INSERT_CHUNK * 3 < 32_767
