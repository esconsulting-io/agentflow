"""Read model request snapshots and compare them with reconstructed history."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import gzip
import json
from typing import TYPE_CHECKING, Any, Literal, get_args

import sqlalchemy as sa

from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.connection import get_database
from agentflow_core.model_requests.message_seq import strip_seq_keys
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


from agentflow_core.request_capture import (
    CaptureReason,
    _reconstructed_hash,
    _replay_form_hash,
)

logger = get_logger()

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


@dataclass(frozen=True)
class ProviderRequestPart:
    """One decomposed provider request field: its path and either its element pieces or its whole-value piece."""

    path: tuple[str, ...]
    elements: tuple[int, ...] | None
    value: int | None


@dataclass(frozen=True)
class RequestManifest:
    """A manifest snapshot's structure; every integer indexes the row's ``blob_hashes``."""

    messages: tuple[int, ...]
    provider_skeleton: int | None
    provider_parts: tuple[ProviderRequestPart, ...]


def _manifest_index(value: Any, blob_count: int) -> int:
    if type(value) is not int or not 0 <= value < blob_count:
        raise ValueError(f"LLM request manifest index {value!r} is outside its {blob_count} blobs")
    return value


def parse_request_manifest(value: Any, *, blob_count: int) -> RequestManifest:
    """Validate a stored or enqueued ``request_manifest`` against the number of blobs it indexes."""
    if not isinstance(value, dict) or set(value) != {"messages", "provider_request"}:
        raise ValueError("LLM request manifest must hold exactly messages and provider_request")
    if not isinstance(value["messages"], list):
        raise ValueError("LLM request manifest messages must be a list")
    messages = tuple(_manifest_index(index, blob_count) for index in value["messages"])
    provider = value["provider_request"]
    if provider is None:
        return RequestManifest(messages=messages, provider_skeleton=None, provider_parts=())
    if not isinstance(provider, dict) or set(provider) != {"skeleton", "parts"}:
        raise ValueError("LLM request manifest provider_request must hold exactly skeleton and parts")
    if not isinstance(provider["parts"], list):
        raise ValueError("LLM request manifest provider_request parts must be a list")
    parts = []
    for part in provider["parts"]:
        if not isinstance(part, dict) or set(part) not in ({"path", "elements"}, {"path", "value"}):
            raise ValueError("LLM request manifest part must hold a path and either elements or value")
        path = part["path"]
        if not isinstance(path, list) or not path or not all(isinstance(key, str) and key for key in path):
            raise ValueError("LLM request manifest part path must be a non-empty list of keys")
        if "elements" in part:
            if not isinstance(part["elements"], list):
                raise ValueError("LLM request manifest part elements must be a list")
            elements = tuple(_manifest_index(index, blob_count) for index in part["elements"])
            parts.append(ProviderRequestPart(path=tuple(path), elements=elements, value=None))
        else:
            parts.append(
                ProviderRequestPart(path=tuple(path), elements=None, value=_manifest_index(part["value"], blob_count))
            )
    return RequestManifest(
        messages=messages,
        provider_skeleton=_manifest_index(provider["skeleton"], blob_count),
        provider_parts=tuple(parts),
    )


def assemble_provider_request(manifest: RequestManifest, pieces: Sequence[bytes]) -> JsonObject | None:
    """Rebuild the stored provider request from its skeleton and decomposed fields (``pieces`` by blob index)."""
    if manifest.provider_skeleton is None:
        return None
    request = json.loads(pieces[manifest.provider_skeleton])
    if not isinstance(request, dict):
        raise ValueError("LLM request skeleton must be a JSON object")
    for part in manifest.provider_parts:
        parent = request
        for key in part.path[:-1]:
            parent = parent[key]
        if not isinstance(parent, dict) or part.path[-1] not in parent or parent[part.path[-1]] is not None:
            raise ValueError(f"LLM request skeleton has no placeholder at {list(part.path)}")
        parent[part.path[-1]] = (
            [json.loads(pieces[index]) for index in part.elements]
            if part.elements is not None
            else json.loads(pieces[part.value])  # type: ignore[index]
        )
    return request


@dataclass(frozen=True)
class _StoredRequest:
    """The message array and provider request one snapshot row stores, in either storage format."""

    messages: list[dict[str, Any]] | None
    provider_request: Any | None


def stored_message_hashes(row: Mapping[str, Any]) -> list[bytes]:
    """The blobs holding a snapshot row's message array: its manifest pieces, or a pre-manifest row's single blob."""
    if row["request_manifest"] is None:
        return [bytes(row["messages_hash"])]
    blob_hashes = [bytes(blob_hash) for blob_hash in row["blob_hashes"]]
    manifest = parse_request_manifest(row["request_manifest"], blob_count=len(blob_hashes))
    return [blob_hashes[index] for index in manifest.messages]


def stored_messages(row: Mapping[str, Any], blobs: Mapping[bytes, bytes]) -> list[JsonObject] | None:
    """A snapshot row's message array from decompressed ``blobs``; ``None`` when a blob holding it is gone."""
    hashes = stored_message_hashes(row)
    if any(blob_hash not in blobs for blob_hash in hashes):
        return None
    if row["request_manifest"] is None:
        return json.loads(blobs[hashes[0]])
    return [json.loads(blobs[blob_hash]) for blob_hash in hashes]


def _snapshot_blob_hashes(row: Mapping[str, Any]) -> set[bytes]:
    wanted = {bytes(row["system_hash"])}
    if row["tools_hash"] is not None:
        wanted.add(bytes(row["tools_hash"]))
    if row["request_manifest"] is None:
        wanted.add(bytes(row["messages_hash"]))
        if row["provider_request_hash"] is not None:
            wanted.add(bytes(row["provider_request_hash"]))
    else:
        wanted.update(bytes(blob_hash) for blob_hash in row["blob_hashes"])
    return wanted


def _stored_request(row: Mapping[str, Any], blobs: Mapping[bytes, bytes]) -> _StoredRequest | None:
    """The row's messages and provider request; ``None`` when a manifest row has lost a blob."""
    if row["request_manifest"] is None:
        provider_hash = row["provider_request_hash"]
        # A pre-manifest row without its message blob predates exact message capture, so its messages are None.
        return _StoredRequest(
            messages=stored_messages(row, blobs),
            provider_request=json.loads(blobs[bytes(provider_hash)]) if provider_hash is not None else None,
        )
    blob_hashes = [bytes(blob_hash) for blob_hash in row["blob_hashes"]]
    if any(blob_hash not in blobs for blob_hash in blob_hashes):
        return None
    manifest = parse_request_manifest(row["request_manifest"], blob_count=len(blob_hashes))
    return _StoredRequest(
        messages=stored_messages(row, blobs),
        provider_request=assemble_provider_request(manifest, [blobs[blob_hash] for blob_hash in blob_hashes]),
    )


async def load_request_blobs(session: Any, hashes: Collection[bytes]) -> dict[bytes, bytes]:
    """Load the compressed content of content-addressed blobs in one query.

    A hash absent from the result is simply omitted from the returned map — the caller decides whether a given
    snapshot is unusable because one of its blobs is gone.
    """
    if not hashes:
        return {}
    result = await session.execute(
        sa.text("SELECT hash, content FROM llm_request_blobs WHERE hash = ANY(:hashes)"),
        {"hashes": [bytes(blob_hash) for blob_hash in hashes]},
    )
    return {bytes(row["hash"]): bytes(row["content"]) for row in result.mappings().all()}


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

    db = await get_database()
    async with session_scope(db, session) as read_session:
        rows = [
            dict(row)
            for row in (
                await read_session.execute(
                    sa.text(
                        f"""
                    SELECT {select_modifier}
                           s.usage_event_key, s.call_id, s.system_hash, s.tools_hash,
                           s.messages_hash, s.provider_request_hash, s.blob_hashes, s.request_manifest,
                           s.capture_reason, s.history_scope, s.params, s.created_at, u.conversation_id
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
        ]
        if not rows:
            return {}
        wanted_hashes: set[bytes] = set()
        for row in rows:
            wanted_hashes |= _snapshot_blob_hashes(row)
        compressed = await load_request_blobs(read_session, wanted_hashes)
    blobs = {blob_hash: gzip.decompress(content) for blob_hash, content in compressed.items()}

    histories: dict[str, list[dict[str, Any]]] = {}
    snapshots: dict[str, RequestSnapshot] = {}
    for row in rows:
        system_hash = bytes(row["system_hash"])
        tools_hash = bytes(row["tools_hash"]) if row["tools_hash"] is not None else None
        system_blob = blobs.get(system_hash)
        tools_blob = blobs.get(tools_hash) if tools_hash is not None else None
        stored = _stored_request(row, blobs)
        if system_blob is None or (tools_hash is not None and tools_blob is None) or stored is None:
            logger.warning(
                f"LLM request snapshot blob missing for call_id={row['call_id']}",
                event="llm_request_snapshot.blob_missing",
                data={"call_id": row["call_id"], "usage_event_key": row["usage_event_key"]},
            )
            continue
        system = json.loads(system_blob)
        tools = json.loads(tools_blob) if tools_blob is not None else None
        request_messages = stored.messages

        params = row["params"]
        if not isinstance(params, dict):
            raise TypeError(f"LLM request snapshot params must be an object, got {type(params).__name__}")
        if stored.provider_request is not None:
            provider_request = stored.provider_request
            # The public debug/replay contract also exposes this field in params.
            params = {**params, "provider_request": provider_request}
        else:
            # Rows written before provider requests had their own blob carry it inline.
            provider_request = params.get("provider_request")
        history_scope = _history_scope(row["history_scope"], params)
        conversation_id = row["conversation_id"]
        scoped_history_unavailable = history_scope == "delegated"
        if conversation_id and not scoped_history_unavailable and conversation_id not in histories:
            histories[conversation_id] = strip_seq_keys(await history_rebuilder.rebuild(conversation_id))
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


@dataclass(frozen=True, slots=True)
class RequestSnapshotMetadata:
    """What one stored request snapshot is, read without its content or a history rebuild.

    Hashes are the SHA-256 of a value's canonical stored encoding (the same values the full snapshot reports).
    Each ``*_bytes`` field is the byte length of that encoding before compression; for a manifest row it is summed
    from the sizes of the pieces the manifest references, which equals the size of the reassembled value. A size is
    ``None`` when the value is absent or a blob it needs is no longer stored. ``provider_request_hash`` is set only
    when the row stores its provider request as one blob: a manifest row stores it as pieces, and a row older than
    provider-request blobs keeps it inline in its params (and reports neither its hash nor its size).
    """

    usage_event_key: str
    call_id: str | None
    conversation_id: str | None
    created_at: datetime
    capture_reason: CaptureReason | None
    history_scope: HistoryScope
    params: dict[str, Any]
    system_hash: str
    tools_hash: str | None
    messages_hash: str
    provider_request_hash: str | None
    system_bytes: int | None
    tools_bytes: int | None
    messages_bytes: int | None
    provider_request_bytes: int | None
    has_request_messages: bool


# Params entries that are request content or storage bookkeeping rather than sampling settings: a row older than
# provider-request blobs keeps the whole request inline, and older delegated rows record their history scope here.
_METADATA_EXCLUDED_PARAMS = frozenset({"provider_request", "history_reconstruction"})


def _array_bytes(element_sizes: Sequence[int | None]) -> int | None:
    """The canonical byte length of a JSON array whose elements encode to ``element_sizes`` bytes."""
    sizes = [size for size in element_sizes if size is not None]
    if len(sizes) != len(element_sizes):
        return None
    return 2 + sum(sizes) + max(len(sizes) - 1, 0)


def _manifest_provider_request_bytes(manifest: RequestManifest, piece_sizes: Sequence[int | None]) -> int | None:
    """The reassembled provider request's size: its skeleton with each ``null`` placeholder replaced by its value."""
    if manifest.provider_skeleton is None:
        return None
    total = piece_sizes[manifest.provider_skeleton]
    if total is None:
        return None
    for part in manifest.provider_parts:
        if part.elements is not None:
            size = _array_bytes([piece_sizes[index] for index in part.elements])
        elif part.value is not None:
            size = piece_sizes[part.value]
        else:
            raise ValueError(f"LLM request manifest part {list(part.path)} has neither elements nor a value")
        if size is None:
            return None
        total += size - len(b"null")
    return total


async def get_request_snapshot_metadata(
    *,
    usage_event_keys: Collection[str] = (),
    call_ids: Collection[str] = (),
    session: AsyncSession | None = None,
) -> tuple[dict[str, RequestSnapshotMetadata], dict[str, RequestSnapshotMetadata]]:
    """Describe stored snapshots in one query, reading blob sizes but never blob content or conversation history.

    Returns the snapshot of each usage event key, and the most recent snapshot of each call ID (for usage events
    recorded without a key). An identifier without a stored snapshot is absent from its map. Callers that need the
    content of a snapshot read it with ``get_request_snapshots_by_usage_event_keys``.
    """
    keys = sorted({key for key in usage_event_keys if key})
    calls = sorted({call_id for call_id in call_ids if call_id})
    if not keys and not calls:
        return {}, {}
    db = await get_database()
    async with session_scope(db, session) as read_session:
        rows = (
            (
                await read_session.execute(
                    sa.text(
                        """
                        WITH selected AS (
                            SELECT 'usage_event_key' AS lookup, s.usage_event_key AS identifier, s.*
                            FROM llm_request_snapshots s
                            WHERE s.usage_event_key = ANY(CAST(:keys AS text[]))
                            UNION ALL
                            SELECT * FROM (
                                SELECT DISTINCT ON (s.call_id) 'call_id' AS lookup, s.call_id AS identifier, s.*
                                FROM llm_request_snapshots s
                                WHERE s.call_id = ANY(CAST(:calls AS text[]))
                                ORDER BY s.call_id, s.created_at DESC
                            ) latest
                        )
                        SELECT s.lookup, s.identifier, s.usage_event_key, s.call_id, s.created_at, s.capture_reason,
                               s.history_scope, s.params, s.system_hash, s.tools_hash, s.messages_hash,
                               s.provider_request_hash, s.request_manifest, u.conversation_id,
                               (SELECT b.byte_size FROM llm_request_blobs b WHERE b.hash = s.system_hash)
                                   AS system_bytes,
                               (SELECT b.byte_size FROM llm_request_blobs b WHERE b.hash = s.tools_hash)
                                   AS tools_bytes,
                               (SELECT b.byte_size FROM llm_request_blobs b
                                WHERE s.request_manifest IS NULL AND b.hash = s.messages_hash) AS whole_messages_bytes,
                               (SELECT b.byte_size FROM llm_request_blobs b WHERE b.hash = s.provider_request_hash)
                                   AS whole_provider_request_bytes,
                               CASE WHEN s.blob_hashes IS NOT NULL THEN ARRAY(
                                   SELECT b.byte_size
                                   FROM unnest(s.blob_hashes) WITH ORDINALITY AS piece(hash, position)
                                   LEFT JOIN llm_request_blobs b ON b.hash = piece.hash
                                   ORDER BY piece.position
                               ) END AS piece_bytes
                        FROM selected s
                        LEFT JOIN llm_usage_events u ON u.usage_event_key = s.usage_event_key
                        """
                    ),
                    {"keys": keys, "calls": calls},
                )
            )
            .mappings()
            .all()
        )

    by_usage_event_key: dict[str, RequestSnapshotMetadata] = {}
    by_call_id: dict[str, RequestSnapshotMetadata] = {}
    for row in rows:
        params = row["params"]
        if not isinstance(params, dict):
            raise TypeError(f"LLM request snapshot params must be an object, got {type(params).__name__}")
        if row["request_manifest"] is None:
            messages_bytes = row["whole_messages_bytes"]
            provider_request_bytes = row["whole_provider_request_bytes"]
        else:
            piece_sizes = row["piece_bytes"]
            manifest = parse_request_manifest(row["request_manifest"], blob_count=len(piece_sizes))
            messages_bytes = _array_bytes([piece_sizes[index] for index in manifest.messages])
            provider_request_bytes = _manifest_provider_request_bytes(manifest, piece_sizes)
        metadata = RequestSnapshotMetadata(
            usage_event_key=row["usage_event_key"],
            call_id=row["call_id"],
            conversation_id=row["conversation_id"],
            created_at=row["created_at"],
            capture_reason=_capture_reason(row["capture_reason"]),
            history_scope=_history_scope(row["history_scope"], params),
            params={key: value for key, value in params.items() if key not in _METADATA_EXCLUDED_PARAMS},
            system_hash=bytes(row["system_hash"]).hex(),
            tools_hash=bytes(row["tools_hash"]).hex() if row["tools_hash"] is not None else None,
            messages_hash=bytes(row["messages_hash"]).hex(),
            provider_request_hash=(
                bytes(row["provider_request_hash"]).hex() if row["provider_request_hash"] is not None else None
            ),
            system_bytes=row["system_bytes"],
            tools_bytes=row["tools_bytes"],
            messages_bytes=messages_bytes,
            provider_request_bytes=provider_request_bytes,
            has_request_messages=messages_bytes is not None,
        )
        (by_usage_event_key if row["lookup"] == "usage_event_key" else by_call_id)[row["identifier"]] = metadata
    return by_usage_event_key, by_call_id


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
    "RequestManifest",
    "RequestSnapshot",
    "RequestSnapshotMetadata",
    "assemble_provider_request",
    "get_request_snapshot",
    "get_request_snapshot_metadata",
    "get_request_snapshots",
    "get_request_snapshots_by_usage_event_keys",
    "load_request_blobs",
    "parse_request_manifest",
    "stored_message_hashes",
    "stored_messages",
]
