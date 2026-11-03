"""Withhold sub-agent artifact drafts from user-visible conversation rows and stream events."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from framework.artifacts.child_drafts import (
    NOT_DRAFTED,
    artifact_draft_placeholder,
    drafted_artifact_type,
    referenced_artifact_ids,
    withhold_artifact_drafts,
)
from framework.database.base import ConversationPartData
from framework.database.connection import get_database

_PART_PAYLOAD_FIELDS = (
    "content",
    "enrichment_data",
    "input_data",
    "output_data",
    "error_info",
    "display_metadata",
    "extra_metadata",
)


def withhold_drafts_from_parts(
    parts: Sequence[ConversationPartData],
    draft_ids: frozenset[str],
) -> list[ConversationPartData]:
    """Return the parts a user may see: every reference to an unpublished draft becomes its placeholder.

    ``draft_ids`` is the conversation's ``get_artifact_draft_ids``, read alongside the parts.
    """
    if not draft_ids:
        return list(parts)
    projected_fields = [
        {field: withhold_artifact_drafts(getattr(part, field), draft_ids) for field in _PART_PAYLOAD_FIELDS}
        for part in parts
    ]
    # A call that produced a draft has the draft's content as its arguments (create/update/canvas/podcast
    # inputs); its request and response rows share the call id.
    drafted_types_by_call: dict[str, Any] = {}
    for part, fields in zip(parts, projected_fields, strict=True):
        drafted_type = drafted_artifact_type(fields["output_data"])
        if part.call_id is not None and drafted_type is not NOT_DRAFTED:
            drafted_types_by_call.setdefault(part.call_id, drafted_type)
    projected: list[ConversationPartData] = []
    for part, fields in zip(parts, projected_fields, strict=True):
        if part.call_id in drafted_types_by_call and part.input_data is not None:
            fields["input_data"] = artifact_draft_placeholder(drafted_types_by_call[part.call_id])
        changed = {field: value for field, value in fields.items() if value != getattr(part, field)}
        projected.append(part.model_copy(update=changed) if changed else part)
    return projected


class LiveDraftWithholder:
    """Projects one client stream's public event dicts; remembers ids already known to be published.

    Publication is one-way, so a published id is never re-checked. A draft id is re-checked each time it
    appears, because the root may publish it later in the same stream.
    """

    def __init__(self) -> None:
        self._published: set[str] = set()

    async def project(self, event_data: dict[str, Any]) -> dict[str, Any]:
        if event_data.get("parent_call_id") is None:
            # The root's own output presents only published artifacts.
            return event_data
        payload = {"content": event_data.get("content"), "metadata": event_data.get("metadata")}
        candidate_ids = referenced_artifact_ids(payload) - self._published
        if not candidate_ids:
            return event_data
        states = await (await get_database()).get_artifact_draft_states(sorted(candidate_ids))
        self._published.update(artifact_id for artifact_id, is_draft in states.items() if not is_draft)
        draft_ids = frozenset(artifact_id for artifact_id, is_draft in states.items() if is_draft)
        if not draft_ids:
            return event_data
        return {**event_data, **withhold_artifact_drafts(payload, draft_ids)}


__all__ = ["LiveDraftWithholder", "withhold_drafts_from_parts"]
