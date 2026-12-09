"""Durable LLM request-input snapshots.

AgentFlow persists model *outputs* (``conversation_parts``) and a per-call usage
row (``llm_usage_events``), but not the assembled *request* input. This module
captures, for every root-level LLM call, the system/developer prefix as sent, the
exact message array, and the serialized tool schema before provider-specific
transport decorations, then enqueues them through the same outbox path the usage
event uses (``framework.services.outbox_service``) so persistence is durable and
idempotent. Exact messages are retained so failed calls can be replayed without
relying on mutable conversation history.

Storage is content-addressed (``llm_request_blobs``): the SHA-256 of the
redacted, canonically-serialized content keys gzip-compressed bytes, so the
near-identical prompt prefix, message array, and tool schema shared across the
many calls in a conversation are stored once. The message hash remains the
logical link on the snapshot row.

Inline images are stored as references, never pixels
(``framework.vision.attachment_images.image_parts_as_references``): an uploaded image as the same
``attachment_image`` part history holds, any other image as its SHA-256 and media type. Both the stored message
array and the content-addressed provider request are stored this way.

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
from typing import TYPE_CHECKING, Any, Literal, TypedDict, get_args

import sqlalchemy as sa

from config.settings import LLM_REQUEST_SNAPSHOT_ENABLED
from framework.agents.message_seq import strip_seq_keys
from framework.artifacts.json_contract import canonical_json_bytes
from framework.database.connection import get_database, tenant_context
from framework.execution.root_turn_authority import current_root_turn
from framework.json_types import JsonObject
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import MessageRole, normalize_role
from framework.prompts.context_aggregation import replay_turn_content
from framework.security.redaction import redact_value
from framework.services.llm_parameter_receipts import retain_parameters
from framework.services.outbox_handler_names import HANDLER_RECORD_LLM_REQUEST_SNAPSHOT
from framework.services.outbox_service import enqueue_outbox
from framework.utils.db_session import session_scope
from framework.vision.attachment_images import image_parts_as_references

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


logger = get_logger()

# Widen the diagnostics-redaction bounds so a request snapshot stores the full
# (secret-stripped) prompt rather than the truncated form used for log lines.
# The redaction *logic* is unchanged — only the size ceilings move.
_REDACT_MAX_DEPTH = 64
_REDACT_MAX_ITEMS = 100_000
_REDACT_MAX_STRING = 1_000_000

# The capture-time rebuild is awaited before the provider call, so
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


def _redacted_canonical_bytes(value: Any) -> bytes:
    """Redact, then serialize to the canonical JSON byte form for hashing/storage.

    Redaction is this module's own concern; the encoding is the shared contract
    in ``framework/artifacts/json_contract.py``, so a stored snapshot and a
    memo digest canonicalize identically. ``coerce_unserializable`` is on
    because an enum or datetime can appear in a message dict and telemetry must
    not refuse to hash the request over it.
    """
    return canonical_json_bytes(_redact_snapshot_value(value), coerce_unserializable=True)


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


class RequestBlobValues(TypedDict):
    """One ``llm_request_blobs`` row: content-addressed gzip bytes and their uncompressed size."""

    hash: bytes
    content: bytes
    byte_size: int


def provider_request_blob(value: Any) -> RequestBlobValues:
    """Encode an already redacted provider request carried by the durable outbox."""
    content = canonical_json_bytes(value, coerce_unserializable=True)
    return {"hash": _sha256(content), "content": gzip.compress(content, mtime=0), "byte_size": len(content)}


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


def _has_non_prefix_system_message(messages: list[dict[str, Any]]) -> bool:
    """Return whether a system/developer message appears after conversation content."""
    prefix_roles = {MessageRole.SYSTEM.value, "developer"}
    saw_conversation_content = False
    for message in messages:
        if not isinstance(message, dict):
            continue
        if normalize_role(message.get("role")) in prefix_roles:
            if saw_conversation_content:
                return True
        else:
            saw_conversation_content = True
    return False


def _sends_a_window_no_root_rebuild_reproduces(messages: list[dict[str, Any]], *, history_windowed: bool) -> bool:
    """Return whether the sent array is a window the capture rebuild cannot match.

    The capture-time check compares ``[system prefix, rebuild(conversation)]``
    against the array being dispatched, so it is only defined when that array
    *is* the full root history at the turn boundary. Three shapes are not:

    * A turn-local system/developer message (request context, an active-turn
      reminder) is not a conversation part and so can never appear in a rebuild.
    * A checkpointed conversation is prepared with ``min_seq=covered_until_seq``
      and a synthesized summary prepended (``app.endpoints.chat_preparation``),
      so a *full* rebuild is a different window by construction and the hash can
      never match — which recorded a false ``mismatch_at_capture`` for every
      checkpointed conversation. Preparation reports that directly through
      ``history_windowed``; this used to be inferred by matching the summary
      envelope against the head of a message's ``content``, which silently
      missed every block-shaped (non-``str``) content and any change to the
      envelope. Rebuilding the checkpoint window here instead stays rejected:
      it would put a second copy of preparation's checkpoint resolution in a
      telemetry path, and the two would drift.
    * Any dispatch after the turn's first one — every tool-loop iteration, the
      forced-final message, an injected continuation — carries turn-local
      content past the user message. Comparing there also cost a full
      ``get_conversation_parts`` scan per iteration, because a delta window that
      splits a compare group forces the history cache into a full rebuild, and
      the whole rebuilt history was discarded after yielding one boolean.

    The boundary is exactly the array whose conversation content ends at the
    turn's user message, which is what preparation appends to the rebuilt
    history. An array that is only the system prefix carries no conversation
    content at all and stays comparable — it reconstructs against an empty
    history without reading anything.
    """
    if history_windowed or _has_non_prefix_system_message(messages):
        return True
    prefix_roles = {MessageRole.SYSTEM.value, "developer"}
    conversation_content = [
        message
        for message in messages
        if isinstance(message, dict) and normalize_role(message.get("role")) not in prefix_roles
    ]
    return bool(conversation_content) and (
        normalize_role(conversation_content[-1].get("role")) != MessageRole.USER.value
    )


def _replay_form_hash(messages: list[dict[str, Any]]) -> bytes:
    """Hash of ``messages`` with each user turn in the form history replays it.

    A turn's live input carries its attachments' extracted text; its replay defers those bodies to a manifest
    (``replay_turn_content``). Comparing a rebuild against the live bytes would report drift for every turn with
    an attachment, so both fidelity checks compare in replay form. Idempotent on already-replayed turns.
    """
    return _sha256(
        _redacted_canonical_bytes(
            [
                {**message, "content": replay_turn_content(message["content"])}
                if normalize_role(message.get("role")) == MessageRole.USER.value
                and isinstance(message.get("content"), str | list)
                else message
                for message in messages
            ]
        )
    )


def _reconstructed_hash(system: list[dict[str, Any]], history: list[dict[str, Any]]) -> bytes:
    """Hash of the ``[system prefix, rebuilt history]`` reconstruction.

    The single definition shared by the capture path (verify against the as-sent
    ``messages``) and the read path (verify against the stored ``messages_hash``)
    so the two can never diverge in how they canonicalize the reconstruction.
    """
    return _sha256(_redacted_canonical_bytes([*system, *history]))


# Why a capture-time rebuild verdict was, or was not, recorded.
#
# The stored value used to be a bare ``bool | None``, where ``None`` meant
# "no verdict" — and covered five unrelated situations at once: a delegated
# call, a provider-managed continuation, a checkpointed window, a mid-turn
# dispatch, and a rebuild that failed or timed out. Four of those are expected
# and one is a bug, so an operator looking at a row of NULLs could not tell
# whether anything was wrong. Recording the reason separates them.
#
#   verified       - the capture-time rebuild reproduced the sent history
#   mismatch       - it did not: real drift, caught at the one moment the
#                    rebuild and the as-sent array are defined to agree
#   delegated      - delegated history is scoped elsewhere, so no root-history
#                    claim is possible
#   continuation   - a provider-managed continuation sends only the new delta
#                    and lets the provider own the prior history
#   checkpointed   - preparation sent a checkpoint *window* rather than the
#                    full history, which a full rebuild cannot reproduce
#   mid_turn       - a dispatch carrying turn-local content past the user
#                    message (tool-loop iteration, forced final, injected
#                    continuation, turn-local system/developer message)
#   rebuild_error  - the capture-time rebuild raised or timed out. The only
#                    ACTIONABLE absence: it means the rebuilder is faulting.
CaptureReason = Literal[
    "verified",
    "mismatch",
    "delegated",
    "continuation",
    "checkpointed",
    "mid_turn",
    "rebuild_error",
]


async def _rebuild_capture_reason(
    *, conversation_id: str | None, system_prefix: list[dict[str, Any]], replay_hash: bytes
) -> CaptureReason:
    """Did the canonical ``HistoryRebuilder`` reproduce the history we are sending?

    Runs the same rebuild + reconstruction the read path uses, but *now* — while
    the conversation is still at the turn's boundary, which is the only moment the
    rebuilt history and the as-sent history are defined to agree. Returns
    ``verified``/``mismatch``, or ``rebuild_error`` when the rebuild raised or
    timed out, so a rebuilder fault never drops the snapshot nor stalls the
    request. See ``record_llm_request_snapshot`` for why this runs at capture
    rather than in the outbox handler.

    Only reached for the un-checkpointed root turn's first dispatch — see
    ``_sends_a_window_no_root_rebuild_reproduces`` for the windows that are
    turned away before getting here — which is the moment preparation just
    rebuilt this same conversation, so the rebuild is served from the history
    cache behind one conversation-cursor point read.
    """
    try:
        from framework.agents.history_rebuilder import rebuild  # noqa: PLC0415  # LAYER-1: cycle with history_rebuilder

        if not conversation_id:
            history = []
        else:
            rebuilt = await asyncio.wait_for(rebuild(conversation_id), timeout=_CAPTURE_REBUILD_TIMEOUT_S)
            history = strip_seq_keys(rebuilt)
        return (
            "verified"
            if await asyncio.to_thread(_reconstructed_hash, system_prefix, history) == replay_hash
            else "mismatch"
        )
    except Exception as exc:  # noqa: BLE001 - a rebuilder fault/timeout must not drop the snapshot
        logger.warning(
            f"Capture-time rebuild fidelity check failed for conversation_id={conversation_id}: {exc}",
            event="llm_request_snapshot.capture_rebuild_failed",
            data={"conversation_id": conversation_id, "error": str(exc)},
        )
        return "rebuild_error"


def _prepare_snapshot_content(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, params: dict[str, Any], *, delegated: bool
) -> tuple[dict[str, Any], list[dict[str, Any]], bytes | None]:
    """Build the durable payload off the event loop. Only a comparable root call needs a replay hash."""
    # Records name attachments instead of carrying their pixels; history stores the same references.
    messages = image_parts_as_references(messages)
    params = image_parts_as_references(params)
    system_prefix = _system_prefix_messages(messages)
    system_bytes = _redacted_canonical_bytes(system_prefix)
    messages_bytes = _redacted_canonical_bytes(messages)
    tools_bytes = _redacted_canonical_bytes(tools) if tools else None
    messages_hash = _sha256(messages_bytes)

    payload: dict[str, Any] = {
        "system_hash": _sha256(system_bytes).hex(),
        "messages_hash": messages_hash.hex(),
        "messages_blob_b64": _compress_b64(messages_bytes),
        "messages_byte_size": len(messages_bytes),
        "params": _redact_snapshot_value(params),
        "system_blob_b64": _compress_b64(system_bytes),
        "system_byte_size": len(system_bytes),
    }
    if tools_bytes is not None:
        payload["tools_hash"] = _sha256(tools_bytes).hex()
        payload["tools_blob_b64"] = _compress_b64(tools_bytes)
        payload["tools_byte_size"] = len(tools_bytes)

    if delegated:
        payload["capture_reason"] = "delegated"
    elif params.get("history_windowed") is True:
        payload["capture_reason"] = "checkpointed"
    elif _sends_a_window_no_root_rebuild_reproduces(messages, history_windowed=False):
        payload["capture_reason"] = "mid_turn"
    else:
        return payload, system_prefix, _replay_form_hash(messages)
    return payload, system_prefix, None


async def record_llm_request_snapshot(
    *,
    tenant_id: str | None,
    context: Any | None,
    usage_event_key: str,
    messages: list[JsonObject],
    tools: list[JsonObject] | None,
    params: JsonObject,
) -> bool:
    """Capture one request-input snapshot for the call identified by ``usage_event_key``.

    Hashes the (redacted) system/developer prefix, tool schema, and full message array;
    compresses the prefix, message, and tool blobs; and enqueues a single outbox event that
    upserts the blobs and writes the snapshot row. Shares ``usage_event_key`` /
    ``call_id`` with the usage event so the two join. Returns ``False`` when
    capture is disabled or there is no tenant to write under.

    The outbox row is committed before this returns, but applying it — the
    blob upserts plus the snapshot INSERT, half a dozen round trips — is
    deferred to a fire-and-forget task exactly as the sibling usage event
    does. Nothing on this request path reads the snapshot row back, so the
    caller only needs the durability the committed row already provides: a
    crash between enqueue and apply leaves the row for the outbox worker.

    Runs the canonical ``HistoryRebuilder`` here — at capture — and stores the
    resulting ``capture_reason`` in the enqueued payload, which is either a
    verdict (``verified``/``mismatch``) or the specific reason no verdict was
    possible. The verdict is computed here rather than in the outbox handler on purpose: the
    handler is drained by a background worker that runs *after* the turn's output
    parts are committed, so a rebuild there would see the advanced conversation
    and reproduce the exact stale-comparison failure this check exists to remove.
    For the same reason the caller ``await``\\s this function *before* dispatching
    the provider request rather than deferring it: the boundary rebuild must
    observe the conversation before this turn commits its output parts, and only
    a synchronous read guarantees that ordering.

    The rebuild runs only for the dispatch whose message array a root rebuild
    can actually reproduce — the first call of an un-checkpointed root turn,
    which preparation just rebuilt, so it is served from the history cache.
    Every other shape records no verdict (``fidelity="unknown"``) rather than a
    claim it cannot support: delegated history is scoped elsewhere, a
    provider-managed continuation sends only the new delta and lets the provider
    own the prior history, and the windows in
    ``_sends_a_window_no_root_rebuild_reproduces`` are not comparable to a full
    rebuild at all. All of them still persist the exact provider request.

    Telemetry must never break an LLM call, so all capture work is wrapped and
    failures are logged and swallowed — mirroring ``record_llm_usage_event``.
    """
    if not tenant_id:
        return False
    if not usage_event_key:
        raise ValueError("record_llm_request_snapshot requires a non-empty usage_event_key")
    # Sampling provenance has conversation retention, independently of diagnostic message snapshots.
    await retain_parameters(tenant_id=tenant_id, context=context, usage_event_key=usage_event_key, params=params)
    if not LLM_REQUEST_SNAPSHOT_ENABLED:
        return False
    call_id = getattr(context, "call_id", None)
    conversation_id = getattr(context, "conversation_id", None)
    # The writer modules import the LLM service, which imports this module.
    from framework.batch.job_store import current_job_claim  # noqa: PLC0415  # LAYER-1: cycle with batch.job_store

    if conversation_id is not None and current_root_turn() is None and current_job_claim() is None:
        # A conversation snapshot is written by the turn or claimed job that owns the conversation's
        # writer. Calls made outside any turn (title generation, topic labelling) own no writer and
        # record their usage event only.
        return False
    delegated = getattr(context, "parent_call_id", None) is not None

    try:
        payload, system_prefix, replay_hash = await asyncio.to_thread(
            _prepare_snapshot_content, messages, tools, params, delegated=delegated
        )
        if replay_hash is not None:
            payload["capture_reason"] = await _rebuild_capture_reason(
                conversation_id=conversation_id, system_prefix=system_prefix, replay_hash=replay_hash
            )
        payload.update(
            usage_event_key=usage_event_key,
            conversation_id=conversation_id,
            call_id=call_id,
            created_at=datetime.now(timezone.utc).isoformat(),
            history_scope="delegated" if delegated else "conversation",
        )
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
#                           make a fidelity claim. ``capture_reason`` says which
#                           of the several unrelated causes applied.
SnapshotFidelity = Literal["verified_at_capture", "conversation_advanced", "mismatch_at_capture", "unknown"]
HistoryScope = Literal["conversation", "delegated"]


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
    # ``None`` only for rows written before the reason was recorded.
    capture_reason: CaptureReason | None
    fidelity: SnapshotFidelity
    provider_request: Any | None = None
    history_scope: HistoryScope = "conversation"
    request_messages: list[dict[str, Any]] | None = None

    @property
    def messages_hash_matches(self) -> bool:
        """Whether the current conversation reconstruction matches the request."""
        return self.reconstructed_messages_hash == self.messages_hash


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


async def _get_request_snapshots(
    identifiers: Collection[str],
    *,
    lookup_column: Literal["call_id", "usage_event_key"],
    session: AsyncSession | None = None,
) -> dict[str, RequestSnapshot]:
    unique_identifiers = {identifier for identifier in identifiers if identifier}
    if not unique_identifiers:
        return {}

    if lookup_column == "call_id":
        select_modifier = "DISTINCT ON (s.call_id)"
        predicate = "s.call_id = ANY(:identifiers)"
        order_by = "ORDER BY s.call_id, s.created_at DESC"
    elif lookup_column == "usage_event_key":
        select_modifier = ""
        predicate = "s.usage_event_key = ANY(:identifiers)"
        order_by = "ORDER BY s.created_at DESC"
    else:
        raise ValueError(f"Unsupported request snapshot lookup column: {lookup_column}")

    from framework.agents.history_rebuilder import rebuild  # noqa: PLC0415  # LAYER-1: cycle with history_rebuilder

    db = await get_database()
    async with session_scope(db, session) as read_session:
        rows = (
            (
                await read_session.execute(
                    sa.text(
                        f"""
                    SELECT {select_modifier}
                           s.usage_event_key, s.call_id, s.system_hash, s.tools_hash,
                           s.messages_hash, s.provider_request_hash, s.capture_reason,
                           s.history_scope, s.params, s.created_at, u.conversation_id
                    FROM llm_request_snapshots s
                    LEFT JOIN llm_usage_events u ON u.usage_event_key = s.usage_event_key
                    WHERE {predicate}
                    {order_by}
                    """  # noqa: S608  # QRY-5[literal-fragment]: fragments are fixed literals chosen by the closed lookup_column branch above
                    ),
                    {"identifiers": list(unique_identifiers)},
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
            wanted_hashes.add(bytes(row["messages_hash"]))
            if row["provider_request_hash"] is not None:
                wanted_hashes.add(bytes(row["provider_request_hash"]))
            if row["tools_hash"] is not None:
                wanted_hashes.add(bytes(row["tools_hash"]))
        blobs = await _load_blobs_by_hashes(read_session, wanted_hashes)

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
        stored_messages_hash = bytes(row["messages_hash"])
        messages_blob = blobs.get(stored_messages_hash)
        request_messages = json.loads(messages_blob) if messages_blob is not None else None

        params = row["params"]
        if not isinstance(params, dict):
            raise TypeError(f"LLM request snapshot params must be an object, got {type(params).__name__}")
        if row["provider_request_hash"] is not None:
            provider_request = json.loads(blobs[bytes(row["provider_request_hash"])])
            # The public debug/replay contract also exposes this field in params.
            params = {**params, "provider_request": provider_request}
        else:
            provider_request = params.get("provider_request")
        history_scope = _history_scope(row["history_scope"], params)
        conversation_id = row["conversation_id"]
        scoped_history_unavailable = history_scope == "delegated"
        if conversation_id and not scoped_history_unavailable and conversation_id not in histories:
            histories[conversation_id] = strip_seq_keys(await rebuild(conversation_id))
        history = histories.get(conversation_id, []) if conversation_id and not scoped_history_unavailable else []
        reconstructed: list[dict[str, Any]] = [*system, *history]
        reconstructed_hash = _reconstructed_hash(system, history)
        stored_messages_hash = bytes(row["messages_hash"])
        capture_reason = _capture_reason(row["capture_reason"])

        snapshots[row[lookup_column]] = RequestSnapshot(
            usage_event_key=row["usage_event_key"],
            call_id=row["call_id"],
            conversation_id=conversation_id,
            created_at=row["created_at"],
            params=params,
            provider_request=provider_request,
            system_hash=system_hash.hex(),
            tools_hash=tools_hash.hex() if tools_hash is not None else None,
            system=system,
            tools=tools,
            messages_hash=stored_messages_hash.hex(),
            request_messages=request_messages,
            reconstructed_messages=reconstructed,
            reconstructed_messages_hash=reconstructed_hash.hex(),
            capture_reason=capture_reason,
            fidelity=_snapshot_fidelity(
                capture_reason=capture_reason,
                # A row without its message blob predates exact message capture; its stored hash is all there is.
                matches_now=reconstructed_hash
                == (_replay_form_hash(request_messages) if request_messages is not None else stored_messages_hash),
            ),
            history_scope=history_scope,
        )
    return snapshots


async def get_request_snapshots(call_ids: Collection[str]) -> dict[str, RequestSnapshot]:
    """Load the most-recent snapshot for each requested call ID."""
    return await _get_request_snapshots(call_ids, lookup_column="call_id")


async def get_request_snapshots_by_usage_event_keys(
    usage_event_keys: Collection[str],
) -> dict[str, RequestSnapshot]:
    """Load the snapshot belonging to each usage event key.

    Unlike the call-ID lookup, this preserves every provider request when one
    agent invocation emits multiple usage events with the same ``call_id``.
    """
    return await _get_request_snapshots(usage_event_keys, lookup_column="usage_event_key")


def _capture_reason(value: Any) -> CaptureReason | None:
    """Validate the stored reason; ``NULL`` is a row written before it existed."""
    if value is None:
        return None
    if value not in get_args(CaptureReason):
        raise ValueError(f"LLM request snapshot capture_reason has invalid value {value!r}")
    return value


def _history_scope(value: Any, params: dict[str, Any]) -> HistoryScope:
    """Resolve explicit scope, retaining compatibility with queued legacy rows."""
    if value is None:
        return "delegated" if params.get("history_reconstruction") == "scoped_unavailable" else "conversation"
    if value not in {"conversation", "delegated"}:
        raise ValueError(f"LLM request snapshot history_scope has invalid value {value!r}")
    return value


def _snapshot_fidelity(*, capture_reason: CaptureReason | None, matches_now: bool) -> SnapshotFidelity:
    """Resolve fidelity from the stored capture reason + a live re-check.

    The capture-time verdict is authoritative: a stored ``mismatch`` stays
    ``mismatch_at_capture`` regardless of what a rebuild says now, and only
    ``verified`` earns ``verified_at_capture`` (and only while the live rebuild
    still reproduces it — otherwise the conversation has advanced). Every other
    reason means no capture-time proof exists and is therefore ``unknown``; it
    must not be presented as evidence that the conversation advanced.
    """
    if capture_reason == "mismatch":
        return "mismatch_at_capture"
    if capture_reason == "verified":
        return "verified_at_capture" if matches_now else "conversation_advanced"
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
    The exact captured messages are exposed separately for replay; older rows
    without an exact message blob remain readable.
    """
    if not call_id:
        raise ValueError("get_request_snapshot requires a non-empty call_id")
    return (await get_request_snapshots((call_id,))).get(call_id)


__all__ = [
    "RequestSnapshot",
    "get_request_snapshot",
    "get_request_snapshots",
    "get_request_snapshots_by_usage_event_keys",
    "record_llm_request_snapshot",
]
