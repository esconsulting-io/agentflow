"""Joined debug trace view for one conversation.

This read path stitches together the existing durable stores:
``llm_usage_events``, request snapshots, hydrated ``conversation_parts``, and
trace-phase rows. It deliberately does not introduce another persistence layer.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import sqlalchemy as sa

from agentflow_core.citations.egress import expand_visible_citation_parts
from agentflow_core.context.saved_agent_definition import SavedAgentDefinition
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    TRACE_PHASE_PART_TYPES,
    ConversationPartData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.request_snapshots.llm_request_snapshot_service import (
    get_request_snapshot,
    get_request_snapshot_metadata,
    get_request_snapshots_by_usage_event_keys,
)
from agentflow_core.streaming.artifact_draft_projection import (
    load_artifact_privacy_context,
    public_request_snapshot_payload,
    withhold_drafts_from_parts,
)
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# The trace view renders, per LLM call, its phase timings and the execution
# parts it produced (tool + sub-agent request/response and agent text/reasoning).
# Loading only these types keeps a long conversation's user turns, system events,
# and other timeline rows out of the query instead of pulling the whole history
# just to bucket a handful of rows.
_TRACE_CHILD_PART_TYPES = frozenset(
    {
        AGENT_TEXT_PART_TYPE,
        AGENT_REASONING_PART_TYPE,
        "tool_request",
        "tool_response",
        "sub_agent_request",
        "sub_agent_response",
    }
)
_TRACE_VIEW_PART_TYPES = frozenset(TRACE_PHASE_PART_TYPES | _TRACE_CHILD_PART_TYPES)

_USAGE_COLUMNS = (
    "id",
    "created_at",
    "usage_event_key",
    "tenant_name",
    "user_id",
    "principal_type",
    "agent_id",
    "agent_name",
    "conversation_id",
    "call_id",
    "provider",
    "model_name",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "input_cost_usd",
    "output_cost_usd",
    "cached_cost_usd",
    "cache_write_cost_usd",
    "total_cost_usd",
    "pricing_version",
    "pricing_basis",
    "duration_ms",
    "success",
    "error_type",
    "metadata",
    "accounting_contract_version",
    "price_snapshot",
    "price_snapshot_digest",
)
_USAGE_COST_COLUMNS = (
    "input_cost_usd",
    "output_cost_usd",
    "cached_cost_usd",
    "cache_write_cost_usd",
    "total_cost_usd",
)


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    return value


def _public_usage_event(usage_event: dict[str, Any]) -> dict[str, Any]:
    """Project exact spend while retaining non-monetary legacy trace diagnostics."""

    payload = {key: _json_value(value) for key, value in usage_event.items()}
    if usage_event.get("accounting_contract_version") == 1:
        return payload

    for field_name in _USAGE_COST_COLUMNS:
        payload[field_name] = None
    payload["adjustments"] = []
    payload["pricing_version"] = None
    payload["pricing_basis"] = {}
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        metadata.pop("provider_usage", None)
    return payload


def _phase_payload_without_legacy_cost(value: Any) -> Any:
    if isinstance(value, dict):
        payload = dict(value)
        result = payload.get("result")
        if isinstance(result, dict) and "total_cost" in result:
            payload["result"] = {key: item for key, item in result.items() if key != "total_cost"}
        return payload
    return value


def _part_payload(part: ConversationPartData) -> dict[str, Any]:
    is_phase = part.part_type in TRACE_PHASE_PART_TYPES
    return {
        "id": _json_value(part.id),
        "part_type": part.part_type,
        "seq": part.seq,
        "content": _json_value(_phase_payload_without_legacy_cost(part.content) if is_phase else part.content),
        "input_data": _json_value(part.input_data),
        "output_data": _json_value(
            _phase_payload_without_legacy_cost(part.output_data) if is_phase else part.output_data
        ),
        "error_info": _json_value(part.error_info),
        "call_id": _json_value(part.call_id),
        "parent_call_id": _json_value(part.parent_call_id),
        "root_call_id": _json_value(part.root_call_id),
        "tool_name": _json_value(part.tool_name),
        "status": _json_value(part.status),
        "started_at": _json_value(part.started_at),
        "completed_at": _json_value(part.completed_at),
        "duration_ms": part.duration_ms,
        "display_metadata": _json_value(part.display_metadata),
        "extra_metadata": _json_value(part.extra_metadata),
    }


def _phase_parent_call_ids(parts: list[ConversationPartData]) -> dict[str, str]:
    """Map each trace phase's call id to the call id of the phase enclosing it."""
    return {
        part.call_id: part.parent_call_id
        for part in parts
        if part.part_type in TRACE_PHASE_PART_TYPES
        and isinstance(part.call_id, str)
        and isinstance(part.parent_call_id, str)
    }


def _phase_owner_call_id(
    part: ConversationPartData,
    call_ids: set[str],
    phase_parent_call_ids: dict[str, str],
) -> str | None:
    """Resolve the LLM call a phase belongs to.

    Phases nest, so a nested phase's ``parent_call_id`` names the phase around
    it rather than the call that emitted a usage event. Walking up the chain is
    what keeps nested phases in the trace: matching ``parent_call_id`` alone
    only ever finds the outermost ones. ``seen`` bounds the walk because the
    chain is rebuilt from database rows, where a self-referencing link would
    otherwise spin forever.
    """
    candidate = part.parent_call_id
    seen: set[str] = set()
    while isinstance(candidate, str) and candidate not in seen:
        if candidate in call_ids:
            return candidate
        seen.add(candidate)
        candidate = phase_parent_call_ids.get(candidate)
    return part.root_call_id if part.root_call_id in call_ids else None


def _child_owner_call_id(part: ConversationPartData, call_ids: set[str]) -> str | None:
    for candidate in (part.root_call_id, part.parent_call_id, part.call_id):
        if candidate in call_ids:
            return candidate
    return None


async def load_usage_events(
    conversation_id: str, *, call_ids: list[str] | None = None, session: AsyncSession | None = None
) -> list[JsonObject]:
    """The conversation's LLM usage rows, oldest first, as JSON values with their adjustments."""
    db = await get_database()
    async with session_scope(db, session) as read_session:
        rows = (
            (
                await read_session.execute(
                    sa.text(
                        f"""
                        WITH conversation_events AS MATERIALIZED (
                            SELECT {", ".join(_USAGE_COLUMNS)}
                            FROM llm_usage_events
                            WHERE conversation_id = :conversation_id
                            {"AND call_id = ANY(CAST(:call_ids AS text[]))" if call_ids is not None else ""}
                        ),
                        event_adjustments AS (
                            SELECT adjustment.usage_event_id,
                                   jsonb_agg(
                                       jsonb_build_object(
                                           'schema', 'agentflow.llm_usage_adjustment.v1',
                                           'adjustment_key', adjustment.adjustment_key,
                                           'usage_event_id', adjustment.usage_event_id::text,
                                           'amount_usd', trim_scale(adjustment.amount_usd)::text,
                                           'currency', adjustment.currency,
                                           'actor_id', adjustment.actor_id,
                                           'reason', adjustment.reason,
                                           'metadata', adjustment.metadata,
                                           'digest', adjustment.adjustment_digest,
                                           'created_at', to_char(
                                               adjustment.created_at AT TIME ZONE 'UTC',
                                               'YYYY-MM-DD"T"HH24:MI:SS.US'
                                           ) || '+00:00'
                                       ) ORDER BY adjustment.created_at, adjustment.id
                                   ) AS adjustments
                            FROM llm_usage_adjustments adjustment
                            JOIN conversation_events event
                              ON event.id = adjustment.usage_event_id
                             AND event.accounting_contract_version = 1
                            GROUP BY adjustment.usage_event_id
                        )
                        SELECT {", ".join(f"event.{column}" for column in _USAGE_COLUMNS)},
                               COALESCE(adjustments.adjustments, '[]'::jsonb) AS adjustments,
                               parameters.saved_agent_id,parameters.saved_agent_revision
                        FROM conversation_events event
                        LEFT JOIN event_adjustments adjustments ON adjustments.usage_event_id = event.id
                        LEFT JOIN llm_parameter_receipts parameters ON parameters.usage_event_key=event.usage_event_key
                          AND parameters.conversation_id=event.conversation_id AND parameters.call_id=event.call_id
                          AND parameters.saved_agent_id=event.agent_id
                        ORDER BY event.created_at ASC, event.id ASC
                        """  # noqa: S608  # QRY-5[literal-fragment]: only _USAGE_COLUMNS (module constant) and a fixed call_ids clause
                    ),
                    {"conversation_id": conversation_id, "call_ids": call_ids},
                )
            )
            .mappings()
            .all()
        )
    return [
        {
            **{key: _json_value(row[key]) for key in _USAGE_COLUMNS},
            "adjustments": _json_value(row["adjustments"]),
            "saved_agent_definition": (
                SavedAgentDefinition(agent_id=row["saved_agent_id"], revision=row["saved_agent_revision"]).model_dump()
                if row["saved_agent_id"] is not None
                else None
            ),
        }
        for row in rows
    ]


async def get_conversation_trace(
    conversation_id: str, *, call_ids: list[str] | None = None, min_seq: int | None = None, max_seq: int | None = None
) -> JsonObject:
    """Return usage calls joined to request snapshot metadata, phases, and parts.

    Each call carries what its request snapshot stored (hashes, sizes, settings), never the stored content: that is
    read per usage event with ``get_request_snapshots_by_usage_event_keys``. The trace is a JSON document
    (``ConversationTraceResponse`` is its wire contract); Agent Lab and eval judging read it loosely and extend it
    with their own keys.
    """
    usage_events = await load_usage_events(conversation_id, call_ids=call_ids)
    # Summarized tool outputs (up to every row of a dataset) stay out of the trace; their cached summary
    # remains in extra_metadata and the rows are served by the conversation dataset endpoint.
    parts, artifact_privacy = await asyncio.gather(
        ConversationService.get_conversation_parts(
            conversation_id,
            part_types=_TRACE_VIEW_PART_TYPES,
            omit_summarized_tool_output=True,
            min_seq=min_seq,
            max_seq=max_seq,
        ),
        load_artifact_privacy_context(conversation_id),
    )
    parts = withhold_drafts_from_parts(parts, artifact_privacy)
    parts = await expand_visible_citation_parts(parts, surface="conversation_trace")
    usage_call_ids = {event["call_id"] for event in usage_events if isinstance(event.get("call_id"), str)}

    phases_by_call_id: dict[str, list[dict[str, Any]]] = {call_id: [] for call_id in usage_call_ids}
    child_parts_by_call_id: dict[str, list[dict[str, Any]]] = {call_id: [] for call_id in usage_call_ids}
    phase_parent_call_ids = _phase_parent_call_ids(parts)
    for part in parts:
        if part.part_type in TRACE_PHASE_PART_TYPES:
            owner_call_id = _phase_owner_call_id(part, usage_call_ids, phase_parent_call_ids)
            if owner_call_id is not None:
                phases_by_call_id[owner_call_id].append(_part_payload(part))
            continue

        owner_call_id = _child_owner_call_id(part, usage_call_ids)
        if owner_call_id is not None:
            child_parts_by_call_id[owner_call_id].append(_part_payload(part))

    usage_event_keys = {
        event["usage_event_key"]
        for event in usage_events
        if isinstance(event.get("usage_event_key"), str) and event["usage_event_key"]
    }
    legacy_call_ids = {
        event["call_id"]
        for event in usage_events
        if not (isinstance(event.get("usage_event_key"), str) and event["usage_event_key"])
        and isinstance(event.get("call_id"), str)
        and event["call_id"]
    }
    metadata_by_usage_event_key, metadata_by_legacy_call_id = await get_request_snapshot_metadata(
        usage_event_keys=usage_event_keys, call_ids=legacy_call_ids
    )

    calls: list[dict[str, Any]] = []
    seen_call_ids: set[str] = set()
    for usage_event in usage_events:
        call_id = usage_event.get("call_id")
        usage_event_key = usage_event.get("usage_event_key")
        if isinstance(usage_event_key, str) and usage_event_key:
            metadata = metadata_by_usage_event_key.get(usage_event_key)
        else:
            metadata = metadata_by_legacy_call_id.get(call_id) if isinstance(call_id, str) else None
        metadata_payload = None
        if metadata is not None and metadata.conversation_id == conversation_id:
            metadata_payload = _json_value(
                {key: value for key, value in asdict(metadata).items() if key != "conversation_id"}
            )
        include_execution_parts = not isinstance(call_id, str) or call_id not in seen_call_ids
        if isinstance(call_id, str):
            seen_call_ids.add(call_id)
        calls.append(
            {
                "call_id": call_id,
                "usage_event_key": usage_event["usage_event_key"],
                "request_snapshot_metadata": metadata_payload,
                "usage": _public_usage_event(usage_event),
                "phase_timings": (
                    phases_by_call_id.get(call_id, []) if include_execution_parts and isinstance(call_id, str) else []
                ),
                "child_parts": (
                    child_parts_by_call_id.get(call_id, [])
                    if include_execution_parts and isinstance(call_id, str)
                    else []
                ),
            }
        )

    return {
        "conversation_id": conversation_id,
        "source": "llm_usage_events+llm_request_snapshots+conversation_parts",
        "call_count": len(calls),
        "calls": calls,
    }


class RequestSnapshotWithheld(Exception):
    """The stored request carries private artifact authoring payloads, so its content is not served."""


async def get_public_request_snapshot(
    conversation_id: str, call_id: str, *, usage_event_key: str | None = None
) -> JsonObject | None:
    """One stored request of ``call_id`` in this conversation, with its content, as JSON.

    ``usage_event_key`` selects one usage event's request; without it the call's most recent request is read.
    Returns ``None`` when the conversation stores no such request, and raises ``RequestSnapshotWithheld`` when the
    request carries private artifact authoring payloads (never rewriting what was actually sent).
    """
    if usage_event_key is None:
        snapshot = await get_request_snapshot(call_id)
    else:
        snapshot = (await get_request_snapshots_by_usage_event_keys((usage_event_key,))).get(usage_event_key)
    if snapshot is None or snapshot.conversation_id != conversation_id or snapshot.call_id != call_id:
        return None
    payload = {**asdict(snapshot), "created_at": snapshot.created_at.isoformat()}
    if public_request_snapshot_payload(payload, await load_artifact_privacy_context(conversation_id)) is None:
        raise RequestSnapshotWithheld(f"The request snapshot of call {call_id} contains private artifact payloads")
    return payload
