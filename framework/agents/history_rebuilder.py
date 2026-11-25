# pyright: reportOptionalMemberAccess=false
"""
HistoryRebuilder — reconstructs LLM-compatible conversation history from
persisted conversation_parts.

Extracted from Agent._rebuild_llm_history_from_parts() to improve testability
and readability.  The public interface is the module-level ``rebuild()``
coroutine which Agent delegates to.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings
from framework.agents.hydration_retention import INJECTED_CONTINUATION_KEY
from framework.agents.message_seq import SEQ_KEY
from framework.citations.authority import authority_from_metadata, response_source_hint, search_source_hint
from framework.citations.keys import CITATION_CONTENT_FORMAT_KEY, CITATION_SOURCE_HINT_KEY
from framework.context.tool_context import get_tenant_id
from framework.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    AGENT_TRANSCRIPT_PART_TYPES,
    SYSTEM_EVENT_PART_TYPES,
    compare_variant_index,
    split_compare_variant_root_call_id,
)
from framework.database.connection import resolved_tenant_name
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import CACHED_TOOL_RESULT_KEY, MessageRole, normalize_role
from framework.prompts.context_aggregation import (
    TURN_INPUT_ENRICHMENT_KEY,
    extract_turn_input_content,
)
from framework.prompts.system_context import escape_context_body, wrap_turn_context
from framework.prompts.utils import xml_attr
from framework.services.child_notice_receipts import attach_child_notice_result
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import (
    is_execution_request_part_type,
    is_execution_response_part_type,
    response_part_type_for_request,
)
from framework.services.system_events import SystemEventTriggerType
from framework.tools.result_serialization import (
    completed_without_output_tool_result,
    sub_agent_result_for_parent,
    tool_result_from_storage,
    tool_result_to_json_string,
    validate_retrieval_source,
)
from framework.utils.async_tasks import fire_and_forget
from framework.utils.shared_cache import SharedCache
from framework.vision.attachment_images import attachment_image_parts
from framework.vision.types import VISION_FILE_TYPES

logger = get_logger()


def _citation_response_hint(part: Any) -> dict[str, Any] | None:
    authority = authority_from_metadata(
        getattr(part, "extra_metadata", None),
        conversation_id=part.conversation_id,
        call_id=part.call_id,
    )
    if authority is None:
        return None
    metadata = part.extra_metadata
    content_format = metadata.get(CITATION_CONTENT_FORMAT_KEY, "text")
    return response_source_hint(authority, content_format=content_format)


def _citation_tool_hint(part: Any) -> dict[str, Any] | None:
    if part.status != "completed":
        return None
    metadata = getattr(part, "extra_metadata", None)
    if part.tool_name == "get_cached_result" and isinstance(metadata, dict):
        return metadata.get(CITATION_SOURCE_HINT_KEY)
    return search_source_hint(
        tool_result_from_storage(part.output_data, metadata=metadata),
        tool_name=part.tool_name,
        conversation_id=part.conversation_id,
        source_call_id=part.call_id,
    )


REASONING_PROVENANCE_KEY = "reasoning_provenance"
# Persisted signed blocks written before provenance was introduced cannot be
# safely replayed after a provider/model switch. Keep that state explicit on
# rebuilt messages so the LLM boundary can fail closed without guessing.
REASONING_PROVENANCE_LEGACY_MISSING = {"status": "legacy_missing"}

_HIDDEN_COMPACTION_EVENT_BLOCKS = frozenset({"history_compacted"})
_SYSTEM_EVENT_INNER_BLOCK_RE = re.compile(r"\A<system_events>\s*<([A-Za-z_][\w.-]*)(?:\s[^>]*)?>", re.DOTALL)


def _retrieval_source_for_response_or_pending_request_part_or_none(part: Any) -> str | None:
    """Return the get_cached_result source for a response row or pending request row.

    History rebuild can synthesize a tool message from a request row when the
    matching response row is not present yet. In that pending case, the request
    part maps to the response source that will hydrate the same tool_call_id
    once the async response write lands.
    """
    part_type = getattr(part, "part_type", None)
    if not isinstance(part_type, str):
        logger.warning(
            "Execution part is missing part_type; skipping retrieval hint",
            event="history_rebuild.invalid_retrieval_source",
            data={"part_id": getattr(part, "id", None), "call_id": getattr(part, "call_id", None)},
        )
        return None
    if is_execution_response_part_type(part_type):
        return validate_retrieval_source(part_type)
    if is_execution_request_part_type(part_type):
        return validate_retrieval_source(response_part_type_for_request(part_type))
    logger.warning(
        f"Unsupported execution part_type for retrieval source: {part_type!r}; skipping retrieval hint",
        event="history_rebuild.invalid_retrieval_source",
        data={"part_id": getattr(part, "id", None), "call_id": getattr(part, "call_id", None)},
    )
    return None


def _tool_result_to_json_string_with_retrieval_source(
    result: Any,
    *,
    source_part: Any,
    tool_name: str | None,
    tool_call_id: str | None,
    error_result: bool = False,
    retrieval_view: str = "result",
) -> str:
    retrieval_source = _retrieval_source_for_response_or_pending_request_part_or_none(source_part)
    if retrieval_source == "sub_agent_response":
        result = sub_agent_result_for_parent(result)
    return tool_result_to_json_string(
        result,
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        retrieval_source=retrieval_source,
        error_result=error_result,
        retrieval_view=retrieval_view,
    )


def _cached_tool_result_summary(part: Any) -> dict[str, Any] | None:
    """Return the compact cached-result summary persisted on *part*, if any.

    ``ToolExecutor`` writes the domain summarizer's payload under
    ``extra_metadata[CACHED_TOOL_RESULT_KEY]`` for ``cache=`` tools. Both
    rebuild scopes render that payload in place of the full ``output_data`` and
    re-attach it to the rebuilt message as a sidecar, so
    ``evict_stale_tool_results`` leaves the summary — and the ``cr_`` cache
    reference inside it — intact. An empty dict is not a summary and falls
    through to the full-output rendering.
    """
    extra = getattr(part, "extra_metadata", None)
    cached = extra.get(CACHED_TOOL_RESULT_KEY) if isinstance(extra, dict) else None
    return cached if isinstance(cached, dict) and cached else None


# ---------------------------------------------------------------------------
# History snapshot cache — avoids redundant DB queries + rebuilds when
# conversation history hasn't changed (e.g., during tool-call loops).
# ---------------------------------------------------------------------------
#
# Backed by ``SharedCache`` so multi-worker deployments share snapshots
# across replicas. Each entry holds a
# ``{history, structural_version, max_seq, schema_version}`` dict keyed by
# ``{tenant}:{conversation_id}``. ``history`` is the pre-built LLM-ready
# messages, each carrying its source part seq under the reserved ``_seq`` key.
# ``structural_version`` tracks replacement/compaction mutations that can
# change already-covered rows. ``append_seq`` tracks every append, including
# one whose assigned part seq is below the snapshot max; readers use both
# cursors before taking the bounded delta path.
#
# ``MessageRole`` is a ``str, Enum`` subclass, so json.dumps serializes
# role values as plain strings and they round-trip cleanly; downstream
# code already tolerates both enum and string roles via ``normalize_role``.
#
# Cached message dictionaries are treated as immutable. Callers that need to
# prune, append, or evict should operate on their returned list container and
# replace entries rather than mutating message dictionaries in place.

_HISTORY_CACHE_MAX_SIZE = 500
_HISTORY_CACHE_TTL_SEC = 1800  # 30 minutes
_HISTORY_CACHE_SCHEMA_VERSION = 11
_SUB_AGENT_HISTORY_CACHE_SCHEMA_VERSION = 10

_history_cache = SharedCache(
    cache_name="conversation_history",
    ttl_sec=_HISTORY_CACHE_TTL_SEC,
    max_local_entries=_HISTORY_CACHE_MAX_SIZE,
)
_sub_agent_history_cache = SharedCache(
    cache_name="sub_agent_history",
    ttl_sec=_HISTORY_CACHE_TTL_SEC,
    max_local_entries=_HISTORY_CACHE_MAX_SIZE,
)


async def invalidate_history_caches(conversation_id: str) -> None:
    """Remove root and sub-agent snapshots for a deleted conversation.

    Unlike the read paths, which degrade to an uncached rebuild when the tenant
    is unknown, deletion is a guarantee: skipping would leave a deleted
    conversation's snapshots readable. The tenant is resolved the same way the
    storage layer resolves it — request ContextVar first, then the single-tenant
    identity (``TENANT`` / local-dev ``DATABASE_URL``) that ``get_database``
    itself would use for the delete. Only when both are absent is the invariant
    actually broken, and that fails loudly (``get_database`` would refuse the
    same delete for the same reason).
    """
    tenant_id = get_tenant_id() or resolved_tenant_name()
    if tenant_id is None:
        raise RuntimeError(
            "Tenant identity is unresolvable — cannot invalidate history caches for a deleted conversation"
        )
    await _history_cache.delete(f"{tenant_id}:{conversation_id}")
    await _sub_agent_history_cache.delete_prefix(f"{tenant_id}:{conversation_id}:sub-agent:")


def _cache_key(conversation_id: str) -> str | None:
    """Namespace the cache key by tenant so a shared Redis instance can't
    leak snapshots across tenants (defense in depth — conversation IDs
    are globally unique today, but this future-proofs the isolation).

    The key does not carry a viewer timezone. Every user message in the
    snapshot -- historical and active alike -- renders the same
    timezone-independent ``<sent_at/>`` UTC anchor, and the viewer's timezone
    reaches the model once, statically, in the ``<current_user>`` block. So a
    snapshot is valid for every viewer of the conversation.
    """
    tenant_id = get_tenant_id()
    if tenant_id is None:
        logger.error("History cache access without tenant context; skipping cache")
        return None
    return f"{tenant_id}:{conversation_id}"


def _sub_agent_history_cache_key(
    conversation_id: str,
    tool_name: str,
    structural_version: int,
) -> str | None:
    # Intentionally omit before_seq so later delegations of the same sub-agent
    # can extend one scoped snapshot. Reads still pass before_seq to the delta
    # query and filter cached messages before returning, so earlier cutoffs do
    # not see future scoped rows.
    tenant_id = get_tenant_id()
    if tenant_id is None:
        logger.error("Sub-agent history cache access without tenant context; skipping cache")
        return None
    return f"{tenant_id}:{conversation_id}:sub-agent:{tool_name}:struct:{structural_version}"


def _max_seq_from_messages(messages: list[Any]) -> int | None:
    seqs = [message_seq for message in messages if isinstance((message_seq := _message_seq(message)), int)]
    return max(seqs) if seqs else None


def _message_seq(message: Any) -> int | None:
    if not isinstance(message, dict):
        return None
    value = message.get(SEQ_KEY)
    return value if isinstance(value, int) else None


def _max_seq_from_parts(parts: list[Any]) -> int | None:
    seqs = [seq for part in parts if isinstance((seq := getattr(part, "seq", None)), int)]
    return max(seqs) if seqs else None


def _max_known_seq(*values: int | None) -> int:
    seqs = [value for value in values if isinstance(value, int)]
    return max(seqs) if seqs else 0


def _filter_history_before_seq(history: list[Any], before_seq: int) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for message in history:
        if not isinstance(message, dict):
            continue
        seq = _message_seq(message)
        if seq is not None and seq >= before_seq:
            continue
        filtered.append(message)
    return filtered


def resolve_user_turn_started_at(
    persisted_started_at: datetime | None,
    run_started_at: datetime,
) -> datetime:
    """Resolve the send time stamped on this run's newest user message.

    Time reaches the model only through ``<sent_at/>`` anchors, so every run
    must produce one for its newest message.

    1. The persisted ``conversation_parts.started_at`` of the user row this run
       was started for. Immutable, so every future rebuild of that part renders
       the identical anchor and the prompt-cache prefix survives. An eval
       environment's frozen moment is already *in* this value: the environment
       clock is applied where the row is written, not read back here, so an
       environment run's live anchor and its rebuilt anchor are the same bytes by
       construction rather than by two code paths agreeing.
    2. This run's start instant, read once and fixed for the whole run. Only
       reachable for runs whose trigger message is never persisted and
       therefore never rebuilt, so a clock read here cannot desynchronize a
       later replay. Being fixed per run also keeps the intra-run tool loop
       byte-stable.
    """
    return persisted_started_at if persisted_started_at is not None else run_started_at


def serialize_tool_call_arguments(arguments: dict[str, Any]) -> str:
    """Render tool-call arguments as every model-bound copy carries them.

    This is the single rendering site for an assistant ``tool_calls`` entry's
    ``arguments`` string. The live tool loop routes the model's emitted JSON
    through it before appending the assistant message, and both history
    rebuilders route the persisted ``input_data`` through it, so the same tool
    call renders the same bytes on the turn it was made and on every later
    rebuild. Persisted arguments live in JSONB, which does not keep the model's
    key order, and providers differ in separator and non-ASCII escaping; any
    rendering that depended on either would change the bytes of a replayed turn
    and cost that turn's prompt-cache read on the next request.
    """
    return json.dumps(arguments, ensure_ascii=False, sort_keys=True)


_ARTIFACT_BODY_ARGUMENTS = {"create_artifact": ("content",), "update_artifact": ("content", "patch")}


def replayed_tool_call_arguments(tool_name: str, arguments: dict[str, Any], response: Any | None) -> str:
    """Render a persisted tool call's arguments for history replay.

    Artifact bodies a completed ``create_artifact`` or ``update_artifact`` call
    carried are saved on the artifact, so replay names the artifact instead of
    repeating the body, as inline artifact tags replay as references. A call that
    did not complete keeps its arguments so the model can see what it sent. Every
    history rebuild routes persisted calls through here with their response part;
    the live tool loop keeps the model's own arguments for the turn in flight.
    """
    elided = _ARTIFACT_BODY_ARGUMENTS.get(tool_name, ())
    if getattr(response, "status", None) != "completed" or not any(key in arguments for key in elided):
        return serialize_tool_call_arguments(arguments)
    artifact_id = arguments.get("artifact_id")
    saved_in = f"artifact {artifact_id}" if isinstance(artifact_id, str) else "the artifact this call's result names"
    placeholder = f"[elided from history: saved in {saved_in}; read_artifact returns the current content]"
    return serialize_tool_call_arguments(
        {key: placeholder if key in elided else value for key, value in arguments.items()}
    )


def stamp_user_message(message: dict[str, Any], started_at: Any) -> None:
    """Stamp one user-role message with its persisted send time, in place.

    This is the single rendering site for the ``<sent_at/>`` anchor. Every
    producer of a user-role message routes through it -- the root rebuilder,
    the sub-agent scoped rebuilder, the live turn-start append, and the
    continuation-injection sites -- so the same conversation part renders the
    same bytes no matter which path assembled the request. Any second
    implementation would reintroduce a one-turn prompt-cache break the moment
    the two drifted.

    ``started_at`` is the part's immutable creation timestamp, never a wall
    clock read at assembly time: the anchor must be reproducible on every
    future rebuild of the same part, and existing conversations must pick up
    anchors retroactively. A part with no ``started_at`` is left unstamped.
    The stamp is rendered onto the model-bound copy and is never persisted, so
    stored content stays the user's exact words for the audit trail and the
    SPA's message bubbles.

    The anchor is timezone-independent so root history snapshots can be cached
    per conversation instead of per viewer timezone; the viewer's timezone
    reaches the model once, statically, in the ``<current_user>`` block.
    """
    if not isinstance(started_at, datetime):
        return
    moment_utc = started_at.replace(microsecond=0)
    if moment_utc.tzinfo is None:
        logger.debug("Historical started_at is naive; treating it as UTC")
        moment_utc = moment_utc.replace(tzinfo=timezone.utc)
    else:
        moment_utc = moment_utc.astimezone(timezone.utc)
    anchor = wrap_turn_context(f'<sent_at utc="{xml_attr(moment_utc.isoformat())}"/>')
    content = message.get("content")
    if isinstance(content, list):
        # Multipart content (vision messages) — prepend a text part so the
        # anchor renders inline with image parts.
        message["content"] = [{"type": "text", "text": anchor}, *content]
        return
    # String / None / anything else — coerce to str and prepend.
    body = content or ""
    message["content"] = f"{anchor}\n\n{body}" if body else anchor


def _is_real_user_part(part: Any) -> bool:
    if getattr(part, "part_type", None) != "user":
        return False
    raw_extra = getattr(part, "extra_metadata", None)
    if not raw_extra:
        extra = {}
    elif isinstance(raw_extra, dict):
        extra = raw_extra
    else:
        logger.warning(
            "Conversation part extra_metadata is not a dict; treating it as empty",
            data={
                "part_id": getattr(part, "part_id", getattr(part, "id", "?")),
                "extra_metadata_type": type(raw_extra).__name__,
            },
        )
        extra = {}
    return not (extra.get("injected") and extra.get("message_kind") == "parent_agent_message")


def _part_age_key(part: Any) -> tuple[str, Any]:
    for attr in ("seq", "part_id", "id", "call_id"):
        value = getattr(part, attr, None)
        if value is not None:
            return (attr, value)
    logger.warning(
        "Conversation part is missing identity; using object identity for user turn age",
        data={
            "part_type": getattr(part, "part_type", "?"),
            "call_id": getattr(part, "call_id", None),
        },
    )
    return ("object", id(part))


def _history_replay_enrichment_ttl_user_turns() -> int:
    return settings.HISTORY_REPLAY_ENRICHMENT_TTL_USER_TURNS


def _summarize_replayed_enrichment_omission(
    enrichment_data: dict[str, Any],
) -> str:
    lines: list[str] = []
    names_refetch_tool = False

    archival = enrichment_data.get("archival_recall")
    if isinstance(archival, dict) and archival.get("count"):
        lines.append(f"- archival_memory: {archival['count']} match(es) omitted; use recall_memory.")
        names_refetch_tool = True

    conversation = enrichment_data.get("conversation_recall")
    if isinstance(conversation, dict) and conversation.get("count"):
        lines.append(f"- past_conversations: {conversation['count']} match(es) omitted; use search_past_conversations.")
        names_refetch_tool = True

    kb_results = enrichment_data.get("kb_results")
    if isinstance(kb_results, dict):
        kb_ids = [escape_context_body(str(kb_id)) for kb_id in kb_results.get("kb_ids", []) if kb_id]
        total = kb_results.get("total")
        included = kb_results.get("included")
        details = []
        if kb_ids:
            details.append(f"kb_ids={', '.join(kb_ids)}")
        if included is not None:
            details.append(f"included={included}")
        if total is not None:
            details.append(f"total={total}")
        suffix = f" ({'; '.join(details)})" if details else ""
        lines.append(f"- retrieved_knowledge: KB payload omitted{suffix}; use retrieval.")
        names_refetch_tool = True

    attachments = enrichment_data.get("attachments")
    if isinstance(attachments, list) and attachments:
        rendered_documents: list[str] = []
        rendered_images: list[str] = []
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            file_id = attachment.get("file_id")
            filename = attachment.get("filename")
            file_type = attachment.get("file_type")
            parts = []
            if file_id:
                parts.append(f"file_id={file_id}")
            if filename:
                parts.append(f"filename={filename}")
            if file_type:
                parts.append(f"file_type={file_type}")
            if parts:
                rendered = "; ".join(escape_context_body(str(part)) for part in parts)
                (rendered_images if file_type in VISION_FILE_TYPES else rendered_documents).append(rendered)
        if rendered_documents:
            lines.append(
                f"- attached_document: excerpts omitted ({' | '.join(rendered_documents)}); use read_attachment."
            )
        if rendered_images:
            lines.append(
                f"- attached_image: description omitted ({' | '.join(rendered_images)}); if the image is not shown "
                "with this message, view it with view_file(source=<file_id>)."
            )
        if not rendered_documents and not rendered_images:
            lines.append("- attached_document: excerpts omitted; use read_attachment.")
        names_refetch_tool = True

    entities = enrichment_data.get("entities")
    if isinstance(entities, list) and entities:
        rendered_entities: list[str] = []
        for entity in entities:
            if not isinstance(entity, dict):
                continue
            system = entity.get("system")
            entity_type = entity.get("type")
            entity_id = entity.get("id")
            name = entity.get("name")
            parts = []
            if system:
                parts.append(f"system={system}")
            if entity_type:
                parts.append(f"type={entity_type}")
            if entity_id:
                parts.append(f"id={entity_id}")
            if name:
                parts.append(f"name={name}")
            if parts:
                rendered_entities.append("; ".join(escape_context_body(str(part)) for part in parts))
        if rendered_entities:
            lines.append(
                f"- resolved_mention: payload omitted; identities preserved ({' | '.join(rendered_entities)})."
            )

    # The mention bullet names no tool, so the header directive must point at
    # get_mention_context when it is the only bullet rendered.
    directive = (
        "Use the named tools to re-fetch current context if needed."
        if names_refetch_tool or not lines
        else "Re-resolve mentions via get_mention_context if needed."
    )
    lines = [
        (
            f'<replay_enrichment_omitted reason="stale_history" '
            f'ttl_user_turns="{_history_replay_enrichment_ttl_user_turns()}">'
        ),
        f"Historical retrieval/reminder payloads for this user turn were omitted from replay. {directive}",
        *lines,
        "</replay_enrichment_omitted>",
    ]
    return wrap_turn_context("\n".join(lines))


def _decay_replayed_user_enrichment(
    raw_content: Any,
    enrichment_data: dict[str, Any],
    image_parts: list[dict[str, Any]],
) -> Any:
    stub = _summarize_replayed_enrichment_omission(enrichment_data)
    if isinstance(raw_content, list):
        # Multipart content is the raw user message. Keep it intact and append
        # the omission stub as a text part so vision/file parts remain visible
        # while stale enrichment payloads stay dropped.
        return [
            *raw_content,
            {"type": "text", "text": stub},
            *(part for part in image_parts if part not in raw_content),
        ]
    body = "" if raw_content is None else str(raw_content)
    text = f"{body.rstrip()}\n\n{stub}" if body.strip() else stub
    # Uploaded images stay in history until compaction drops the turn; only their text enrichment decays.
    return [{"type": "text", "text": text}, *image_parts] if image_parts else text


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def rebuild(
    conversation_id: str,
    parent_call_id: str | None = None,
    min_seq: int | None = None,
    conversation: Any | None = None,
) -> list[dict[str, Any]]:
    """Rebuild LLM-compatible conversation history from conversation_parts.

    Fetches parts for the conversation, then filters to the relevant scope.
    For root-level (parent_call_id=None), includes user/agent parts at root
    AND their direct children (tool/sub-agent results).

    Each returned message carries its source part seq under the reserved
    ``_seq`` key (``None``/absent when the part has no integer seq). Callers
    must strip that key before sending the history to an LLM (see
    ``strip_seq_keys``).

    If min_seq is provided, only parts with seq > min_seq are loaded —
    used when a memory checkpoint already covers older messages.

    Root-level rebuilds are cached per-conversation (via ``SharedCache``,
    Redis-backed when available) so repeated calls within the same agent
    turn — and across workers in multi-replica deployments — avoid
    redundant DB queries when no new parts have been appended.
    """
    use_cache = parent_call_id is None and min_seq is None
    cache_key = _cache_key(conversation_id) if use_cache else None
    initial_structural_version = _conversation_structural_version(conversation) if use_cache else None
    initial_append_seq = _conversation_append_seq(conversation) if use_cache else None
    if use_cache and (initial_structural_version is None or initial_append_seq is None):
        initial_structural_version, initial_append_seq = await _get_conversation_snapshot_versions(conversation_id)
    # The cache is only consulted (read AND written) when we hold a concrete
    # structural_version and append_seq to key freshness against. A missing
    # cursor (DB error or an older schema) means we cannot tell whether a
    # cached snapshot still reflects the active rows, so force the full
    # active-rows re-query and never write an unversioned entry that would
    # poison the cache.
    cached_history: list[Any] | None = None
    cached_max_seq: int | None = None
    cached_append_seq: int | None = None
    if cache_key is not None and initial_structural_version is not None and initial_append_seq is not None:
        snapshot = await _history_cache.get(cache_key)
        if isinstance(snapshot, dict) and snapshot.get("schema_version") != _HISTORY_CACHE_SCHEMA_VERSION:
            await _history_cache.delete(cache_key)
            snapshot = None
        if isinstance(snapshot, dict) and snapshot.get("structural_version") == initial_structural_version:
            snapshot_history = snapshot.get("history")
            snapshot_max_seq = snapshot.get("max_seq")
            snapshot_append_seq = snapshot.get("append_seq")
            if (
                isinstance(snapshot_history, list)
                and isinstance(snapshot_max_seq, int)
                and isinstance(snapshot_append_seq, int)
            ):
                cached_history = snapshot_history
                cached_max_seq = snapshot_max_seq
                cached_append_seq = snapshot_append_seq

    if cached_history is not None and cached_append_seq == initial_append_seq:
        return list(cached_history)

    # Full rebuild (cache miss, expired, malformed, or structure changed), or
    # delta rebuild (same structure, ordinary appends only).
    all_parts = await ConversationService.get_conversation_parts(
        conversation_id,
        limit=None,
        min_seq=cached_max_seq if cached_history else min_seq,
        # A cached tool result replays as its summary, never its full output (which may hold every row).
        omit_summarized_tool_output=True,
        hydrate_trace_payloads=False,
    )
    append_delta = (
        initial_append_seq - cached_append_seq
        if cached_append_seq is not None and initial_append_seq is not None
        else None
    )
    # ``append_seq`` also advances for non-part activity, so this count is a
    # conservative lower bound: seeing fewer rows than the cursor delta means
    # at least one append is outside the seq window (or is still invisible).
    out_of_order_delta = (
        append_delta is not None
        and append_delta != 0
        and (
            append_delta < 0
            or not all_parts
            or len(all_parts) < append_delta
            or any(
                isinstance((seq := getattr(part, "seq", None)), int) and seq <= (cached_max_seq or 0)
                for part in all_parts
            )
        )
    )
    if cached_history is not None and (
        _delta_window_splits_compare_group(all_parts)
        or any(is_execution_response_part_type(part.part_type) for part in all_parts)
        or any(_is_artifact_validation_part(part) for part in all_parts)
        or out_of_order_delta
    ):
        # One compare group has to be resolved by a single pass over every
        # variant, a late response needs the cached request row to pair
        # correctly, and a validation result may supersede one the snapshot
        # already replays. These windows can only see the later rows — abandon
        # the snapshot and rebuild from all active rows.
        logger.debug("History cache delta requires full rebuild")
        all_parts = await ConversationService.get_conversation_parts(
            conversation_id,
            limit=None,
            min_seq=min_seq,
            omit_summarized_tool_output=True,
            hydrate_trace_payloads=False,
        )
        cached_history = None
        cached_max_seq = None
        cached_append_seq = None
    if not all_parts:
        return list(cached_history) if cached_history is not None else []

    rebuilder = _HistoryRebuilder(conversation_id, parent_call_id, all_parts)
    rebuilt_history = await asyncio.to_thread(rebuilder.run)
    history = [*cached_history, *rebuilt_history] if cached_history is not None else rebuilt_history
    max_seq = _max_known_seq(cached_max_seq, _max_seq_from_parts(all_parts), _max_seq_from_messages(history))

    if cache_key is not None and initial_structural_version is not None and initial_append_seq is not None and history:
        # Reuse the cursor read at the top of the rebuild instead of a second
        # point read. A concurrent append during the rebuild leaves a stale
        # append_seq in this snapshot, so the next reader takes a full rebuild
        # rather than missing an out-of-order row below max_seq. A concurrent
        # structural mutation keys a different version and forces a full rebuild.
        # Each message carries its source part seq under ``_seq``.
        snapshot = {
            "schema_version": _HISTORY_CACHE_SCHEMA_VERSION,
            "history": list(history),
            "structural_version": initial_structural_version,
            "append_seq": initial_append_seq,
            "max_seq": max_seq,
        }
        _history_cache.set_local(cache_key, snapshot)
        fire_and_forget(
            _history_cache.set(cache_key, snapshot),
            description="history cache snapshot write",
        )

    return history


async def rebuild_in_session(
    conversation_id: str,
    session: AsyncSession,
    *,
    parent_call_id: str | None = None,
    min_seq: int | None = None,
) -> list[dict[str, Any]]:
    """Rebuild canonical history from the caller's transaction, without cache access."""
    from sqlalchemy import text

    from framework.database.connection import require_canonical_tenant_session
    from framework.services.conversation_service import ConversationService

    await require_canonical_tenant_session(session)
    conversation_row = await session.execute(
        text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
        {"conversation_id": conversation_id},
    )
    if conversation_row.first() is None:
        return []

    all_parts = await ConversationService.get_conversation_parts(
        conversation_id,
        limit=None,
        min_seq=min_seq,
        omit_summarized_tool_output=True,
        hydrate_trace_payloads=False,
        session=session,
    )
    if not all_parts:
        return []
    rebuilder = _HistoryRebuilder(conversation_id, parent_call_id, all_parts)
    return await asyncio.to_thread(rebuilder.run)


def _conversation_structural_version(conversation: Any | None) -> int | None:
    if conversation is None:
        return None
    value = getattr(conversation, "structural_version", None)
    return value if isinstance(value, int) else None


def _conversation_append_seq(conversation: Any | None) -> int | None:
    if conversation is None:
        return None
    value = getattr(conversation, "append_seq", None)
    return value if isinstance(value, int) else None


async def _get_conversation_snapshot_versions(conversation_id: str) -> tuple[int | None, int | None]:
    try:
        conversation = await ConversationService.get_conversation(conversation_id)
    except Exception:  # noqa: BLE001 — cache freshness should not break replay fallback
        logger.debug("History cache snapshot cursor lookup failed")
        return None, None
    if conversation is None:
        return None, None
    return _conversation_structural_version(conversation), _conversation_append_seq(conversation)


async def get_sub_agent_scoped_history_cached(
    conversation_id: str,
    tool_name: str,
    before_seq: int,
) -> list[dict[str, Any]]:
    """Return rebuilt sub-agent history using a structural-version-keyed cache.

    Each message carries its source part seq under the reserved ``_seq`` key;
    strip it before sending to an LLM (see ``strip_seq_keys``).

    The returned list container is caller-owned, but message dictionaries are
    shared cache payloads. Treat message dictionaries as immutable; replace list
    entries when pruning/evicting instead of mutating nested values.
    """
    initial_structural_version, initial_append_seq = await _get_conversation_snapshot_versions(conversation_id)
    cache_key = (
        _sub_agent_history_cache_key(conversation_id, tool_name, initial_structural_version)
        if initial_structural_version is not None
        else None
    )

    cached_history: list[Any] | None = None
    cached_max_seq: int | None = None
    cached_before_seq: int | None = None
    cached_append_seq: int | None = None
    cached_invocation_call_ids: list[str] | None = None
    if cache_key is not None and initial_append_seq is not None:
        snapshot = await _sub_agent_history_cache.get(cache_key)
        if isinstance(snapshot, dict) and snapshot.get("schema_version") != _SUB_AGENT_HISTORY_CACHE_SCHEMA_VERSION:
            await _sub_agent_history_cache.delete(cache_key)
            snapshot = None
        if isinstance(snapshot, dict):
            snapshot_history = snapshot.get("history")
            snapshot_max_seq = snapshot.get("max_seq")
            snapshot_before_seq = snapshot.get("before_seq")
            snapshot_append_seq = snapshot.get("append_seq")
            snapshot_invocation_call_ids = snapshot.get("invocation_call_ids")
            if (
                isinstance(snapshot_history, list)
                and isinstance(snapshot_max_seq, int)
                and isinstance(snapshot_before_seq, int)
                and isinstance(snapshot_append_seq, int)
                and isinstance(snapshot_invocation_call_ids, list)
            ):
                cached_history = snapshot_history
                cached_max_seq = snapshot_max_seq
                cached_before_seq = snapshot_before_seq
                cached_append_seq = snapshot_append_seq
                cached_invocation_call_ids = snapshot_invocation_call_ids

    if (
        cached_history is not None
        and cached_before_seq is not None
        and cached_append_seq == initial_append_seq
        and before_seq <= cached_before_seq
    ):
        return _filter_history_before_seq(cached_history, before_seq)

    # Only finished invocations contribute prior memory. A sibling that
    # finished after the snapshot has parts below ``cached_max_seq``, which an
    # incremental read would skip, so a changed finished set rebuilds in full.
    invocation_call_ids = await ConversationService.get_finished_sub_agent_invocation_call_ids(
        conversation_id=conversation_id,
        tool_name=tool_name,
        before_seq=before_seq,
    )
    if not invocation_call_ids:
        return []
    if cached_history is not None and invocation_call_ids != cached_invocation_call_ids:
        cached_history = None
        cached_max_seq = None

    parts = await ConversationService.get_sub_agent_history(
        conversation_id=conversation_id,
        tool_name=tool_name,
        before_seq=before_seq,
        min_seq=cached_max_seq,
    )
    if not parts and cached_history is None:
        return []
    if parts and cached_history is not None and any(is_execution_response_part_type(part.part_type) for part in parts):
        parts = await ConversationService.get_sub_agent_history(
            conversation_id=conversation_id,
            tool_name=tool_name,
            before_seq=before_seq,
            min_seq=None,
        )
        cached_history = None
        cached_max_seq = None

    rebuilt_history = await asyncio.to_thread(build_sub_agent_scoped_history, parts) if parts else []
    history = [*cached_history, *rebuilt_history] if cached_history is not None else rebuilt_history

    if cache_key is not None and initial_append_seq is not None:
        # Reuse the structural_version read at the top instead of a second point
        # read. Ordinary appends to this scoped history are discovered via
        # min_seq=max_seq on the next read; structural mutations key a different
        # entry and force a full scoped rebuild.
        max_seq = _max_known_seq(cached_max_seq, _max_seq_from_parts(parts), _max_seq_from_messages(history))
        payload: dict[str, Any] = {
            "schema_version": _SUB_AGENT_HISTORY_CACHE_SCHEMA_VERSION,
            "structural_version": initial_structural_version,
            "append_seq": initial_append_seq,
            "before_seq": before_seq,
            "max_seq": max_seq,
            "invocation_call_ids": invocation_call_ids,
            "history": list(history),
        }
        await _sub_agent_history_cache.set(cache_key, payload)

    return _filter_history_before_seq(history, before_seq)


# ---------------------------------------------------------------------------
# Internal implementation
# ---------------------------------------------------------------------------


def _min_seq(values: list[int | None]) -> int | None:
    ints = [v for v in values if isinstance(v, int)]
    return min(ints) if ints else None


def _chronological_sort(parts: list[Any]) -> list[Any]:
    """Stable-sort scoped parts into chronological order.

    Parts with an integer ``seq`` sort by it. A part missing ``seq`` (rare —
    e.g. a row written before its seq was assigned) must NOT collapse to 0 and
    jump ahead of every real-seq part; it falls back to its ``started_at`` and,
    failing that, its original position. ``started_at`` is bucketed against the
    seq axis by carrying forward the seq of the most recent preceding real-seq
    part, so a None-seq row stays adjacent to the rows it was persisted between
    rather than at the front. The original index is the final tiebreak, making
    the sort stable for equal keys.
    """

    def started_at_value(part: Any) -> datetime | None:
        value = getattr(part, "started_at", None)
        return value if isinstance(value, datetime) else None

    indexed = list(enumerate(parts))

    def key(item: tuple[int, Any]) -> tuple[int, float, int]:
        idx, part = item
        seq = part.seq if isinstance(part.seq, int) else None
        if seq is not None:
            return (seq, 0.0, idx)
        # No seq: anchor after the last preceding real-seq part (or at the very
        # front when none precedes), then order None-seq peers by started_at.
        carried = 0
        for prior_idx in range(idx - 1, -1, -1):
            prior_seq = parts[prior_idx].seq
            if isinstance(prior_seq, int):
                carried = prior_seq
                break
        started = started_at_value(part)
        ts = started.timestamp() if started is not None else 0.0
        return (carried, ts, idx)

    indexed.sort(key=key)
    return [part for _idx, part in indexed]


def _is_reasoning_segment(part: Any) -> bool:
    return getattr(part, "part_type", None) == AGENT_REASONING_PART_TYPE


def _system_event_inner_block_name(content: str) -> str | None:
    match = _SYSTEM_EVENT_INNER_BLOCK_RE.match(content)
    if match is None:
        return None
    return match.group(1)


def _is_history_hidden_system_event_part(part: Any) -> bool:
    if getattr(part, "part_type", None) not in SYSTEM_EVENT_PART_TYPES:
        return False

    metadata = getattr(part, "extra_metadata", None)
    if not isinstance(metadata, dict):
        return False
    if metadata.get("show_in_history") is False:
        return True
    if metadata.get("show_in_timeline") is not False:
        return False

    content = getattr(part, "content", None)
    if not isinstance(content, str):
        return False

    inner_block_name = _system_event_inner_block_name(content)
    if inner_block_name in _HIDDEN_COMPACTION_EVENT_BLOCKS:
        return True

    if metadata.get("trigger_type") == "history_compaction":
        logger.warning(
            "Hidden history compaction system event has unknown block name; replaying to LLM history",
            data={
                "part_id": getattr(part, "id", None),
                "part_type": getattr(part, "part_type", None),
                "inner_block_name": inner_block_name,
            },
        )
    return False


def drop_superseded_compare_variants(parts: list[Any]) -> list[Any]:
    """Keep at most one compare variant per group in LLM history.

    Compare variants are alternative answers to ONE user turn, each its own root
    execution. Every active ``agent_text`` row becomes an assistant message, so
    an unresolved group would put N consecutive assistant messages into the
    model's context for a single user turn — malformed history that some
    providers reject outright, and that at best teaches the model it answers
    more than once per turn.

    The UI deliberately keeps every variant visible until the user selects one
    (selection soft-replaces the losers), so this filter is what lets those two
    requirements coexist. The lowest variant index wins: variant 0 owns the
    turn's root_call_id, so it is the one every other subsystem already points
    at. Once the user selects, the discarded rows are ``replaced_at`` and never
    reach this function at all.
    """
    variant_roots_by_group: dict[str, str] = {}
    for part in parts:
        root_call_id = getattr(part, "root_call_id", None)
        split = split_compare_variant_root_call_id(root_call_id)
        group = split[0] if split else root_call_id
        if not isinstance(group, str) or not group:
            continue
        incumbent = variant_roots_by_group.get(group)
        if incumbent is None or compare_variant_index(root_call_id) < compare_variant_index(incumbent):
            variant_roots_by_group[group] = root_call_id

    def _keeps(part: Any) -> bool:
        root_call_id = getattr(part, "root_call_id", None)
        split = split_compare_variant_root_call_id(root_call_id)
        if split is None:
            return True
        return variant_roots_by_group.get(split[0]) == root_call_id

    return [part for part in parts if _keeps(part)]


def _is_artifact_validation_part(part: Any) -> bool:
    return (
        getattr(part, "part_type", None) in SYSTEM_EVENT_PART_TYPES
        and part.extra_metadata.get("trigger_type") == SystemEventTriggerType.ARTIFACT_VALIDATION.value
    )


def drop_superseded_artifact_validations(parts: list[Any]) -> list[Any]:
    """Keep only the last artifact validation result of each agent call.

    A call can have several inline artifacts rejected before it answers or runs out of turns. The
    earlier results describe responses the call went on to replace, so replayed history carries the
    last one: why the final attempt failed, or what preceded the corrected answer.
    """
    last_by_call: dict[tuple[Any, Any], Any] = {}
    for part in parts:
        if _is_artifact_validation_part(part):
            last_by_call[(part.parent_call_id, part.root_call_id)] = part
    return [
        part
        for part in parts
        if not _is_artifact_validation_part(part) or last_by_call[(part.parent_call_id, part.root_call_id)] is part
    ]


def _delta_window_splits_compare_group(parts: list[Any]) -> bool:
    """Report whether this delta window holds variants it cannot resolve alone.

    ``drop_superseded_compare_variants`` picks a winner out of the parts handed
    to it. A delta window is only the rows newer than the cached snapshot, so a
    group whose winner already landed in that snapshot gets resolved a second
    time here: the window's own lowest variant survives and is appended after
    the message the snapshot kept — the two consecutive assistant messages per
    user turn that filter exists to prevent.

    Variants reserve their seq blocks in index order, so a group's earlier
    variants always sit below the window. A variant handle whose group base has
    no rows in the window therefore means the rest of the group is behind the
    snapshot cursor, and only a rebuild over all active rows can weigh every
    variant at once.
    """
    variant_groups: set[str] = set()
    root_call_ids: set[str] = set()
    for part in parts:
        root_call_id = getattr(part, "root_call_id", None)
        if not isinstance(root_call_id, str) or not root_call_id:
            continue
        root_call_ids.add(root_call_id)
        split = split_compare_variant_root_call_id(root_call_id)
        if split is not None:
            variant_groups.add(split[0])
    return not variant_groups.issubset(root_call_ids)


@dataclass
class _TextSegment:
    """One ``agent_text`` row's contribution to the rebuilt history.

    Each row is a distinct provider turn, so its signed ``thinking_blocks`` and
    the reasoning rows that preceded it stay bound to it instead of being merged
    across turns.
    """

    content: str | None
    seq: int | None
    thinking_blocks: list[dict[str, Any]] | None
    reasoning_provenance: dict[str, Any] | None
    reasoning: str | None
    # OpenAI encrypted reasoning payload persisted on the agent_text row of a
    # tool-LESS turn (``_complete_or_record_turn_text``). ``None`` when the row
    # carried none, mirroring how a tool turn reads it off its tool_request row.
    reasoning_items: dict[str, Any] | None = None
    citation_source: dict[str, Any] | None = None


class _HistoryRebuilder:
    """Stateful builder that converts scoped conversation parts into LLM messages."""

    def __init__(
        self,
        conversation_id: str,
        parent_call_id: str | None,
        all_parts: list[Any],
    ):
        self._conversation_id = conversation_id
        self._parent_call_id = parent_call_id

        self._history: list[dict[str, Any]] = []

        # Populated during _scope_parts
        self._scoped_parts: list[Any] = []
        self._user_turns_after_by_part_identity: dict[tuple[str, Any], int] = {}

        # Populated during _index_request_response_pairs
        self._request_parts_by_call_id: dict[str, Any] = {}
        self._response_parts_by_call_id: dict[str, Any] = {}

        # Pre-process
        self._scope_parts(all_parts)
        self._index_real_user_turn_ages()

    # -- Stage 1: scope -------------------------------------------------------

    def _scope_parts(self, all_parts: list[Any]) -> None:
        """Separate root parts and build children index, then scope to the
        requested parent_call_id."""
        # Hidden compaction context is UI/metadata-only in every rebuilt
        # history scope; the visible compaction event remains replayable.
        filtered_parts = drop_superseded_artifact_validations(
            drop_superseded_compare_variants([p for p in all_parts if not _is_history_hidden_system_event_part(p)])
        )

        root_parts: list[Any] = []
        children_by_parent: dict[str, list[Any]] = {}
        for p in filtered_parts:
            if p.parent_call_id is None:
                root_parts.append(p)
            else:
                children_by_parent.setdefault(p.parent_call_id, []).append(p)

        if self._parent_call_id is None:
            # Root scope: root parts + direct tool/sub-agent children of root agents
            root_agent_call_ids = {
                p.call_id
                for p in root_parts
                if getattr(p, "part_type", None) in AGENT_TRANSCRIPT_PART_TYPES and p.call_id
            }
            execution_anchor_call_ids = set(root_agent_call_ids)
            for p in filtered_parts:
                if (
                    p.parent_call_id
                    and p.root_call_id == p.parent_call_id
                    and (is_execution_request_part_type(p.part_type) or is_execution_response_part_type(p.part_type))
                ):
                    execution_anchor_call_ids.add(p.parent_call_id)

            scoped = list(root_parts)
            seen_part_ids = {part_id for p in scoped if (part_id := getattr(p, "id", None)) is not None}
            for call_id in execution_anchor_call_ids:
                for child in children_by_parent.get(call_id, []):
                    if is_execution_request_part_type(child.part_type) or is_execution_response_part_type(
                        child.part_type
                    ):
                        child_id = getattr(child, "id", None)
                        if child_id is not None and child_id in seen_part_ids:
                            continue
                        if child_id is not None:
                            seen_part_ids.add(child_id)
                        scoped.append(child)
            scoped = _chronological_sort(scoped)
        else:
            # Sub-agent scope: only parts under the given parent
            scoped = _chronological_sort(children_by_parent.get(self._parent_call_id, []))

        self._scoped_parts = scoped

    def _index_real_user_turn_ages(self) -> None:
        running = 0
        for part in reversed(self._scoped_parts):
            if not _is_real_user_part(part):
                continue
            part_age_key = _part_age_key(part)
            self._user_turns_after_by_part_identity[part_age_key] = running
            running += 1

    # -- Stage 2: index request/response pairs --------------------------------

    def _index_request_response_pairs(self) -> None:
        """Build request/response lookup dicts and validate uniqueness."""
        conv = self._conversation_id
        parent = self._parent_call_id

        for part in self._scoped_parts:
            call_id = part.call_id
            if not isinstance(call_id, str) or not call_id.strip():
                continue

            if is_execution_request_part_type(part.part_type):
                existing = self._request_parts_by_call_id.get(call_id)
                if existing is not None and existing.id != part.id:
                    logger.warning(
                        "Duplicate execution request rows; keeping latest",
                        data={"call_id": call_id, "conversation_id": conv, "parent_call_id": parent},
                    )
                self._request_parts_by_call_id[call_id] = part

            elif is_execution_response_part_type(part.part_type):
                existing = self._response_parts_by_call_id.get(call_id)
                if existing is not None and existing.id != part.id:
                    logger.warning(
                        "Duplicate execution response rows; keeping latest",
                        data={"call_id": call_id, "conversation_id": conv, "parent_call_id": parent},
                    )
                self._response_parts_by_call_id[call_id] = part

        orphan_response_ids = [
            cid for cid in self._response_parts_by_call_id if cid not in self._request_parts_by_call_id
        ]
        for cid in orphan_response_ids:
            logger.warning(
                "Skipping orphan execution response without matching request",
                data={"call_id": cid, "conversation_id": conv, "parent_call_id": parent},
            )
            del self._response_parts_by_call_id[cid]

    # -- Stage 3: build messages -----------------------------------------------

    def _build_messages(self) -> None:
        """Walk scoped_parts sequentially and build the LLM message list."""
        parts = self._scoped_parts
        n = len(parts)
        i = 0

        while i < n:
            part = parts[i]

            if part.part_type == "user":
                self._append_user_message(part)
                i += 1

            elif part.part_type in SYSTEM_EVENT_PART_TYPES:
                # Stored system-authored context/event rows replay as user-role messages because:
                # 1. Some LLM APIs don't support multiple system messages
                # 2. User-role context is more reliably attended to for injected content
                # 3. The content is not LLM instructions but factual context (e.g., compaction markers)
                #
                # They carry the same ``<sent_at/>`` anchor as real user turns:
                # an event says *when* something happened, and goal-transition
                # events are read as a timeline, so an undated one is close to
                # useless. The anchor is byte-stable for the same reason it is
                # on user turns -- it derives from the part's immutable
                # ``started_at``, never from a clock read at assembly.
                event_message: dict[str, Any] = {"role": MessageRole.USER, "content": part.content or ""}
                stamp_user_message(event_message, part.started_at)
                self._append(
                    event_message,
                    part.seq if isinstance(part.seq, int) else None,
                )
                i += 1

            elif getattr(part, "part_type", None) in AGENT_TRANSCRIPT_PART_TYPES:
                # Collect the consecutive transcript run into one segment per
                # ``agent_text`` row. Each text row is a distinct provider turn:
                # its signed Anthropic ``thinking_blocks`` (on the row's
                # ``extra_metadata``, written by the agent turn persistence
                # path) must ride on its OWN assistant message, not be merged
                # across turns. Reasoning rows accumulate into the pending buffer and
                # attach to the next text row's segment (matching the sub-agent
                # rebuild and the live path in tool_executor.py).
                segments: list[_TextSegment] = []
                pending_reasoning: list[str] = []
                while i < n and getattr(parts[i], "part_type", None) in AGENT_TRANSCRIPT_PART_TYPES:
                    cur = parts[i]
                    if _is_reasoning_segment(cur):
                        if cur.content:
                            pending_reasoning.append(cur.content)
                        i += 1
                        continue
                    segments.append(
                        _TextSegment(
                            content=cur.content or None,
                            seq=cur.seq if isinstance(cur.seq, int) else None,
                            thinking_blocks=_thinking_blocks_from_part(cur),
                            reasoning_provenance=_reasoning_provenance_from_part(cur),
                            reasoning="\n\n".join(pending_reasoning) if pending_reasoning else None,
                            reasoning_items=_reasoning_items_from_part(cur),
                            citation_source=_citation_response_hint(cur),
                        )
                    )
                    pending_reasoning = []
                    i += 1

                tool_parts, i = self._collect_tool_request_parts(parts, i, n)
                # Reasoning persisted after the last text row (or with no text row
                # at all) belongs to the turn the tool calls / final answer close
                # out; carry it on the trailing segment so it isn't dropped.
                trailing_reasoning = "\n\n".join(pending_reasoning) if pending_reasoning else None

                self._emit_transcript_segments(segments, tool_parts, trailing_reasoning)

            elif is_execution_request_part_type(part.part_type):
                tool_parts, i = self._collect_tool_request_parts(parts, i, n)
                tool_seqs = [tp.seq if isinstance(tp.seq, int) else None for tp in tool_parts]
                seq_hint = _min_seq(tool_seqs)
                self._append_assistant_tool_turn(tool_parts, seq_hint=seq_hint)

            elif is_execution_response_part_type(part.part_type):
                i += 1
            else:
                i += 1

    def _emit_transcript_segments(
        self,
        segments: list[_TextSegment],
        tool_parts: list[Any],
        trailing_reasoning: str | None,
    ) -> None:
        """Emit assistant messages for one consecutive transcript run.

        Every ``agent_text`` row before the turn's tool calls becomes its own
        assistant message so each row's signed ``thinking_blocks`` ride on the
        turn that produced them. The turn's tool calls (and any reasoning that
        followed the last text row) attach to the final text row; when the turn
        has reasoning but no text body, a reasoning-only assistant message is
        still emitted so the reasoning isn't dropped.
        """
        # Standalone assistant messages for every text row except the last —
        # the last carries the turn's tool calls / trailing reasoning.
        for seg in segments[:-1]:
            self._emit_standalone_segment(seg)

        last = segments[-1] if segments else None
        last_reasoning = last.reasoning if last is not None else None
        reasoning_content = "\n\n".join(r for r in (last_reasoning, trailing_reasoning) if r) or None

        if tool_parts:
            seq_hint = last.seq if last is not None and last.seq is not None else None
            if seq_hint is None:
                seq_hint = _min_seq([tp.seq if isinstance(tp.seq, int) else None for tp in tool_parts])
            self._append_assistant_tool_turn(
                tool_parts,
                last.content if last is not None else None,
                seq_hint=seq_hint,
                reasoning_content=reasoning_content,
                thinking_blocks=last.thinking_blocks if last is not None else None,
                reasoning_provenance=last.reasoning_provenance if last is not None else None,
                citation_source=last.citation_source if last is not None else None,
            )
            return

        if last is not None:
            self._emit_standalone_segment(
                _TextSegment(
                    content=last.content,
                    seq=last.seq,
                    thinking_blocks=last.thinking_blocks,
                    reasoning_provenance=last.reasoning_provenance,
                    reasoning=reasoning_content,
                    reasoning_items=last.reasoning_items,
                    citation_source=last.citation_source,
                )
            )
        elif reasoning_content:
            # Reasoning-only turn with no text body and no tool calls (e.g. a
            # final turn that emitted only reasoning). Emit it so the reasoning
            # round-trips instead of vanishing.
            msg: dict[str, Any] = {"role": MessageRole.ASSISTANT}
            _attach_assistant_reasoning(
                msg,
                reasoning_content=reasoning_content,
                thinking_blocks=None,
                reasoning_provenance=None,
                reasoning_items=None,
            )
            self._append(msg, None)

    def _emit_standalone_segment(self, seg: _TextSegment) -> None:
        """Emit one text row as a standalone (no-tool) assistant message.

        Rows with neither content, reasoning, nor signed thinking blocks carry
        nothing the LLM needs and are skipped.
        """
        if not seg.content and not seg.reasoning and not seg.thinking_blocks and not seg.reasoning_items:
            return
        msg: dict[str, Any] = {"role": MessageRole.ASSISTANT}
        if seg.content and seg.content.strip():
            msg["content"] = seg.content
        _attach_assistant_reasoning(
            msg,
            reasoning_content=seg.reasoning,
            thinking_blocks=seg.thinking_blocks,
            reasoning_provenance=seg.reasoning_provenance,
            reasoning_items=seg.reasoning_items,
        )
        if seg.citation_source is not None:
            msg[CITATION_SOURCE_HINT_KEY] = seg.citation_source
        self._append(msg, seg.seq)

    # -- Stage 4: validate integrity -------------------------------------------

    def _validate_integrity(self) -> None:
        """Strip malformed or unpaired tool turns so the LLM sees a clean history.

        Root-scope only: tree-scoping can surface tool turns whose paired
        request/response rows land in different scopes or arrive duplicated, so
        cross-message pairing must be validated here. The sub-agent rebuild
        assembles each turn linearly and pairs every tool_call with a
        result/placeholder inline, so it needs no equivalent pass.

        Enforces three invariants on the output, logging warnings (not
        raising) when any are violated so a single bad turn doesn't drop the
        entire conversation:

        1. Every assistant message with ``tool_calls`` has non-empty, unique
           tool_call ids (unique across the whole history).
        2. Every assistant-declared tool_call id has a matching tool-result
           message downstream.
        3. Every tool-result message references a tool_call id declared by
           some kept assistant message.

        The method is structured as two passes: one to index valid
        declarations/results and mark malformed messages, one to resolve
        cross-message pairing and decide the final set of indices to drop.
        """
        conv = self._conversation_id
        parent = self._parent_call_id

        # Pass 1: index valid tool-call declarations and tool-result references,
        # marking malformed assistant and tool messages for removal.
        removable: set[int] = set()
        tool_call_parent: dict[str, int] = {}  # tc_id -> assistant message index
        tool_call_result: dict[str, list[int]] = {}  # tc_id -> tool-result message indices

        for idx, msg in enumerate(self._history):
            role = normalize_role(msg.get("role"))

            if role == "assistant":
                tool_calls = msg.get("tool_calls")
                if not isinstance(tool_calls, list) or not tool_calls:
                    continue

                declared_here: list[str] = []
                seen_in_msg: set[str] = set()
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        removable.add(idx)
                        declared_here.clear()
                        break
                    tc_id = tc.get("id")
                    if not isinstance(tc_id, str) or not tc_id.strip():
                        logger.warning(
                            "Stripping assistant message with tool call missing id",
                            data={"conversation_id": conv, "parent_call_id": parent},
                        )
                        removable.add(idx)
                        declared_here.clear()
                        break
                    if tc_id in seen_in_msg or tc_id in tool_call_parent:
                        logger.warning(
                            "Stripping assistant message with duplicate tool call id",
                            data={"tool_call_id": tc_id, "conversation_id": conv, "parent_call_id": parent},
                        )
                        removable.add(idx)
                        declared_here.clear()
                        break
                    seen_in_msg.add(tc_id)
                    declared_here.append(tc_id)

                for tc_id in declared_here:
                    tool_call_parent[tc_id] = idx

            elif role == "tool":
                tc_id = msg.get("tool_call_id")
                if not isinstance(tc_id, str) or not tc_id.strip():
                    logger.warning(
                        "Stripping tool message missing tool_call_id",
                        data={"conversation_id": conv, "parent_call_id": parent},
                    )
                    removable.add(idx)
                    continue
                tool_call_result.setdefault(tc_id, []).append(idx)

        # Pass 2: resolve pairing.
        # - Orphan tool results (no matching declared parent) → drop.
        # - Assistant messages whose declared tool_calls lack results → drop
        #   the parent *and* any tool-result messages it co-declared.
        for tc_id, result_indices in tool_call_result.items():
            if tc_id not in tool_call_parent:
                logger.warning(
                    "Stripping orphan tool result",
                    data={"tool_call_id": tc_id, "conversation_id": conv, "parent_call_id": parent},
                )
                removable.update(result_indices)
            elif len(result_indices) > 1:
                logger.warning(
                    "Stripping duplicate tool results",
                    data={"tool_call_id": tc_id, "conversation_id": conv, "parent_call_id": parent},
                )
                removable.update(result_indices[1:])

        incomplete_parents: set[int] = {
            parent_idx
            for tc_id, parent_idx in tool_call_parent.items()
            if parent_idx not in removable and tc_id not in tool_call_result
        }
        if incomplete_parents:
            missing_ids = sorted(
                tc_id for tc_id, parent_idx in tool_call_parent.items() if parent_idx in incomplete_parents
            )
            logger.warning(
                "Tool calls missing results; stripping those tool turns",
                data={"missing_tool_call_ids": missing_ids, "conversation_id": conv, "parent_call_id": parent},
            )
            removable.update(incomplete_parents)
            # Also strip any sibling tool-result messages declared by the now-stripped parents.
            for tc_id, parent_idx in tool_call_parent.items():
                if parent_idx in incomplete_parents and tc_id in tool_call_result:
                    removable.update(tool_call_result[tc_id])

        if removable:
            self._history = [msg for i, msg in enumerate(self._history) if i not in removable]

    # -- Orchestrator ----------------------------------------------------------

    def run(self) -> list[dict[str, Any]]:
        """Execute all stages and return LLM messages with ``_seq`` stamped."""
        if not self._scoped_parts:
            return []

        self._index_request_response_pairs()
        self._build_messages()
        self._validate_integrity()
        return self._history

    # -- Helpers ---------------------------------------------------------------

    def _append(self, message: dict[str, Any], seq: int | None) -> None:
        if seq is not None:
            message[SEQ_KEY] = seq
        self._history.append(message)

    def _append_user_message(self, part: Any) -> None:
        enrichment_data = part.enrichment_data if isinstance(part.enrichment_data, dict) else {}
        has_persisted_turn_input = TURN_INPUT_ENRICHMENT_KEY in enrichment_data
        is_real_user_part = _is_real_user_part(part)
        user_turns_after = (
            self._user_turns_after_by_part_identity.get(_part_age_key(part), 0) if is_real_user_part else 0
        )
        try:
            replay_content = extract_turn_input_content(enrichment_data.get(TURN_INPUT_ENRICHMENT_KEY))
        except (ValueError, TypeError, KeyError):
            logger.warning(
                "Invalid persisted user turn input; falling back to raw content",
                data={"conversation_id": self._conversation_id, "part_id": getattr(part, "part_id", "?")},
            )
            replay_content = None
        if (
            has_persisted_turn_input
            and is_real_user_part
            # ``user_turns_after`` counts strictly newer real user turns. A
            # TTL of 3 keeps ages 0, 1, and 2; age 3 and older are stale.
            and user_turns_after > (_history_replay_enrichment_ttl_user_turns() - 1)
        ):
            user_content = _decay_replayed_user_enrichment(
                part.content,
                enrichment_data,
                attachment_image_parts(replay_content),
            )
        else:
            user_content = replay_content if replay_content is not None else (part.content or "")
        message: dict[str, Any] = {"role": MessageRole.USER, "content": user_content}
        attach_child_notice_result(message, part)
        stamp_user_message(message, part.started_at)
        # Parent-agent continuation injections replay as user-role rows but are
        # not real user turns. Carry the hydration-retention marker so the
        # eviction sweep treats them the same as the live-injected dicts; the
        # LLM service strips it before the provider call.
        extra = part.extra_metadata if isinstance(getattr(part, "extra_metadata", None), dict) else {}
        if extra.get("injected") and extra.get("message_kind") == "parent_agent_message":
            message[INJECTED_CONTINUATION_KEY] = True
        self._append(
            message,
            part.seq if isinstance(part.seq, int) else None,
        )

    @staticmethod
    def _collect_tool_request_parts(parts: list[Any], start: int, n: int) -> tuple[list[Any], int]:
        tool_parts: list[Any] = []
        idx = start
        while idx < n and is_execution_request_part_type(parts[idx].part_type):
            tool_parts.append(parts[idx])
            idx += 1
        return tool_parts, idx

    def _build_tool_calls(self, tool_parts: list[Any]) -> list[dict[str, Any]]:
        tool_calls: list[dict[str, Any]] = []
        for tp in tool_parts:
            tc_id = tp.call_id
            if not isinstance(tc_id, str) or not tc_id.strip():
                logger.warning(
                    "Skipping tool/sub-agent part missing call_id",
                    data={
                        "conversation_id": self._conversation_id,
                        "parent_call_id": self._parent_call_id,
                        "part_id": getattr(tp, "part_id", "?"),
                    },
                )
                continue
            tool_call: dict[str, Any] = {
                "id": tc_id,
                "type": "function",
                "function": {
                    "name": tp.tool_name or "",
                    "arguments": replayed_tool_call_arguments(
                        tp.tool_name or "", tp.input_data, self._response_part_for_request(tp)
                    )
                    if tp.input_data
                    else "{}",
                },
            }
            thought_signature = _thought_signature_from_part(tp)
            if thought_signature:
                tool_call["provider_specific_fields"] = {"thought_signature": thought_signature}
            tool_calls.append(tool_call)
        return tool_calls

    def _response_part_for_request(self, tp: Any) -> Any | None:
        tc_id = tp.call_id
        if not isinstance(tc_id, str) or not tc_id.strip():
            return None
        return self._response_parts_by_call_id.get(tc_id)

    def _build_tool_result(self, tp: Any) -> str:
        response_part = self._response_part_for_request(tp)
        source = response_part or tp

        cached = _cached_tool_result_summary(source)
        if cached is not None:
            return _tool_result_to_json_string_with_retrieval_source(
                cached,
                retrieval_view="summary",
                source_part=source,
                tool_name=source.tool_name,
                tool_call_id=tp.call_id,
            )

        if _is_completed_without_output_marker(source.output_data, source.tool_name):
            return _completed_without_output_content(source.tool_name, tp.call_id)
        if source.output_data is not None:
            return _tool_result_to_json_string_with_retrieval_source(
                tool_result_from_storage(source.output_data, metadata=getattr(source, "extra_metadata", None)),
                source_part=source,
                tool_name=source.tool_name,
                tool_call_id=tp.call_id,
                error_result=source.status == "failed",
            )
        if source.error_info:
            return _tool_result_to_json_string_with_retrieval_source(
                source.error_info,
                source_part=source,
                tool_name=source.tool_name,
                tool_call_id=tp.call_id,
                error_result=True,
            )
        if source.status in {"running", "queued"} and response_part is None:
            return json.dumps({"status": source.status, "mode": "non_blocking", "tool_call_id": tp.call_id})
        if source.status == "cancelled":
            return json.dumps({"status": "cancelled", "tool_call_id": tp.call_id})
        if source.status == "failed":
            return "Tool call failed"
        if source.status == "completed" and source.output_data is None:
            return _completed_without_output_content(source.tool_name, tp.call_id)
        # No response row and no recognized terminal/non-blocking status: the
        # run was interrupted (cancellation, crash, abort) before the result
        # was persisted. Use the same informative placeholder as the sub-agent
        # scope rather than a bare "No output".
        if response_part is None:
            return _INTERRUPTED_TOOL_PLACEHOLDER
        return ""

    def _append_tool_results(self, tool_parts: list[Any]) -> None:
        def _result_seq(tp: Any) -> int | None:
            rp = self._response_part_for_request(tp)
            seq_source = rp if rp is not None else tp
            return seq_source.seq if isinstance(seq_source.seq, int) else None

        seq_cache: dict[str, int | None] = {}
        for tp in tool_parts:
            cid = tp.call_id
            if isinstance(cid, str) and cid.strip():
                seq_cache[cid] = _result_seq(tp)

        for tp in sorted(
            tool_parts,
            key=lambda part: (seq_cache.get(part.call_id, 0) or 0, str(part.call_id or "")),
        ):
            tc_id = tp.call_id
            if not isinstance(tc_id, str) or not tc_id.strip():
                continue
            response_part = self._response_part_for_request(tp)
            source = response_part or tp
            cached = _cached_tool_result_summary(source)
            message: dict[str, Any] = {
                "role": MessageRole.TOOL,
                "tool_call_id": tc_id,
                "name": tp.tool_name,
                "content": self._build_tool_result(tp) or "No output",
            }
            if cached is not None:
                message[CACHED_TOOL_RESULT_KEY] = cached
            citation_source = _citation_tool_hint(source)
            if citation_source is not None:
                message[CITATION_SOURCE_HINT_KEY] = citation_source
            self._append(message, seq_cache.get(tc_id))

    def _append_assistant_tool_turn(
        self,
        tool_parts: list[Any],
        content: str | None = None,
        *,
        seq_hint: int | None = None,
        reasoning_content: str | None = None,
        thinking_blocks: list[dict[str, Any]] | None = None,
        reasoning_provenance: dict[str, Any] | None = None,
        citation_source: dict[str, Any] | None = None,
    ) -> None:
        tool_parts = _dedupe_tool_request_parts(tool_parts)
        if thinking_blocks is None:
            thinking_blocks = _thinking_blocks_from_tool_parts(tool_parts)
        if reasoning_provenance is None:
            reasoning_provenance = _reasoning_provenance_from_tool_parts(tool_parts)
        tool_calls = self._build_tool_calls(tool_parts)
        if not tool_calls:
            if content:
                msg: dict[str, Any] = {"role": MessageRole.ASSISTANT, "content": content}
                _attach_assistant_reasoning(
                    msg,
                    reasoning_content=reasoning_content,
                    thinking_blocks=thinking_blocks,
                    reasoning_provenance=reasoning_provenance,
                    reasoning_items=None,
                )
                if citation_source is not None:
                    msg[CITATION_SOURCE_HINT_KEY] = citation_source
                self._append(msg, seq_hint)
            return
        msg = {
            "role": MessageRole.ASSISTANT,
            "tool_calls": tool_calls,
        }
        if content:
            msg["content"] = content
        _attach_assistant_reasoning(
            msg,
            reasoning_content=reasoning_content,
            thinking_blocks=thinking_blocks,
            reasoning_provenance=reasoning_provenance,
            reasoning_items=_reasoning_items_from_tool_parts(tool_parts),
        )
        if citation_source is not None:
            msg[CITATION_SOURCE_HINT_KEY] = citation_source
        self._append(msg, seq_hint)
        self._append_tool_results(tool_parts)


# ---------------------------------------------------------------------------
# Sub-agent scoped history rebuild (pure, no I/O).
# ---------------------------------------------------------------------------


# Placeholder content for a ``tool`` message whose persisted request has no
# terminal completion/result evidence (cancellation, crash, abort). The
# chat-completion contract requires every ``tool_calls`` entry to be followed by
# a matching ``tool`` message, so both scopes synthesize this rather than leave
# the turn unpaired.
_INTERRUPTED_TOOL_PLACEHOLDER = "Tool execution was interrupted before completion."


def is_background_tool_request(part: Any) -> bool:
    """Whether a request dispatched non-blocking background work (same rule as the timeline)."""
    input_data = getattr(part, "input_data", None)
    return isinstance(input_data, dict) and input_data.get("blocking") is False


def _unanswered_request_content(part: Any, tool_call_id: str | None) -> str:
    """Model-visible result for a scoped request with no response row.

    A queued or running background dispatch is live work; a foreground request
    left running belongs to a lost worker, so it was interrupted.
    """
    status = getattr(part, "status", None)
    if status in {"running", "queued"} and is_background_tool_request(part):
        return json.dumps({"status": status, "mode": "non_blocking", "tool_call_id": tool_call_id})
    if status == "cancelled":
        return json.dumps({"status": "cancelled", "tool_call_id": tool_call_id})
    if status == "failed":
        return "Tool call failed"
    if status == "completed":
        return _completed_without_output_content(getattr(part, "tool_name", None), tool_call_id)
    return _INTERRUPTED_TOOL_PLACEHOLDER


def _completed_without_output_content(tool_name: str | None, tool_call_id: str | None) -> str:
    return tool_result_to_json_string(
        completed_without_output_tool_result(tool_name),
        tool_name=tool_name,
        tool_call_id=tool_call_id,
    )


def _is_completed_without_output_marker(output_data: Any, tool_name: str | None) -> bool:
    return isinstance(output_data, dict) and output_data == completed_without_output_tool_result(tool_name)


def _dedupe_tool_request_parts(tool_parts: list[Any]) -> list[Any]:
    """Collapse duplicate-``call_id`` tool_request rows, keeping the latest.

    A benign persistence retry can write the same ``call_id`` twice. Left
    unmerged, ``_build_tool_calls`` emits two identical ``tool_call`` ids and
    ``_validate_integrity`` strips the whole assistant turn (and its result) on
    the duplicate-id branch. The root path dedupes here so one tool_call + one
    result survive, matching the sub-agent rebuild's within-turn dedup.
    Parts without a usable call_id are left untouched (``_build_tool_calls`` /
    ``_append_tool_results`` skip them).
    """
    last_index_by_call_id: dict[str, int] = {}
    deduped: list[Any] = []
    for tp in tool_parts:
        call_id = getattr(tp, "call_id", None)
        if not isinstance(call_id, str) or not call_id.strip():
            deduped.append(tp)
            continue
        prior = last_index_by_call_id.get(call_id)
        if prior is None:
            last_index_by_call_id[call_id] = len(deduped)
            deduped.append(tp)
        else:
            deduped[prior] = tp
    return deduped


def _thinking_blocks_from_part(part: Any) -> list[dict[str, Any]] | None:
    """Read Anthropic signed extended-thinking blocks off a persisted part.

    Text turns store them on the assistant row; tool-only turns store them on
    their first request row. Rebuilders re-attach them to the assistant
    message so Anthropic accepts the chained request (it rejects a turn whose
    signed thinking blocks aren't replayed verbatim).
    """
    extra = getattr(part, "extra_metadata", None)
    if not isinstance(extra, dict):
        return None
    blocks = extra.get("thinking_blocks")
    return blocks if isinstance(blocks, list) and blocks else None


def _reasoning_provenance_from_part(part: Any) -> dict[str, Any] | None:
    """Read signed-block provenance, preserving an explicit legacy-missing state."""
    blocks = _thinking_blocks_from_part(part)
    if blocks is None:
        return None
    extra = getattr(part, "extra_metadata", None)
    provenance = extra.get(REASONING_PROVENANCE_KEY) if isinstance(extra, dict) else None
    if isinstance(provenance, dict):
        return dict(provenance)
    return dict(REASONING_PROVENANCE_LEGACY_MISSING)


def _thinking_blocks_from_tool_parts(tool_parts: list[Any]) -> list[dict[str, Any]] | None:
    """Return the signed blocks persisted on the first tool request carrying them."""
    for part in tool_parts:
        blocks = _thinking_blocks_from_part(part)
        if blocks is not None:
            return blocks
    return None


def _reasoning_provenance_from_tool_parts(tool_parts: list[Any]) -> dict[str, Any] | None:
    """Return provenance from the first tool request carrying signed blocks."""
    for part in tool_parts:
        provenance = _reasoning_provenance_from_part(part)
        if provenance is not None:
            return provenance
    return None


def _attach_assistant_reasoning(
    msg: dict[str, Any],
    *,
    reasoning_content: str | None,
    thinking_blocks: list[dict[str, Any]] | None,
    reasoning_provenance: dict[str, Any] | None,
    reasoning_items: dict[str, Any] | None,
) -> None:
    """Attach the turn's reasoning metadata to a rebuilt assistant message.

    One source of truth for what a reconstructed assistant turn carries, used
    by both the root and sub-agent rebuilders so they round-trip the same
    provider-specific reasoning the live path puts on the in-memory assistant
    message (tool_executor.py:541-558): the Anthropic-signed ``thinking_blocks``,
    the ``reasoning_content`` text, and the OpenAI encrypted ``reasoning_items``
    payload. Gemini ``thought_signature`` rides per tool_call, not here.
    """
    if reasoning_content:
        msg["reasoning_content"] = reasoning_content
    if thinking_blocks:
        msg["thinking_blocks"] = thinking_blocks
        if reasoning_provenance is not None:
            msg[REASONING_PROVENANCE_KEY] = dict(reasoning_provenance)
    if reasoning_items is not None:
        msg["reasoning_items"] = reasoning_items


def _reasoning_items_from_part(part: Any) -> dict[str, Any] | None:
    """Read the OpenAI encrypted reasoning payload persisted on one part.

    A tool-calling turn writes ``reasoning_items`` on its first tool_request
    row; a tool-LESS final turn writes it on its ``agent_text`` row (via
    ``_complete_or_record_turn_text``). Both round-trip the same payload so
    ``_messages_to_responses_input`` can replay reasoning items when the
    conversation is rebuilt without ``previous_response_id``.
    """
    extra = getattr(part, "extra_metadata", None)
    if not isinstance(extra, dict):
        return None
    payload = extra.get("reasoning_items")
    return payload if isinstance(payload, dict) and payload else None


def _reasoning_items_from_tool_parts(tool_parts: list[Any]) -> dict[str, Any] | None:
    """Read the turn's persisted OpenAI encrypted reasoning payload.

    ``ToolExecutor`` writes it on the turn's first tool_request row
    (``extra_metadata["reasoning_items"]``); re-attach it to the rebuilt
    assistant message so ``_messages_to_responses_input`` can replay
    reasoning items when the in-flight tool loop is rebuilt without
    ``previous_response_id``.
    """
    for part in tool_parts:
        payload = _reasoning_items_from_part(part)
        if payload is not None:
            return payload
    return None


def _thought_signature_from_part(part: Any) -> str | None:
    """Read the persisted Gemini thought signature off a tool_request row.

    ``ToolExecutor`` writes it per row (``extra_metadata["thought_signature"]``);
    rebuilders re-attach it as ``provider_specific_fields`` on the rebuilt
    tool_calls entry — the input field LiteLLM folds back into the Gemini
    ``functionCall`` part on replay.
    """
    extra = getattr(part, "extra_metadata", None)
    if not isinstance(extra, dict):
        return None
    signature = extra.get("thought_signature")
    return signature if isinstance(signature, str) and signature else None


def tool_call_from_request_part(part: Any, response: Any | None) -> dict[str, Any] | None:
    """Reconstruct an OpenAI-format tool_call dict from a persisted tool_request part and its response part."""
    call_id = part.call_id or part.id
    if not call_id:
        return None
    tool_name = part.tool_name or ""
    input_data = part.input_data
    if isinstance(input_data, dict):
        arguments = input_data
    else:
        logger.warning(
            "Coercing non-dict tool_request input_data to empty arguments during history rebuild",
            event="history_rebuild.tool_request_input_data_not_dict",
            data={
                "call_id": call_id,
                "tool_name": tool_name,
                "input_data_type": type(input_data).__name__,
            },
        )
        arguments = {}
    arguments_json = replayed_tool_call_arguments(tool_name, arguments, response)
    tool_call: dict[str, Any] = {
        "id": call_id,
        "type": "function",
        "function": {
            "name": tool_name,
            "arguments": arguments_json,
        },
    }
    thought_signature = _thought_signature_from_part(part)
    if thought_signature:
        tool_call["provider_specific_fields"] = {"thought_signature": thought_signature}
    return tool_call


def format_tool_response_content(part: Any) -> str:
    """Serialize a persisted tool_response part's output into a tool-message content string.

    Routes through ``tool_result_to_json_string`` so the sub-agent rebuild
    applies the same size-bounding as the root rebuild (``_build_tool_result``)
    and the live ``ToolExecutor.execute()`` path —
    an oversized result must be truncated identically on rebuild and live.

    A ``cache=`` tool's compact summary wins over the full ``output_data`` for
    the same reason it does in the root rebuild: the payload is already in the
    result cache, so replaying it inline into a re-delegated sub-agent's scoped
    history is pure token waste.
    """
    cached = _cached_tool_result_summary(part)
    if cached is not None:
        return _tool_result_to_json_string_with_retrieval_source(
            cached,
            retrieval_view="summary",
            source_part=part,
            tool_name=part.tool_name,
            tool_call_id=part.call_id,
        )
    if _is_completed_without_output_marker(part.output_data, part.tool_name) or (
        part.status == "completed" and part.output_data is None
    ):
        return _completed_without_output_content(part.tool_name, part.call_id)
    if part.output_data is not None:
        return _tool_result_to_json_string_with_retrieval_source(
            tool_result_from_storage(part.output_data, metadata=getattr(part, "extra_metadata", None)),
            source_part=part,
            tool_name=part.tool_name,
            tool_call_id=part.call_id,
            error_result=part.status == "failed",
        )
    if part.error_info is not None:
        return _tool_result_to_json_string_with_retrieval_source(
            part.error_info,
            source_part=part,
            tool_name=part.tool_name,
            tool_call_id=part.call_id,
            error_result=True,
        )
    return part.content or ""


def build_sub_agent_scoped_history(
    parts: list[Any] | None, *, turn_boundary_part_ids: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    """Rebuild proper LLM chat-history shape from persisted sub-agent parts.

    Each iteration of a sub-agent's run loop writes:
      - one ``agent_text`` row (pre-tool text, may be empty when only
        tool calls are emitted)
      - zero or more ``tool_request`` rows (the iteration's tool calls)
      - matching ``tool_response`` rows (tool results)
      - optional ``agent_reasoning`` row attached as ``reasoning_content``

    The final iteration writes an ``agent_text`` row WITHOUT trailing
    ``tool_request`` rows; that row carries ``final_response: True`` in
    ``extra_metadata`` (set by ``_persist_final_assistant_turn``).

    Output shape matches the OpenAI chat-completions format the LLM
    actually sees on a live turn:

        [
          {role: user, content: <delegated query>},
          {role: assistant, content: <iter 1 text>, tool_calls: [...]},
          {role: tool, tool_call_id: ..., content: <result_a>},
          {role: tool, tool_call_id: ..., content: <result_b>},
          {role: assistant, content: <iter 2 text>, tool_calls: [...]},
          ...
          {role: assistant, content: <final iter text>},
        ]

    Reasoning rows attach to the corresponding assistant message's
    ``reasoning_content`` field, mirroring how live turns build the
    assistant_msg in ``ToolExecutor`` (see tool_executor.py:341-349).

    Each returned message carries its source part seq under the reserved
    ``_seq`` key; strip it before sending to an LLM (see ``strip_seq_keys``).
    """
    if turn_boundary_part_ids and not turn_boundary_part_ids.issubset(
        {
            part.id
            for part in parts or []
            if is_execution_request_part_type(part.part_type)
            or (part.part_type == "user" and part.extra_metadata.get("injected") is True)
        }
    ):
        raise ValueError("Native replay requires its exact persisted continuation boundary in scoped history")
    if not parts:
        return []
    parts = drop_superseded_artifact_validations(parts)

    def _stamp(message: dict[str, Any], seq: int | None) -> dict[str, Any]:
        if seq is not None:
            message[SEQ_KEY] = seq
        return message

    # Index tool_response rows by call_id for matching against the
    # tool_request rows in the same iteration.
    responses_by_call_id: dict[str, list[Any]] = {}
    for part in parts:
        if is_execution_response_part_type(part.part_type) and part.call_id:
            responses_by_call_id.setdefault(part.call_id, []).append(part)

    history: list[dict[str, Any]] = []
    # Buffer for the iteration currently being assembled. ``pending_reasoning``
    # accumulates reasoning rows that come BEFORE the agent_text row of the
    # iteration they belong to (the persistence order is reasoning → text);
    # those rows attach to the next agent_text we encounter. ``pending_assistant``
    # plus ``pending_tool_calls`` are flushed when we see the NEXT agent_text
    # (signal of a new iteration starting) or run out of parts.
    pending_assistant: dict[str, Any] | None = None
    pending_assistant_seq: int | None = None
    pending_tool_calls: list[tuple[dict[str, Any], int | None]] = []
    pending_tool_parts: list[Any] = []
    pending_reasoning: str | None = None

    def _flush_assistant() -> None:
        nonlocal pending_assistant, pending_assistant_seq, pending_tool_calls, pending_tool_parts
        if pending_assistant is None and not pending_tool_calls:
            return
        assistant_msg: dict[str, Any] = (
            dict(pending_assistant) if pending_assistant is not None else {"role": "assistant"}
        )
        if pending_tool_calls:
            # Within-turn call-id dedup is scope-specific to the sub-agent
            # rebuild: it pairs every tool_call with a result/placeholder here
            # and has no cross-history validation pass. The root rebuild
            # instead resolves duplicate/orphan ids in ``_validate_integrity``.
            deduped_tool_calls: list[tuple[dict[str, Any], int | None]] = []
            seen_call_ids: set[str] = set()
            for tool_call, request_seq in pending_tool_calls:
                call_id = tool_call.get("id")
                if not isinstance(call_id, str) or not call_id:
                    continue
                if call_id in seen_call_ids:
                    continue
                seen_call_ids.add(call_id)
                deduped_tool_calls.append((tool_call, request_seq))
            pending_tool_calls = deduped_tool_calls
            assistant_msg["tool_calls"] = [tool_call for tool_call, _seq in pending_tool_calls]
            # OpenAI encrypted reasoning payload and Anthropic signed blocks
            # persisted on the iteration's first tool_request row.
            _attach_assistant_reasoning(
                assistant_msg,
                reasoning_content=None,
                thinking_blocks=_thinking_blocks_from_tool_parts(pending_tool_parts),
                reasoning_provenance=_reasoning_provenance_from_tool_parts(pending_tool_parts),
                reasoning_items=_reasoning_items_from_tool_parts(pending_tool_parts),
            )
        assistant_seq = (
            pending_assistant_seq
            if pending_assistant_seq is not None
            else (pending_tool_calls[0][1] if pending_tool_calls else None)
        )
        history.append(_stamp(assistant_msg, assistant_seq))
        request_parts_by_call_id: dict[str, Any] = {}
        for request_part in pending_tool_parts:
            request_call_id = getattr(request_part, "call_id", None)
            if isinstance(request_call_id, str) and request_call_id not in request_parts_by_call_id:
                request_parts_by_call_id[request_call_id] = request_part
        for tool_call, request_seq in pending_tool_calls:
            call_id = tool_call.get("id")
            response_candidates = responses_by_call_id.get(call_id) if call_id else None
            response = response_candidates[0] if response_candidates else None
            if response is not None:
                response_seq = getattr(response, "seq", None)
                tool_message: dict[str, Any] = {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": tool_call.get("function", {}).get("name", ""),
                    "content": format_tool_response_content(response),
                }
                # Same sidecar the root rebuild attaches: it marks the content as
                # an already-compact cached summary so ``evict_stale_tool_results``
                # does not replace it (and its ``cr_`` reference) with a stub.
                cached = _cached_tool_result_summary(response)
                if cached is not None:
                    tool_message[CACHED_TOOL_RESULT_KEY] = cached
                citation_source = _citation_tool_hint(response)
                if citation_source is not None:
                    tool_message[CITATION_SOURCE_HINT_KEY] = citation_source
                history.append(_stamp(tool_message, response_seq if isinstance(response_seq, int) else None))
                continue
            request_part = request_parts_by_call_id.get(call_id) if isinstance(call_id, str) else None
            content = _unanswered_request_content(request_part, call_id if isinstance(call_id, str) else None)
            history.append(
                _stamp(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": tool_call.get("function", {}).get("name", ""),
                        "content": content,
                    },
                    request_seq,
                )
            )
        pending_assistant = None
        pending_assistant_seq = None
        pending_tool_calls = []
        pending_tool_parts = []

    for part in parts:
        if part.part_type == "user":
            _flush_assistant()
            pending_reasoning = None  # orphaned reasoning before a user turn — drop
            if part.content:
                part_seq = getattr(part, "seq", None)
                delegated_message: dict[str, Any] = {"role": "user", "content": part.content}
                stamp_user_message(delegated_message, part.started_at)
                history.append(_stamp(delegated_message, part_seq if isinstance(part_seq, int) else None))
            continue
        if _is_artifact_validation_part(part):
            # The validation result for an artifact this sub-agent authored sits where the
            # response it withdrew would have been.
            _flush_assistant()
            pending_reasoning = None
            part_seq = getattr(part, "seq", None)
            validation_message: dict[str, Any] = {"role": "user", "content": part.content}
            stamp_user_message(validation_message, part.started_at)
            history.append(_stamp(validation_message, part_seq if isinstance(part_seq, int) else None))
            continue
        if part.part_type == AGENT_REASONING_PART_TYPE:
            if part.content:
                pending_reasoning = f"{pending_reasoning}\n\n{part.content}" if pending_reasoning else part.content
            continue
        if part.part_type == AGENT_TEXT_PART_TYPE:
            # New iteration starts here — flush the previous iteration's
            # assistant + tool messages.
            _flush_assistant()
            pending_assistant = {"role": "assistant"}
            citation_source = _citation_response_hint(part)
            if citation_source is not None:
                pending_assistant[CITATION_SOURCE_HINT_KEY] = citation_source
            if part.content and part.content.strip():
                pending_assistant["content"] = part.content
            part_seq = getattr(part, "seq", None)
            pending_assistant_seq = part_seq if isinstance(part_seq, int) else None
            # Reasoning rows persisted before this agent_text belong to this
            # iteration; Anthropic signed thinking blocks ride on the text row's
            # ``extra_metadata``. A tool-LESS final turn also persists its OpenAI
            # ``reasoning_items`` on this row (a tool turn instead carries them on
            # its first tool_request row, re-attached in ``_flush_assistant``).
            # Attach all three now and clear the reasoning buffer.
            _attach_assistant_reasoning(
                pending_assistant,
                reasoning_content=pending_reasoning,
                thinking_blocks=_thinking_blocks_from_part(part),
                reasoning_provenance=_reasoning_provenance_from_part(part),
                reasoning_items=_reasoning_items_from_part(part),
            )
            pending_reasoning = None
            continue
        if is_execution_request_part_type(part.part_type):
            # The claimed native wait follows its completed binding tool even
            # when neither model round emitted a text row. Preserve that turn.
            if turn_boundary_part_ids and part.id in turn_boundary_part_ids:
                _flush_assistant()
            # An iteration with reasoning + tool calls but NO agent_text row:
            # the pre-tool reasoning belongs to THIS tool-calling turn, not the
            # next text row. Seed the iteration's assistant message now so the
            # reasoning attaches here (matching the root rebuild and the live
            # path in tool_executor.py:546-547) instead of leaking forward.
            if pending_assistant is None and pending_reasoning:
                pending_assistant = {"role": "assistant"}
                _attach_assistant_reasoning(
                    pending_assistant,
                    reasoning_content=pending_reasoning,
                    thinking_blocks=None,
                    reasoning_provenance=None,
                    reasoning_items=None,
                )
                pending_reasoning = None
            responses = responses_by_call_id.get(part.call_id or "")
            tool_call = tool_call_from_request_part(part, responses[-1] if responses else None)
            if tool_call is not None:
                part_seq = getattr(part, "seq", None)
                pending_tool_calls.append((tool_call, part_seq if isinstance(part_seq, int) else None))
                pending_tool_parts.append(part)
            continue
        # Execution responses are consumed during ``_flush_assistant``; other
        # part types (remaining system events, etc.) aren't meaningful to a
        # sub-agent's own LLM history.

    # A trailing reasoning-only turn (agent_reasoning with no following
    # agent_text and no tool calls) is its own final iteration. Flush the
    # buffered iteration first, then emit the reasoning as a standalone
    # assistant message so it isn't dropped — matching the root rebuild's
    # reasoning-only final turn.
    if pending_reasoning:
        _flush_assistant()
        pending_assistant = {"role": "assistant"}
        _attach_assistant_reasoning(
            pending_assistant,
            reasoning_content=pending_reasoning,
            thinking_blocks=None,
            reasoning_provenance=None,
            reasoning_items=None,
        )
    _flush_assistant()
    return history


def history_contains_interrupted_tool_turn(messages: list[dict[str, Any]]) -> bool:
    def _role(msg: dict[str, Any]) -> str:
        r = msg.get("role")
        return r.value if hasattr(r, "value") else str(r)

    awaiting_follow_up = False
    for message in messages:
        role = _role(message)
        if role == "assistant":
            has_tool_calls = isinstance(message.get("tool_calls"), list) and message["tool_calls"]
            if has_tool_calls:
                awaiting_follow_up = True
            elif awaiting_follow_up:
                awaiting_follow_up = False
            continue
        if role == "tool":
            continue
        if role == "user" and awaiting_follow_up:
            return True
    return awaiting_follow_up
