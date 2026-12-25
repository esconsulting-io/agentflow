"""Durable LLM request-input snapshots.

AgentFlow persists model *outputs* (``conversation_parts``) and a per-call usage
row (``llm_usage_events``), but not the assembled *request* input. This module
captures, for every root-level LLM call, the system/developer prefix as sent, the
exact message array, the serialized tool schema, and the provider request as
dispatched, so failed calls can be replayed without relying on mutable
conversation history.

Storage is content-addressed (``llm_request_blobs``): the SHA-256 of redacted,
canonically serialized content keys its gzip-compressed bytes. A snapshot row is
one of two formats, and every reader, the outbox handler, prompt composition and
the orphan sweep handle both:

* whole-blob (``SNAPSHOT_FORMAT_WHOLE_BLOBS``): the system prefix, the message
  array, the tool schema and the provider request are one blob each, and the
  outbox payload carries them;
* manifest (``SNAPSHOT_FORMAT_MANIFEST``): the row lists per-piece blobs that
  the capture committed itself, and the unit of storage is one *piece*:

* each element of the message array;
* each element of the provider request's message-like arrays (``messages``,
  ``input``, ``contents``, at the request root or under a native ``body``);
* the provider request's stable whole values (``system``, ``instructions``,
  ``systemInstruction``, ``tools``, ``toolConfig``), each as one piece;
* the remaining provider request (its *skeleton*, with those fields as ``null``);
* the system/developer prefix list and the tool schema list, each as one piece.

In the manifest format a message is stored once per tenant however many calls
resend it, and a tool-loop iteration writes only what it added. Each piece is encoded exactly as
its position in the whole value would have been encoded (the same redaction
bounds at the same depth), so reassembling a manifest returns the same values a
single whole-value blob would have.

``LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED`` selects the format captures
write; readers, the outbox handler, prompt composition and the orphan sweep
handle both. Capture runs before
the provider dispatch, in one transaction: the parameter receipt and the outbox
row, plus, for a manifest, the pieces this run has not already committed. The
outbox handler then writes the snapshot row (and a whole-blob payload's blobs).
A bounded cache keyed by content (never by object identity) skips re-encoding
pieces, and a per-run record skips re-sending pieces the run already committed.

Inline images are stored as references, never pixels
(``framework.file_inputs.attachment_images.image_parts_as_references``): an uploaded image as the same
``attachment_image`` part history holds, any other image as its SHA-256 and media type.

Redaction (``framework.security.redaction.redact_value``) is applied before
hashing and before storing so secrets never land in a blob; bounds are widened
past the diagnostics defaults so real prompt content is hashed/stored in full
rather than truncated. Provider requests are first scrubbed of credentials
(``framework.model_requests.provider_request.scrubbed_provider_value``).

Whole-blob rows (``request_manifest IS NULL``) store the message array and the
provider request as single blobs; readers reassemble both row kinds to the same values.
"""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import threading
import time
from typing import TYPE_CHECKING, Any, Literal, TypedDict

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, BYTEA, insert as pg_insert

from agentflow_core.artifacts.json_contract import canonical_json_bytes
from agentflow_core.config.settings import LLM_REQUEST_SNAPSHOT_ENABLED, settings
from agentflow_core.context.message_roles import MessageRole, normalize_role
from agentflow_core.context.turn_input import replay_turn_content
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.bounded_transaction import TimeoutProfile, apply_profile
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.job_control.job_claim import current_job_claim
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.migration_models import LLMRequestBlob
from agentflow_core.database.outbox_contract import HANDLER_RECORD_LLM_REQUEST_SNAPSHOT
from agentflow_core.file_inputs.attachment_images import image_parts_as_references, image_references_digest
from agentflow_core.model_requests.message_seq import strip_seq_keys
from agentflow_core.model_requests.parameters import record_parameters, retain_parameters
from agentflow_core.model_requests.provider_request import provider_request_snapshot, scrubbed_provider_value
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox_service import enqueue_outbox, schedule_outbox_apply
from agentflow_core.security.redaction import exception_log_data, redact_value
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject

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
CAPTURE_REBUILD_TIMEOUT_S = 5.0

# Outbox payload formats. A whole-blob payload carries every value as one compressed blob and has no
# ``snapshot_format`` key; a manifest payload references per-piece blobs its capture committed.
SNAPSHOT_FORMAT_WHOLE_BLOBS = 1
SNAPSHOT_FORMAT_MANIFEST = 2

# Provider request fields, relative to the request or its native ``body``, stored one piece per element and one
# piece per whole value respectively.
PROVIDER_ELEMENT_FIELDS = ("messages", "input", "contents")
PROVIDER_WHOLE_FIELDS = ("system", "instructions", "systemInstruction", "tools", "toolConfig")

# A reference refreshes ``llm_request_blobs.last_referenced_at`` once it is older than this, so a hot blob is
# rewritten at most once per interval.
BLOB_TOUCH_INTERVAL = timedelta(days=1)
# How long a run trusts that a piece it committed is still stored and need not be sent again.
RUN_BLOB_TTL_S = 3600.0
# The orphan sweep considers a blob only once it has not been referenced for the retention window plus this slack.
# Every live reference was made no later than ``last_referenced_at`` + ``BLOB_TOUCH_INTERVAL`` + ``RUN_BLOB_TTL_S``,
# and its snapshot row lands within the snapshot outbox retry horizon (about 68 minutes for 12 attempts), so the
# slack must exceed their sum; ``tests/integration/test_llm_request_snapshot_storage.py`` asserts it does.
BLOB_REAP_SLACK = timedelta(days=2)

_PIECE_CACHE_MAX_BYTES = 64 << 20
# Process memory one cache entry holds beyond its content bytes: the key, the piece and its hash, and the ordered
# dict slot. ``tests/integration/test_llm_request_snapshot_storage.py`` measures it and asserts this covers it.
_PIECE_ENTRY_OVERHEAD_BYTES = 512
_RUN_BLOB_MAX_ENTRIES = 200_000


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


def request_blob(content: bytes) -> RequestBlobValues:
    """Compress canonical bytes into the ``llm_request_blobs`` row that stores them."""
    return {"hash": _sha256(content), "content": gzip.compress(content, mtime=0), "byte_size": len(content)}


def _compress_b64(content: bytes) -> str:
    """gzip + base64, as a whole-blob payload carries each blob."""
    return base64.b64encode(gzip.compress(content, mtime=0)).decode("ascii")


def provider_request_blob(value: Any) -> RequestBlobValues:
    """Encode an already redacted provider request carried by a whole-blob outbox payload."""
    return request_blob(canonical_json_bytes(value, coerce_unserializable=True))


# Rows per multi-row blob INSERT: three bind parameters a row keeps every statement far below asyncpg's 32767.
_BLOB_INSERT_CHUNK = 2000

_HASHES = sa.bindparam("hashes", type_=ARRAY(BYTEA))
# Blobs already stored, share-locked on their key. Concurrent captures and applies hold that lock together, and it
# is compatible with a concurrent refresh, so none of them waits on another; the orphan sweep's
# ``FOR UPDATE SKIP LOCKED`` claim skips a locked blob until this transaction ends. A blob a sweep batch has
# already claimed is waited for and, once the batch commits, is no longer found. ``stale`` marks the blobs whose
# ``last_referenced_at`` needs refreshing.
_LOCK_STORED_BLOBS = sa.text(
    "SELECT hash, last_referenced_at < now() - CAST(:touch_interval AS interval) AS stale FROM llm_request_blobs "
    "WHERE hash = ANY(:hashes) ORDER BY hash FOR KEY SHARE"
).bindparams(_HASHES)
# A no-key update, which a key-share lock does not block. A blob another transaction is refreshing right now is waited
# for: that transaction may still roll back, and only this one's own refresh is known to commit with its reference.
# Rows are locked in hash order, so concurrent refreshes of the same blobs cannot deadlock.
_TOUCH_STALE_BLOBS = sa.text(
    "UPDATE llm_request_blobs b SET last_referenced_at = now() FROM ("
    "SELECT hash FROM llm_request_blobs WHERE hash = ANY(:hashes) ORDER BY hash FOR NO KEY UPDATE"
    ") stale WHERE b.hash = stale.hash"
).bindparams(_HASHES)


async def upsert_request_blobs(session: AsyncSession, blobs: Collection[RequestBlobValues]) -> None:
    """Store blobs for a reference this transaction is about to commit, without waiting on rows other writers share.

    Blobs already stored are share-locked on their key until this transaction ends, so the orphan sweep cannot
    delete them before the reference lands, and refreshed once older than ``BLOB_TOUCH_INTERVAL``. The rest are
    inserted. Concurrent captures referencing the same stored blobs never wait on each other, except while two of
    them refresh the same blob (at most once per blob per ``BLOB_TOUCH_INTERVAL``). A capture also waits on a sweep
    batch that claimed one of its blobs, or for the outcome of a concurrent first insert of the same content.
    """
    if not blobs:
        return
    rows = sorted({blob["hash"]: blob for blob in blobs}.values(), key=lambda blob: blob["hash"])
    stored = {
        bytes(row.hash): bool(row.stale)
        for row in await session.execute(
            _LOCK_STORED_BLOBS, {"hashes": [row["hash"] for row in rows], "touch_interval": BLOB_TOUCH_INTERVAL}
        )
    }
    new = [row for row in rows if row["hash"] not in stored]
    table = LLMRequestBlob.__table__
    for start in range(0, len(new), _BLOB_INSERT_CHUNK):
        # Content a concurrent capture inserts first is its row; the conflict waits only for that capture's outcome.
        await session.execute(
            pg_insert(table)
            .values(new[start : start + _BLOB_INSERT_CHUNK])
            .on_conflict_do_nothing(index_elements=["hash"])
        )
    stale = [blob_hash for blob_hash, is_stale in stored.items() if is_stale]
    if stale:
        await session.execute(_TOUCH_STALE_BLOBS, {"hashes": stale})


@dataclass(frozen=True)
class _Piece:
    """One encoded piece: its canonical bytes and their SHA-256."""

    hash: bytes
    content: bytes


class _PieceCache:
    """Encoded pieces keyed by the digest of their raw content and encoding context.

    Bounded by the memory its entries hold: each entry counts its content bytes plus ``_PIECE_ENTRY_OVERHEAD_BYTES``.
    """

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._bytes = 0
        self._entries: OrderedDict[bytes, _Piece] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: bytes) -> _Piece | None:
        with self._lock:
            piece = self._entries.get(key)
            if piece is not None:
                self._entries.move_to_end(key)
            return piece

    @staticmethod
    def _size(piece: _Piece) -> int:
        return len(piece.content) + _PIECE_ENTRY_OVERHEAD_BYTES

    def put(self, key: bytes, piece: _Piece) -> None:
        if self._size(piece) > self._max_bytes:
            return
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._bytes -= self._size(previous)
            self._entries[key] = piece
            self._bytes += self._size(piece)
            while self._bytes > self._max_bytes:
                _key, evicted = self._entries.popitem(last=False)
                self._bytes -= self._size(evicted)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0


class _RunBlobs:
    """Blob hashes a run committed, each trusted for ``RUN_BLOB_TTL_S`` after its commit."""

    def __init__(self, max_entries: int) -> None:
        self._max_entries = max_entries
        self._entries: OrderedDict[bytes, float] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _key(run: str, blob_hash: bytes) -> bytes:
        return hashlib.sha256(run.encode("utf-8") + b"\x00" + blob_hash).digest()

    def committed(self, run: str, blob_hash: bytes) -> bool:
        key = self._key(run, blob_hash)
        with self._lock:
            committed_at = self._entries.get(key)
            return committed_at is not None and time.monotonic() - committed_at < RUN_BLOB_TTL_S

    def remember(self, run: str, blob_hashes: Collection[bytes], committed_at: float) -> None:
        with self._lock:
            for blob_hash in blob_hashes:
                key = self._key(run, blob_hash)
                self._entries.pop(key, None)
                self._entries[key] = committed_at
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


# allow[ASYNC-3/module-global-state:locked-bounded-cache]: every mutation holds the cache lock; bounded by bytes
_PIECES = _PieceCache(_PIECE_CACHE_MAX_BYTES)
# allow[ASYNC-3/module-global-state:locked-bounded-cache]: every mutation holds the cache lock; bounded by entries
_RUN_BLOBS = _RunBlobs(_RUN_BLOB_MAX_ENTRIES)


def _encode_piece(value: Any, *, depth: int, scrub: bool, references: bool) -> bytes:
    """Encode ``value`` exactly as it is encoded at ``depth`` inside a whole redacted value.

    ``scrub`` removes provider credentials and ``references`` replaces inline images, each only for the values whose
    whole-value encoding applied it: messages take references, provider request values take both, and the tool
    schema takes neither.
    """
    if scrub:
        value = scrubbed_provider_value(value)
    if references:
        value = image_parts_as_references(value)
    redacted = redact_value(
        value,
        max_depth=_REDACT_MAX_DEPTH - depth,
        max_items=_REDACT_MAX_ITEMS,
        max_string=_REDACT_MAX_STRING,
    )
    return canonical_json_bytes(redacted, coerce_unserializable=True)


class _PieceEncoder:
    """Encode pieces for one capture, reusing earlier encodings of equal raw content."""

    def __init__(self) -> None:
        self._references = image_references_digest()

    def piece(self, value: Any, *, depth: int, scrub: bool, references: bool) -> _Piece:
        try:
            raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            # Not plain JSON (an SDK object, a cycle, a non-finite float): equal JSON text would not prove equal
            # encoding, so the piece is encoded without the cache.
            key = None
        else:
            context = b"%d:%d:%d:" % (depth, scrub, references)
            key = hashlib.sha256(context + self._references + hashlib.sha256(raw).digest()).digest()
            cached = _PIECES.get(key)
            if cached is not None:
                return cached
        content = _encode_piece(value, depth=depth, scrub=scrub, references=references)
        piece = _Piece(hash=_sha256(content), content=content)
        if key is not None:
            _PIECES.put(key, piece)
        return piece

    def elements(self, items: Sequence[Any], *, depth: int, scrub: bool, references: bool) -> list[_Piece]:
        """The pieces of a list at ``depth``: its encoded elements, then the redaction truncation marker if any."""
        pieces = [
            self.piece(item, depth=depth + 1, scrub=scrub, references=references) for item in items[:_REDACT_MAX_ITEMS]
        ]
        if len(items) > _REDACT_MAX_ITEMS:
            marker = canonical_json_bytes(f"<truncated {len(items) - _REDACT_MAX_ITEMS} items>")
            pieces.append(_Piece(hash=_sha256(marker), content=marker))
        return pieces


def _joined(pieces: Sequence[_Piece]) -> bytes:
    """Canonical bytes of the JSON array whose elements are ``pieces``."""
    return b"[" + b",".join(piece.content for piece in pieces) + b"]"


_PREFIX_ROLES = frozenset({MessageRole.SYSTEM.value, "developer"})


def _system_prefix_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prefix: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = normalize_role(message.get("role"))
        if role in _PREFIX_ROLES:
            if "content" not in message:
                raise KeyError("content")
            prefix.append(dict(message))
    return prefix


def _has_non_prefix_system_message(messages: list[dict[str, Any]]) -> bool:
    """Return whether a system/developer message appears after conversation content."""
    saw_conversation_content = False
    for message in messages:
        if not isinstance(message, dict):
            continue
        if normalize_role(message.get("role")) in _PREFIX_ROLES:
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
    conversation_content = [
        message
        for message in messages
        if isinstance(message, dict) and normalize_role(message.get("role")) not in _PREFIX_ROLES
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
        if not conversation_id:
            history = []
        else:
            rebuilt = await asyncio.wait_for(
                history_rebuilder.rebuild(conversation_id), timeout=CAPTURE_REBUILD_TIMEOUT_S
            )
            history = strip_seq_keys(rebuilt)
        return (
            "verified"
            if await asyncio.to_thread(_reconstructed_hash, system_prefix, history) == replay_hash
            else "mismatch"
        )
    except Exception as exc:  # noqa: BLE001 - a rebuilder fault/timeout must not drop the snapshot
        logger.warning(
            "Capture-time rebuild fidelity check failed",
            event="llm_request_snapshot.capture_rebuild_failed",
            data={"conversation_id": conversation_id, **exception_log_data(exc)},
            exc_info=True,
        )
        return "rebuild_error"


@dataclass(frozen=True)
class _ReplayCheck:
    """What a comparable root call compares the capture-time rebuild against."""

    system_prefix: list[dict[str, Any]]
    replay_hash: bytes


@dataclass(frozen=True)
class _PreparedCapture:
    """A capture ready to commit: its outbox payload and the blobs this run has not committed yet."""

    payload: dict[str, Any]
    blobs: list[RequestBlobValues]
    replay: _ReplayCheck | None


def _run_identity(tenant_id: str, lease: Any | None, claim: Any | None) -> str | None:
    """The run whose committed blobs a capture may trust: the root turn attempt, else the job claim, else none."""
    if lease is not None:
        authority = lease.authority
        return f"{tenant_id}:turn:{authority.owner_id}:{authority.generation}:{authority.attempt_id}"
    if claim is not None:
        return f"{tenant_id}:job:{claim.job_id}:{claim.token}:{claim.generation}"
    return None


def _whole_blob_payload(
    *,
    message_pieces: Sequence[_Piece],
    system_content: bytes,
    tools_piece: _Piece | None,
    params: dict[str, Any],
    provider_request: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The whole-blob payload: every value as one compressed blob, the provider request inside ``params``.

    Its blobs ride the payload and the outbox handler stores them with the row, so the capture writes no blob itself.
    """
    messages_content = _joined(message_pieces)
    payload: dict[str, Any] = {
        "system_hash": _sha256(system_content).hex(),
        "messages_hash": _sha256(messages_content).hex(),
        "messages_blob_b64": _compress_b64(messages_content),
        "messages_byte_size": len(messages_content),
        "system_blob_b64": _compress_b64(system_content),
        "system_byte_size": len(system_content),
    }
    if tools_piece is not None:
        payload["tools_hash"] = tools_piece.hash.hex()
        payload["tools_blob_b64"] = _compress_b64(tools_piece.content)
        payload["tools_byte_size"] = len(tools_piece.content)
    if provider_request is not None:
        params = {**params, "provider_request": provider_request_snapshot(provider_request)}
    payload["params"] = _redact_snapshot_value(image_parts_as_references(params))
    return payload


def _manifest_payload(
    *,
    encoder: _PieceEncoder,
    message_pieces: Sequence[_Piece],
    system_content: bytes,
    tools_piece: _Piece | None,
    params: dict[str, Any],
    provider_request: Mapping[str, Any] | None,
    run: str | None,
) -> tuple[dict[str, Any], list[RequestBlobValues]]:
    """The manifest payload and the blobs it references that ``run`` has not committed yet."""
    contents: dict[bytes, bytes] = {}
    blob_hashes: list[bytes] = []
    positions: dict[bytes, int] = {}

    def referenced(piece: _Piece) -> int:
        if piece.hash not in positions:
            positions[piece.hash] = len(blob_hashes)
            blob_hashes.append(piece.hash)
            contents[piece.hash] = piece.content
        return positions[piece.hash]

    messages_digest = hashlib.sha256(b"[")
    for position, piece in enumerate(message_pieces):
        if position:
            messages_digest.update(b",")
        messages_digest.update(piece.content)
    messages_digest.update(b"]")
    manifest_messages = [referenced(piece) for piece in message_pieces]

    system_hash = _sha256(system_content)
    contents[system_hash] = system_content
    payload: dict[str, Any] = {
        "snapshot_format": SNAPSHOT_FORMAT_MANIFEST,
        "system_hash": system_hash.hex(),
        "messages_hash": messages_digest.hexdigest(),
    }
    if tools_piece is not None:
        contents[tools_piece.hash] = tools_piece.content
        payload["tools_hash"] = tools_piece.hash.hex()

    manifest_provider: dict[str, Any] | None = None
    if provider_request is not None:
        # Copies along the decomposed paths only: the caller dispatches ``provider_request`` after this returns.
        skeleton = dict(provider_request)
        base: dict[str, Any] = skeleton
        base_path: list[str] = []
        if isinstance(skeleton.get("body"), dict):
            base = dict(skeleton["body"])
            skeleton["body"] = base
            base_path = ["body"]
        # The request sits at depth 1 of the redacted params a whole-blob payload stores it inside.
        field_depth = 2 + len(base_path)
        parts: list[dict[str, Any]] = []
        for field in PROVIDER_ELEMENT_FIELDS:
            value = base.get(field)
            if isinstance(value, list | tuple):
                pieces = encoder.elements(value, depth=field_depth, scrub=True, references=True)
                parts.append({"path": [*base_path, field], "elements": [referenced(piece) for piece in pieces]})
                base[field] = None
        for field in PROVIDER_WHOLE_FIELDS:
            value = base.get(field)
            if value is not None:
                piece = encoder.piece(value, depth=field_depth, scrub=True, references=True)
                parts.append({"path": [*base_path, field], "value": referenced(piece)})
                base[field] = None
        skeleton_content = _encode_piece(skeleton, depth=1, scrub=True, references=True)
        skeleton_index = referenced(_Piece(hash=_sha256(skeleton_content), content=skeleton_content))
        manifest_provider = {"skeleton": skeleton_index, "parts": parts}

    payload["blob_hashes"] = [blob_hash.hex() for blob_hash in blob_hashes]
    payload["request_manifest"] = {"messages": manifest_messages, "provider_request": manifest_provider}
    payload["params"] = _redact_snapshot_value(image_parts_as_references(params))
    blobs: list[RequestBlobValues] = [
        {"hash": blob_hash, "content": gzip.compress(content, mtime=0), "byte_size": len(content)}
        for blob_hash, content in contents.items()
        if run is None or not _RUN_BLOBS.committed(run, blob_hash)
    ]
    return payload, blobs


def _prepare_capture(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    params: dict[str, Any],
    provider_request: Mapping[str, Any] | None,
    *,
    delegated: bool,
    run: str | None,
    write_format: int,
) -> _PreparedCapture:
    """Encode one capture off the event loop in ``write_format``. Only a comparable root call needs a replay hash."""
    replay: _ReplayCheck | None = None
    capture_reason: CaptureReason | None
    if delegated:
        capture_reason = "delegated"
    elif params.get("history_windowed") is True:
        capture_reason = "checkpointed"
    elif _sends_a_window_no_root_rebuild_reproduces(messages, history_windowed=False):
        capture_reason = "mid_turn"
    else:
        capture_reason = None
        # Records name attachments instead of carrying their pixels; history stores the same references.
        referenced_messages = image_parts_as_references(messages)
        replay = _ReplayCheck(
            system_prefix=_system_prefix_messages(referenced_messages),
            replay_hash=_replay_form_hash(referenced_messages),
        )

    encoder = _PieceEncoder()
    message_pieces = encoder.elements(messages, depth=0, scrub=False, references=True)
    system_content = _joined(encoder.elements(_system_prefix_messages(messages), depth=0, scrub=False, references=True))
    # The tool schema is recorded as declared: its whole-value encoding never replaced image-shaped values in it.
    tools_piece = encoder.piece(tools, depth=0, scrub=False, references=False) if tools else None
    if write_format == SNAPSHOT_FORMAT_WHOLE_BLOBS:
        # The outbox handler writes this format's blobs with the snapshot row.
        payload = _whole_blob_payload(
            message_pieces=message_pieces,
            system_content=system_content,
            tools_piece=tools_piece,
            params=params,
            provider_request=provider_request,
        )
        blobs: list[RequestBlobValues] = []
    elif write_format == SNAPSHOT_FORMAT_MANIFEST:
        payload, blobs = _manifest_payload(
            encoder=encoder,
            message_pieces=message_pieces,
            system_content=system_content,
            tools_piece=tools_piece,
            params=params,
            provider_request=provider_request,
            run=run,
        )
    else:
        raise ValueError(f"Unsupported request snapshot write format {write_format!r}")
    if capture_reason is not None:
        payload["capture_reason"] = capture_reason
    return _PreparedCapture(payload=payload, blobs=blobs, replay=replay)


async def _commit_capture(
    *,
    tenant_id: str,
    context: Any | None,
    usage_event_key: str,
    params: JsonObject,
    prepared: _PreparedCapture,
    run: str | None,
) -> None:
    """Commit the outbox row, the parameter receipt and the capture's blobs together, then schedule the row's apply.

    The transaction is bounded by ``TimeoutProfile.REQUEST_CAPTURE``: a wait past it fails the capture, which the
    caller logs, and never delays the provider call further. The receipt is written under a savepoint, so a receipt
    that cannot be written is logged and the snapshot still commits; a capture that does not commit leaves the
    receipt to the caller's fallback. The blobs are written last, so a lock on one is held only until the commit.
    """
    started = time.monotonic()
    async with tenant_context(tenant_id):
        db = await get_database()
        async with write_scope(db, None) as session:
            await apply_profile(session, TimeoutProfile.REQUEST_CAPTURE)
            outbox_id = await enqueue_outbox(HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, prepared.payload, session=session)
            try:
                async with session.begin_nested():
                    await record_parameters(
                        tenant_id=tenant_id,
                        context=context,
                        usage_event_key=usage_event_key,
                        params=params,
                        session=session,
                    )
            except Exception as exc:  # noqa: BLE001 - a receipt that cannot be written must not lose the snapshot
                logger.warning(
                    "Could not retain LLM parameter provenance",
                    event="llm_request_snapshot.parameter_receipt_failed",
                    data={"usage_event_key": usage_event_key, "error_type": type(exc).__name__},
                    exc_info=True,
                )
            await upsert_request_blobs(session, prepared.blobs)
        if run is not None:
            _RUN_BLOBS.remember(run, [blob["hash"] for blob in prepared.blobs], started)
        schedule_outbox_apply(outbox_id, HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, prepared.payload)


async def record_llm_request_snapshot(
    *,
    tenant_id: str | None,
    context: Any | None,
    usage_event_key: str,
    messages: list[JsonObject],
    tools: list[JsonObject] | None,
    params: JsonObject,
    provider_request: Mapping[str, Any] | None = None,
) -> bool:
    """Capture one request-input snapshot for the call identified by ``usage_event_key``.

    ``provider_request`` is the request exactly as dispatched; its credentials are removed here before anything is
    hashed or stored. ``params`` must not carry it. Returns ``False`` when capture is disabled, there is no tenant to
    write under, or the capture failed.

    The parameter receipt is written in every case that has a tenant: with the capture's transaction when it
    commits, on its own otherwise. Sampling provenance has conversation retention, independently of diagnostic
    message snapshots.

    The capture commits, in one transaction, the parameter receipt and an outbox row in the configured write format;
    a manifest capture also commits the blobs this run has not committed yet, so the order in which rows are applied
    does not matter. Applying the row (the snapshot INSERT) is deferred to a fire-and-forget task exactly as the
    sibling usage event does: nothing on this request path reads the snapshot row back, and a crash between commit
    and apply leaves the row for the outbox worker.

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
    if "provider_request" in params:
        raise ValueError("record_llm_request_snapshot takes the dispatched request as provider_request, not a param")
    if not LLM_REQUEST_SNAPSHOT_ENABLED:
        await retain_parameters(tenant_id=tenant_id, context=context, usage_event_key=usage_event_key, params=params)
        return False
    call_id = getattr(context, "call_id", None)
    conversation_id = getattr(context, "conversation_id", None)

    lease = current_root_turn()
    claim = current_job_claim()
    if conversation_id is not None and lease is None and claim is None:
        # A conversation snapshot is written by the turn or claimed job that owns the conversation's
        # writer. Calls made outside any turn (title generation, topic labelling) own no writer and
        # record their parameters only.
        await retain_parameters(tenant_id=tenant_id, context=context, usage_event_key=usage_event_key, params=params)
        return False
    delegated = getattr(context, "parent_call_id", None) is not None

    try:
        run = _run_identity(tenant_id, lease, claim)
        prepared = await asyncio.to_thread(
            _prepare_capture,
            messages,
            tools,
            params,
            provider_request,
            delegated=delegated,
            run=run,
            write_format=(
                SNAPSHOT_FORMAT_MANIFEST
                if settings.LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED
                else SNAPSHOT_FORMAT_WHOLE_BLOBS
            ),
        )
        if prepared.replay is not None:
            prepared.payload["capture_reason"] = await _rebuild_capture_reason(
                conversation_id=conversation_id,
                system_prefix=prepared.replay.system_prefix,
                replay_hash=prepared.replay.replay_hash,
            )
        prepared.payload.update(
            usage_event_key=usage_event_key,
            conversation_id=conversation_id,
            call_id=call_id,
            created_at=datetime.now(timezone.utc).isoformat(),
            history_scope="delegated" if delegated else "conversation",
        )
        await _commit_capture(
            tenant_id=tenant_id,
            context=context,
            usage_event_key=usage_event_key,
            params=params,
            prepared=prepared,
            run=run,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - snapshot telemetry must not break LLM calls
        logger.warning(
            "Failed to capture LLM request snapshot",
            event="llm_request_snapshot.capture_failed",
            data={
                "tenant": tenant_id,
                "usage_event_key": usage_event_key,
                "call_id": call_id,
                "error": str(exc),
            },
            exc_info=True,
        )
        # The receipt commits with the capture; a capture that did not commit still retains it.
        await retain_parameters(tenant_id=tenant_id, context=context, usage_event_key=usage_event_key, params=params)
        return False
