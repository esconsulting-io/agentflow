"""Withhold sub-agent artifact drafts from user-visible conversation rows and stream events."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, bindparam, text

from agentflow_core.artifacts.child_drafts import (
    ARTIFACT_PRIVATE_RESULT_METADATA_KEY,
    NOT_DRAFTED,
    artifact_draft_placeholder,
    drafted_artifact_type,
    referenced_artifact_ids,
    withhold_artifact_drafts,
)
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database, tenant_session_scope
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_PART_PAYLOAD_FIELDS = (
    "content",
    "enrichment_data",
    "input_data",
    "output_data",
    "error_info",
    "display_metadata",
    "extra_metadata",
)


@dataclass(frozen=True)
class ArtifactPrivacyContext:
    draft_ids: frozenset[str]
    delegated_call_ids: frozenset[str]
    producer_types: dict[str, str | None]
    private_result_call_ids: frozenset[str]


# These are the raw-part inputs to the SQL below and the approval-request
# predicate. Content/status-only streaming edits cannot change these controls.
_ARTIFACT_CONTROL_PART_FIELDS = (
    "part_type",
    "call_id",
    "parent_call_id",
    "root_call_id",
    "input_data",
    "output_data",
    "extra_metadata",
)


def artifact_control_parts_changed(
    current: Mapping[str, ConversationPartData],
    preceding: Mapping[str, ConversationPartData],
    changed_ids: frozenset[str],
) -> bool:
    for part_id in changed_ids:
        new, old = current.get(part_id), preceding.get(part_id)
        if new is None or old is None:
            return True
        if any(getattr(new, name) != getattr(old, name) for name in _ARTIFACT_CONTROL_PART_FIELDS):
            return True
    return False


async def load_artifact_privacy_context(
    conversation_id: str, *, call_ids: Sequence[str] | None = None, session: AsyncSession | None = None
) -> ArtifactPrivacyContext:
    """Read narrow visibility facts once, including counterparts omitted from a page or cached summary.

    Only call IDs, artifact IDs and type labels leave PostgreSQL. Stored output bodies remain unloaded.
    UNION deduplicates call ancestry, including malformed historical cycles.
    """
    selected = "AND p.call_id IN :call_ids" if call_ids is not None else ""
    statement = text(f"""
        WITH RECURSIVE delegated(call_id) AS (
            SELECT call_id FROM conversation_parts
            WHERE conversation_id = :conversation_id
              AND part_type IN ('sub_agent_request', 'sub_agent_response')
              AND call_id IS NOT NULL AND parent_call_id IS NOT NULL
            UNION
            SELECT p.call_id FROM conversation_parts p JOIN delegated d ON p.parent_call_id = d.call_id
            WHERE p.conversation_id = :conversation_id AND p.call_id IS NOT NULL
        ), selected AS (
            SELECT p.id, p.call_id,
                   jsonb_build_array(p.input_data,
                       CASE WHEN jsonb_typeof(p.extra_metadata -> :cached_key -> 'summary') = 'object'
                            THEN p.extra_metadata -> :cached_key -> 'summary'
                            ELSE p.output_data END) AS payloads
            FROM conversation_parts p
            JOIN delegated d ON d.call_id = p.call_id
            WHERE p.conversation_id = :conversation_id {selected}
        )
        SELECT 'draft' AS kind, id AS value, NULL::text AS artifact_type FROM artifact_instances
        WHERE conversation_id = :conversation_id AND draft_owner_call_id IS NOT NULL
        UNION ALL
        SELECT 'delegated', call_id, NULL::text FROM selected GROUP BY call_id
        UNION ALL
        SELECT 'producer', call_id,
               max(jsonb_path_query_first(payloads, '$.**.artifact_type ? (@.type() == "string")') #>> '{{}}')
        FROM selected
        WHERE jsonb_path_exists(payloads,
            '$.** ? (exists(@.artifact_id) || exists(@.artifact_ids[*]) ||
                      (exists(@.artifact_type) && (exists(@.id) || exists(@.content))))')
        GROUP BY call_id
        UNION ALL
        SELECT 'producer', s.call_id, max(a.artifact_type)
        FROM selected s JOIN artifact_instances a
          ON a.conversation_id = :conversation_id
         AND (a.created_by_part_id IN (s.id, s.call_id) OR a.updated_by_part_id IN (s.id, s.call_id))
        GROUP BY s.call_id
        UNION ALL
        SELECT 'private_result', call_id, NULL::text FROM conversation_parts
        WHERE conversation_id = :conversation_id
          AND part_type IN ('tool_response', 'sub_agent_response')
          AND extra_metadata -> :private_result_key = 'true'::jsonb AND call_id IS NOT NULL
    """)  # noqa: S608  # QRY-5[literal-fragment]: selected is a fixed clause literal; call IDs use an expanding bind param
    parameters: dict[str, Any] = {
        "conversation_id": conversation_id,
        "cached_key": CACHED_TOOL_RESULT_KEY,
        "private_result_key": ARTIFACT_PRIVATE_RESULT_METADATA_KEY,
    }
    if call_ids is not None:
        statement = statement.bindparams(bindparam("call_ids", type_=String(), expanding=True))
        parameters["call_ids"] = list(call_ids)
    async with tenant_session_scope(session) as read_session:
        rows = (await read_session.execute(statement, parameters)).mappings().all()
    return ArtifactPrivacyContext(
        draft_ids=frozenset(row["value"] for row in rows if row["kind"] == "draft"),
        delegated_call_ids=frozenset(row["value"] for row in rows if row["kind"] == "delegated"),
        producer_types={row["value"]: row["artifact_type"] for row in rows if row["kind"] == "producer"},
        private_result_call_ids=frozenset(row["value"] for row in rows if row["kind"] == "private_result"),
    )


def withhold_drafts_from_parts(
    parts: Sequence[ConversationPartData],
    privacy: ArtifactPrivacyContext,
) -> list[ConversationPartData]:
    """Return the parts a user may see: every reference to an unpublished draft becomes its placeholder.

    ``privacy`` is read alongside the parts, including producer facts omitted from a page.
    """
    projected_fields = [
        {
            field: withhold_artifact_drafts(
                getattr(part, field),
                privacy.draft_ids,
                historical_snapshots=part.call_id in privacy.delegated_call_ids,
            )
            for field in _PART_PAYLOAD_FIELDS
        }
        for part in parts
    ]
    for part, fields in zip(parts, projected_fields, strict=True):
        if part.part_type not in {"tool_response", "sub_agent_response"}:
            continue
        if part.extra_metadata.get(ARTIFACT_PRIVATE_RESULT_METADATA_KEY) is True:
            placeholder = artifact_draft_placeholder(None)
            fields["output_data"] = (
                {"result": placeholder}
                if part.part_type == "sub_agent_response"
                and isinstance(part.output_data, dict)
                and "result" in part.output_data
                else placeholder
            )
            if part.content is not None:
                fields["content"] = None
        if ARTIFACT_PRIVATE_RESULT_METADATA_KEY in fields["extra_metadata"]:
            fields["extra_metadata"] = {
                key: value
                for key, value in fields["extra_metadata"].items()
                if key != ARTIFACT_PRIVATE_RESULT_METADATA_KEY
            }
    # A call that produced a draft has the draft's content as its arguments (create/update
    # inputs); its request and response rows share the call id.
    drafted_types_by_call: dict[str, Any] = dict(privacy.producer_types)
    for part, fields in zip(parts, projected_fields, strict=True):
        drafted_type = drafted_artifact_type(fields)
        if part.call_id is not None and drafted_type is not NOT_DRAFTED:
            drafted_types_by_call.setdefault(part.call_id, drafted_type)
    projected: list[ConversationPartData] = []
    for part, fields in zip(parts, projected_fields, strict=True):
        if part.call_id in drafted_types_by_call and part.input_data is not None:
            fields["input_data"] = artifact_draft_placeholder(drafted_types_by_call[part.call_id])
        changed = {field: value for field, value in fields.items() if value != getattr(part, field)}
        projected.append(part.model_copy(update=changed) if changed else part)
    return projected


def public_model_messages(value: Any, privacy: ArtifactPrivacyContext) -> Any:
    """Project exact known private tool-result identities, including scalar pages with no artifact tags."""
    if isinstance(value, dict):
        result_identity, content_key = None, None
        if value.get("role") == "tool":
            result_identity, content_key = value.get("tool_call_id"), "content"
        elif value.get("type") == "tool_result":
            result_identity, content_key = value.get("tool_use_id"), "content"
        elif value.get("type") == "function_call_output":
            result_identity, content_key = value.get("call_id"), "output"
        if isinstance(result_identity, str) and result_identity in privacy.private_result_call_ids:
            return {**value, content_key: json.dumps(artifact_draft_placeholder(None))}
        return {key: public_model_messages(item, privacy) for key, item in value.items()}
    if isinstance(value, list):
        return [public_model_messages(item, privacy) for item in value]
    if isinstance(value, tuple):
        return tuple(public_model_messages(item, privacy) for item in value)
    return value


def public_request_snapshot_payload(payload: JsonObject, privacy: ArtifactPrivacyContext) -> JsonObject | None:
    """Return exact input evidence or withhold it; never rewrite what was actually sent."""
    provider_request = payload.get("provider_request")
    values = [payload.get(field) for field in ("system", "request_messages", "reconstructed_messages")]
    if isinstance(provider_request, dict):
        values.extend(provider_request.get(field) for field in ("messages", "input", "instructions"))
    if any(
        withhold_artifact_drafts(public_model_messages(value, privacy), privacy.draft_ids, historical_snapshots=True)
        != value
        for value in values
    ):
        return None
    return payload


class LiveDraftWithholder:
    """Projects one client stream's public event dicts; remembers ids already known to be published.

    Publication is one-way, so a published id is never re-checked. A draft id is re-checked each time it
    appears, because the root may publish it later in the same stream.
    """

    def __init__(self) -> None:
        self._published: set[str] = set()

    async def project(self, event_data: JsonObject) -> JsonObject:
        if event_data.get("parent_call_id") is None:
            # The root's own output presents only published artifacts.
            return event_data
        payload = {"content": event_data.get("content"), "metadata": event_data.get("metadata")}
        candidate_ids = referenced_artifact_ids(payload) - self._published
        if not candidate_ids:
            return event_data
        states = await ArtifactReadStore(await get_database()).get_artifact_draft_states(sorted(candidate_ids))
        self._published.update(artifact_id for artifact_id, is_draft in states.items() if not is_draft)
        draft_ids = frozenset(artifact_id for artifact_id, is_draft in states.items() if is_draft)
        if not draft_ids:
            return event_data
        return {**event_data, **withhold_artifact_drafts(payload, draft_ids)}


__all__ = [
    "ArtifactPrivacyContext",
    "LiveDraftWithholder",
    "load_artifact_privacy_context",
    "public_model_messages",
    "public_request_snapshot_payload",
    "withhold_drafts_from_parts",
]
