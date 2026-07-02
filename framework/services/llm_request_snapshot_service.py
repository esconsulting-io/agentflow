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
    system: list[dict[str, Any]]
    tools: Any | None
    messages_hash: str
    reconstructed_messages: list[dict[str, Any]]
    reconstructed_messages_hash: str
    messages_hash_matches: bool


async def _load_blobs(session: Any, blob_hashes: dict[str, Any]) -> dict[str, bytes]:
    requested = {label: bytes(blob_hash) for label, blob_hash in blob_hashes.items() if blob_hash is not None}
    if not requested:
        return {}
    where_sql = " OR ".join(f"hash = :{label}" for label in requested)
    result = await session.execute(
        sa.text(f"SELECT hash, content FROM llm_request_blobs WHERE {where_sql}"),
        requested,
    )
    rows = {bytes(row["hash"]): gzip.decompress(bytes(row["content"])) for row in result.mappings().all()}
    blobs: dict[str, bytes] = {}
    for label, blob_hash in requested.items():
        content = rows.get(blob_hash)
        if content is None:
            raise LookupError(f"llm_request_blobs row missing for hash {blob_hash.hex()}")
        blobs[label] = content
    return blobs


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

    from framework.agents.history_rebuilder import rebuild
    from framework.agents.message_seq import strip_seq_keys

    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            (
                await session.execute(
                    sa.text(
                        """
                    SELECT s.usage_event_key, s.call_id, s.system_hash, s.tools_hash,
                           s.messages_hash, s.params, s.created_at, u.conversation_id
                    FROM llm_request_snapshots s
                    LEFT JOIN llm_usage_events u ON u.usage_event_key = s.usage_event_key
                    WHERE s.call_id = :call_id
                    ORDER BY s.created_at DESC
                    LIMIT 1
                    """
                    ),
                    {"call_id": call_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        try:
            blobs = await _load_blobs(session, {"system": row["system_hash"], "tools": row["tools_hash"]})
            system = json.loads(blobs["system"])
            tools = json.loads(blobs["tools"]) if row["tools_hash"] is not None else None
        except LookupError as exc:
            logger.warning(
                f"LLM request snapshot blob missing for call_id={call_id}: {exc}",
                event="llm_request_snapshot.blob_missing",
                data={
                    "call_id": call_id,
                    "usage_event_key": row["usage_event_key"],
                    "error": str(exc),
                },
            )
            return None

    conversation_id = row["conversation_id"]
    history = strip_seq_keys(await rebuild(conversation_id)) if conversation_id else []
    reconstructed: list[dict[str, Any]] = [*system, *history]
    reconstructed_hash = _sha256(_canonical_bytes(reconstructed))
    stored_messages_hash = bytes(row["messages_hash"])

    return RequestSnapshot(
        usage_event_key=row["usage_event_key"],
        call_id=row["call_id"],
        conversation_id=conversation_id,
        created_at=row["created_at"],
        params=row["params"],
        system=system,
        tools=tools,
        messages_hash=stored_messages_hash.hex(),
        reconstructed_messages=reconstructed,
        reconstructed_messages_hash=reconstructed_hash.hex(),
        messages_hash_matches=reconstructed_hash == stored_messages_hash,
    )


__all__ = [
    "RequestSnapshot",
    "get_request_snapshot",
    "record_llm_request_snapshot",
]
