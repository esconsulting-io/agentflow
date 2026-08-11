"""Durable LLM request-input snapshots.

AgentFlow persists model *outputs* (``conversation_parts``) and a per-call usage
row (``llm_usage_events``), but not the assembled *request* input. This module
captures, for every root-level LLM call, the system/developer prefix as sent, the
serialized tool schema, and a hash of the agent-built message array before
provider-specific transport decorations, then enqueues them through the same
outbox path the usage event uses (``framework.services.outbox_service``) so
persistence is durable and idempotent; normal calls skip this debug-only work.

Storage is content-addressed (``llm_request_blobs``): the SHA-256 of the
redacted, canonically-serialized content keys gzip-compressed bytes, so the
near-identical prompt prefix and tool schema shared across the many calls in a
conversation are stored once. Message bodies are NOT stored — only
``messages_hash`` — because they already live in ``conversation_parts`` and are
reconstructed on read (see ``get_request_snapshot``).

Redaction (``framework.security.redaction.redact_value``) is applied before
hashing and before storing so secrets never land in a blob; bounds are widened
past the diagnostics defaults so real prompt content is hashed/stored in full
rather than truncated.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import json
import random
from typing import Any, Literal

import sqlalchemy as sa

from config.settings import LLM_REQUEST_SNAPSHOT_ENABLED, LLM_REQUEST_SNAPSHOT_SAMPLE_RATE
from framework.database.connection import get_database, tenant_context
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import MessageRole, normalize_role
from framework.observability.request_debug import request_debug_capture
from framework.security.redaction import redact_value
from framework.services.outbox_handlers import HANDLER_RECORD_LLM_REQUEST_SNAPSHOT
from framework.services.outbox_service import enqueue_outbox

logger = get_logger()

# Widen the diagnostics-redaction bounds so a request snapshot stores the full
# (secret-stripped) prompt rather than the truncated form used for log lines.
# The redaction *logic* is unchanged — only the size ceilings move.
_REDACT_MAX_DEPTH = 64
_REDACT_MAX_ITEMS = 100_000
_REDACT_MAX_STRING = 1_000_000

# The capture-time rebuild is awaited before the (debug-gated) provider call, so
# bound it: a slow rebuild degrades the fidelity verdict to "unknown" rather than
# stalling the request. Normally a cache hit, well under this ceiling.
_CAPTURE_REBUILD_TIMEOUT_S = 5.0


def _redact_snapshot_value(value: Any) -> Any:
    return redact_value(
        value,
        max_depth=_REDACT_MAX_DEPTH,
        max_items=_REDACT_MAX_ITEMS,
        max_string=_REDACT_MAX_STRING,
    )


def _canonical_bytes(value: Any) -> bytes:
    """Redact, then serialize to deterministic UTF-8 bytes for hashing/storage.

    Key order is sorted so two structurally-equal payloads hash identically
    regardless of dict construction order; ``default=str`` keeps the serializer
    total over enum/datetime values that may appear in a message dict.
    """
    redacted = _redact_snapshot_value(value)
    return json.dumps(redacted, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _compress_b64(data: bytes) -> str:
    """gzip + base64 so the compressed blob rides the JSON outbox payload."""
    return base64.b64encode(gzip.compress(data, mtime=0)).decode("ascii")


def _system_prefix_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prefix_roles = {MessageRole.SYSTEM.value, "developer"}
    prefix: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = normalize_role(message.get("role"))
        if role in prefix_roles:
            if "content" not in message:
                raise KeyError("content")
            prefix.append(dict(message))
    return prefix


def _reconstructed_hash(system: list[dict[str, Any]], history: list[dict[str, Any]]) -> bytes:
    """Hash of the ``[system prefix, rebuilt history]`` reconstruction.

    The single definition shared by the capture path (verify against the as-sent
    ``messages``) and the read path (verify against the stored ``messages_hash``)
    so the two can never diverge in how they canonicalize the reconstruction.
    """
    return _sha256(_canonical_bytes([*system, *history]))


async def _rebuild_matched_at_capture(
    *, conversation_id: str | None, system_prefix: list[dict[str, Any]], messages_hash: bytes
) -> bool | None:
    """Did the canonical ``HistoryRebuilder`` reproduce the history we are sending?

    Runs the same rebuild + reconstruction the read path uses, but *now* — while
    the conversation is still at the turn's boundary, which is the only moment the
    rebuilt history and the as-sent history are defined to agree. Returns the
    verdict (``True`` reproduced, ``False`` drift) so it can be stored on the row;
    ``None`` when the rebuild raised or timed out, so a rebuilder fault never
    drops the snapshot nor stalls the request. See ``record_llm_request_snapshot``
    for why this runs at capture rather than in the outbox handler.
    """
    try:
        from framework.agents.history_rebuilder import rebuild
        from framework.agents.message_seq import strip_seq_keys

        if not conversation_id:
            return _reconstructed_hash(system_prefix, []) == messages_hash
        rebuilt = await asyncio.wait_for(rebuild(conversation_id), timeout=_CAPTURE_REBUILD_TIMEOUT_S)
        return _reconstructed_hash(system_prefix, strip_seq_keys(rebuilt)) == messages_hash
    except Exception as exc:  # noqa: BLE001 - a rebuilder fault/timeout must not drop the snapshot
        logger.warning(
            f"Capture-time rebuild fidelity check failed for conversation_id={conversation_id}: {exc}",
            event="llm_request_snapshot.capture_rebuild_failed",
            data={"conversation_id": conversation_id, "error": str(exc)},
        )
        return None


async def record_llm_request_snapshot(
    *,
    tenant_id: str | None,
    context: Any | None,
    usage_event_key: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    params: dict[str, Any],
) -> bool:
    """Capture one request-input snapshot for the call identified by ``usage_event_key``.

    Hashes the (redacted) system/developer prefix, tool schema, and full message array;
    compresses the prefix + tool blobs; and enqueues a single outbox event that
    upserts the blobs and writes the snapshot row. Shares ``usage_event_key`` /
    ``call_id`` with the usage event so the two join. Returns ``False`` when
    capture is disabled, sampled out, has no tenant to write under, or the call
    is delegated and cannot be reconstructed from root history.

    Runs the canonical ``HistoryRebuilder`` here — at capture — and stores the
    boolean verdict (``rebuild_hash_matched_at_capture``) in the enqueued payload.
    The verdict is computed here rather than in the outbox handler on purpose: the
    handler is drained by a background worker that runs *after* the turn's output
    parts are committed, so a rebuild there would see the advanced conversation
    and reproduce the exact stale-comparison failure this check exists to remove.
    For the same reason the caller ``await``\\s this function *before* dispatching
    the provider request rather than deferring it: the boundary rebuild must
    observe the conversation before this turn commits its output parts, and only
    a synchronous read guarantees that ordering. Capture is gated on the
    request-scoped debug flag, so this synchronous work is confined to debug /
    Agent Lab requests; every normal turn returns at the gate below. Root-level
    rebuild is cache-served for the turn that just assembled the request, so the
    extra rebuild is cheap. Delegated calls are skipped because their scoped
    history contract is not persisted by this root-history snapshot schema.

    Telemetry must never break an LLM call, so all capture work is wrapped and
    failures are logged and swallowed — mirroring ``record_llm_usage_event``.
    """
    if not LLM_REQUEST_SNAPSHOT_ENABLED:
        return False
    # Capture only when the originating request opted into debug (or is an Agent
    # Lab child lane); the handler sets this request-scoped flag and it is
    # inherited by the detached run + sub-agent tasks. Off-turn/background calls
    # run without it set and default False, so they snapshot nothing.
    if not request_debug_capture.get():
        return False
    if not tenant_id:
        return False
    if not usage_event_key:
        raise ValueError("record_llm_request_snapshot requires a non-empty usage_event_key")
    if LLM_REQUEST_SNAPSHOT_SAMPLE_RATE < 1.0 and random.random() >= LLM_REQUEST_SNAPSHOT_SAMPLE_RATE:
        return False

    # A delegated request is assembled from sub-agent-scoped history, while the
    # snapshot row can only be reconstructed from root history. Do not persist a
    # row whose reconstructed_messages would be wrong; add an explicit scoped
    # replay contract before supporting delegated snapshots.
    if getattr(context, "parent_call_id", None) is not None:
        return False

    call_id = getattr(context, "call_id", None)
    conversation_id = getattr(context, "conversation_id", None)

    try:
        system_prefix = _system_prefix_messages(messages)
        system_bytes = _canonical_bytes(system_prefix)
        messages_bytes = _canonical_bytes(messages)
        messages_hash = _sha256(messages_bytes)

        rebuild_hash_matched_at_capture = await _rebuild_matched_at_capture(
            conversation_id=conversation_id, system_prefix=system_prefix, messages_hash=messages_hash
        )

        payload: dict[str, Any] = {
            "usage_event_key": usage_event_key,
            "call_id": call_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "system_hash": _sha256(system_bytes).hex(),
            "messages_hash": messages_hash.hex(),
            "rebuild_hash_matched_at_capture": rebuild_hash_matched_at_capture,
            "params": _redact_snapshot_value(params),
            "system_blob_b64": _compress_b64(system_bytes),
            "system_byte_size": len(system_bytes),
        }
        if tools:
            tools_bytes = _canonical_bytes(tools)
            payload["tools_hash"] = _sha256(tools_bytes).hex()
            payload["tools_blob_b64"] = _compress_b64(tools_bytes)
            payload["tools_byte_size"] = len(tools_bytes)

        async with tenant_context(tenant_id):
            await enqueue_outbox(HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, payload)
        return True
    except Exception as exc:  # noqa: BLE001 - snapshot telemetry must not break LLM calls
        logger.warning(
            f"Failed to capture LLM request snapshot for tenant={tenant_id} usage_event_key={usage_event_key}: {exc}",
            event="llm_request_snapshot.capture_failed",
            data={
                "tenant": tenant_id,
                "usage_event_key": usage_event_key,
                "call_id": call_id,
                "error": str(exc),
            },
        )
        return False


# Request-snapshot fidelity, replacing the old bare
# ``messages_hash_matches`` boolean that read ``False`` for every completed turn:
#   verified_at_capture   - the capture-time rebuild reproduced the sent history
#                           (authoritative regression signal for HistoryRebuilder)
#                           and the current rebuild still matches (conversation has
#                           not advanced past the boundary).
#   conversation_advanced - non-authoritative: the capture-time rebuild matched
#                           but the current rebuild differs because the
#                           conversation has advanced. Benign, and NOT asserted
#                           drift.
#   mismatch_at_capture   - the capture-time rebuild did NOT reproduce the sent
#                           history: real drift caught at the moment the two were
#                           defined to agree.
#   unknown                - no capture-time proof exists, so the snapshot cannot
#                           make a fidelity claim. This includes legacy rows and
#                           capture-time rebuild failures/timeouts.
SnapshotFidelity = Literal["verified_at_capture", "conversation_advanced", "mismatch_at_capture", "unknown"]


@dataclass(frozen=True)
class RequestSnapshot:
    """A reconstructed request-input snapshot for the debug read path."""

    usage_event_key: str
    call_id: str | None
    conversation_id: str | None
    created_at: datetime
    params: dict[str, Any]
    system_hash: str
    tools_hash: str | None
    system: list[dict[str, Any]]
    tools: Any | None
    messages_hash: str
    reconstructed_messages: list[dict[str, Any]]
    reconstructed_messages_hash: str
    rebuild_hash_matched_at_capture: bool | None
    fidelity: SnapshotFidelity


async def _load_blobs_by_hashes(session: Any, hashes: set[bytes]) -> dict[bytes, bytes]:
    """Load and decompress content-addressed blobs for a set of hashes in one query.

    Blobs are content-addressed, so the shared system prefix and tool schema
    across a conversation's many calls collapse to a handful of distinct hashes;
    a single ``hash = ANY(...)`` fetch covers them all. A hash absent from the
    result is simply omitted from the returned map — the caller decides whether
    a given snapshot is unusable because one of its blobs is gone.
    """
    if not hashes:
        return {}
    result = await session.execute(
        sa.text("SELECT hash, content FROM llm_request_blobs WHERE hash = ANY(:hashes)"),
        {"hashes": [bytes(blob_hash) for blob_hash in hashes]},
    )
    return {bytes(row["hash"]): gzip.decompress(bytes(row["content"])) for row in result.mappings().all()}


async def get_request_snapshots(call_ids: Collection[str]) -> dict[str, RequestSnapshot]:
    """Batch form of ``get_request_snapshot``: the most-recent snapshot per call_id.

    Loads every requested call's latest snapshot row, deduplicates and fetches
    their content-addressed blobs, and rebuilds each distinct conversation's
    history once — a bounded number of queries regardless of how many calls a
    conversation holds, instead of the per-call round-trips a loop over
    ``get_request_snapshot`` would issue. Per-call semantics match
    ``get_request_snapshot``: calls with no stored snapshot (or with a missing
    blob) are absent from the returned map, and each snapshot carries the
    fidelity state derived from its stored capture-time verdict plus a
    live re-check (see ``_snapshot_fidelity``). Read-only; runs under the
    caller's tenant context.
    """
    unique_call_ids = {call_id for call_id in call_ids if call_id}
    if not unique_call_ids:
        return {}

    from framework.agents.history_rebuilder import rebuild
    from framework.agents.message_seq import strip_seq_keys

    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    sa.text(
                        """
                    SELECT DISTINCT ON (s.call_id)
                           s.usage_event_key, s.call_id, s.system_hash, s.tools_hash,
                           s.messages_hash, s.rebuild_hash_matched_at_capture,
                           s.params, s.created_at, u.conversation_id
                    FROM llm_request_snapshots s
                    LEFT JOIN llm_usage_events u ON u.usage_event_key = s.usage_event_key
                    WHERE s.call_id = ANY(:call_ids)
                    ORDER BY s.call_id, s.created_at DESC
                    """
                    ),
                    {"call_ids": list(unique_call_ids)},
                )
            )
            .mappings()
            .all()
        )
        if not rows:
            return {}

        wanted_hashes: set[bytes] = set()
        for row in rows:
            wanted_hashes.add(bytes(row["system_hash"]))
            if row["tools_hash"] is not None:
                wanted_hashes.add(bytes(row["tools_hash"]))
        blobs = await _load_blobs_by_hashes(session, wanted_hashes)

    histories: dict[str, list[dict[str, Any]]] = {}
    snapshots: dict[str, RequestSnapshot] = {}
    for row in rows:
        system_hash = bytes(row["system_hash"])
        tools_hash = bytes(row["tools_hash"]) if row["tools_hash"] is not None else None
        system_blob = blobs.get(system_hash)
        tools_blob = blobs.get(tools_hash) if tools_hash is not None else None
        if system_blob is None or (tools_hash is not None and tools_blob is None):
            logger.warning(
                f"LLM request snapshot blob missing for call_id={row['call_id']}",
                event="llm_request_snapshot.blob_missing",
                data={"call_id": row["call_id"], "usage_event_key": row["usage_event_key"]},
            )
            continue
        system = json.loads(system_blob)
        tools = json.loads(tools_blob) if tools_blob is not None else None

        conversation_id = row["conversation_id"]
        if conversation_id and conversation_id not in histories:
            histories[conversation_id] = strip_seq_keys(await rebuild(conversation_id))
        history = histories.get(conversation_id, []) if conversation_id else []
        reconstructed: list[dict[str, Any]] = [*system, *history]
        reconstructed_hash = _reconstructed_hash(system, history)
        stored_messages_hash = bytes(row["messages_hash"])
        matched_at_capture = row["rebuild_hash_matched_at_capture"]

        snapshots[row["call_id"]] = RequestSnapshot(
            usage_event_key=row["usage_event_key"],
            call_id=row["call_id"],
            conversation_id=conversation_id,
            created_at=row["created_at"],
            params=row["params"],
            system_hash=system_hash.hex(),
            tools_hash=tools_hash.hex() if tools_hash is not None else None,
            system=system,
            tools=tools,
            messages_hash=stored_messages_hash.hex(),
            reconstructed_messages=reconstructed,
            reconstructed_messages_hash=reconstructed_hash.hex(),
            rebuild_hash_matched_at_capture=matched_at_capture,
            fidelity=_snapshot_fidelity(
                matched_at_capture=matched_at_capture,
                matches_now=reconstructed_hash == stored_messages_hash,
            ),
        )
    return snapshots


def _snapshot_fidelity(*, matched_at_capture: bool | None, matches_now: bool) -> SnapshotFidelity:
    """Resolve fidelity from the stored capture verdict + a live re-check.

    The capture-time verdict is authoritative: a stored ``False`` is
    ``mismatch_at_capture`` regardless of what a rebuild says now, and only a
    stored ``True`` earns ``verified_at_capture`` (and only while the live rebuild
    still reproduces it — otherwise the conversation has advanced). A ``None``
    verdict (the capture-time rebuild could not run) carries no capture-time
    proof and is therefore ``unknown``; it must not be presented as evidence
    that the conversation advanced.
    """
    if matched_at_capture is False:
        return "mismatch_at_capture"
    if matched_at_capture is True and matches_now:
        return "verified_at_capture"
    if matched_at_capture is True:
        return "conversation_advanced"
    return "unknown"


async def get_request_snapshot(call_id: str) -> RequestSnapshot | None:
    """Load the most recent snapshot for ``call_id`` and verify it against parts.

    Fetches the snapshot row (joined to its usage event for ``conversation_id``),
    decompresses the stored system/developer prefix + tool blobs, rebuilds the conversation
    history from ``conversation_parts`` via the canonical ``HistoryRebuilder``,
    prepends the stored prefix, and re-hashes. The result carries a fidelity
    state: the stored capture-time verdict decides drift
    (``mismatch_at_capture``), and the live re-check separates a boundary that
    still reproduces (``verified_at_capture``) from a conversation that has since
    advanced (``conversation_advanced``, benign), or lacks enough proof
    (``unknown``). ``HistoryRebuilder`` returns
    the conversation as it exists now, so the live re-check matches only for
    calls whose conversation has not advanced beyond the snapshot boundary (or
    calls without a conversation). Read-only; runs under the caller's tenant
    context.
    """
    if not call_id:
        raise ValueError("get_request_snapshot requires a non-empty call_id")
    return (await get_request_snapshots((call_id,))).get(call_id)


__all__ = [
    "RequestSnapshot",
    "get_request_snapshot",
    "get_request_snapshots",
    "record_llm_request_snapshot",
]
