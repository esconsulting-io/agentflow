"""Durable LLM request-input snapshots.

AgentFlow persists model *outputs* (``conversation_parts``) and a per-call usage
row (``llm_usage_events``), but not the assembled *request* input. This module
captures, for every LLM call, the system/developer prefix as sent, the serialized
tool schema, and a hash of the agent-built message array before provider-specific
transport decorations, then enqueues them through the same outbox path the usage
event uses (``framework.services.outbox_service``) so capture is durable,
idempotent, and off the provider hot path.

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

import base64
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import json
import random
from typing import Any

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
    capture is disabled, sampled out, or has no tenant to write under.

    Telemetry must never break an LLM call, so enqueue failures are logged and
    swallowed — mirroring ``record_llm_usage_event``.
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

    call_id = getattr(context, "call_id", None)
    system_bytes = _canonical_bytes(_system_prefix_messages(messages))
    messages_bytes = _canonical_bytes(messages)

    payload: dict[str, Any] = {
        "usage_event_key": usage_event_key,
        "call_id": call_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "system_hash": _sha256(system_bytes).hex(),
        "messages_hash": _sha256(messages_bytes).hex(),
        "params": _redact_snapshot_value(params),
        "system_blob_b64": _compress_b64(system_bytes),
        "system_byte_size": len(system_bytes),
    }
    if tools:
        tools_bytes = _canonical_bytes(tools)
        payload["tools_hash"] = _sha256(tools_bytes).hex()
        payload["tools_blob_b64"] = _compress_b64(tools_bytes)
        payload["tools_byte_size"] = len(tools_bytes)

    try:
        async with tenant_context(tenant_id):
            await enqueue_outbox(HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, payload)
        return True
    except Exception as exc:  # noqa: BLE001 - snapshot telemetry must not break LLM calls
        logger.warning(
            f"Failed to enqueue LLM request snapshot for tenant={tenant_id} usage_event_key={usage_event_key}: {exc}",
            event="llm_request_snapshot.enqueue_failed",
            data={
                "tenant": tenant_id,
                "usage_event_key": usage_event_key,
                "call_id": call_id,
                "error": str(exc),
            },
        )
        return False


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
    messages_hash_matches: bool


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
    blob) are absent from the returned map, and a hash mismatch surfaces as
    ``messages_hash_matches=False`` (drift). Read-only; runs under the caller's
    tenant context.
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
                           s.messages_hash, s.params, s.created_at, u.conversation_id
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
        reconstructed_hash = _sha256(_canonical_bytes(reconstructed))
        stored_messages_hash = bytes(row["messages_hash"])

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
            messages_hash_matches=reconstructed_hash == stored_messages_hash,
        )
    return snapshots


async def get_request_snapshot(call_id: str) -> RequestSnapshot | None:
    """Load the most recent snapshot for ``call_id`` and verify it against parts.

    Fetches the snapshot row (joined to its usage event for ``conversation_id``),
    decompresses the stored system/developer prefix + tool blobs, rebuilds the conversation
    history from ``conversation_parts`` via the canonical ``HistoryRebuilder``,
    prepends the stored prefix, and re-hashes. A hash mismatch is
    surfaced as ``messages_hash_matches=False`` (drift) rather than an error.
    ``HistoryRebuilder`` returns the conversation as it exists now, so a match
    is only expected for calls whose conversation has not advanced beyond the
    snapshot boundary (or calls without a conversation). Read-only; runs under
    the caller's tenant context.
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
