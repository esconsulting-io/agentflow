"""Agent-initiated mention resolution.

An agent frequently holds a mention's type and id without holding its context:
a sub-agent returned ``<mention type="meeting" id="..." />``, or an earlier turn
referenced a record the agent now needs details for. This tool resolves that
reference through the same path an inbound user ``@`` mention takes, so pull and
push produce identical context for the same entity.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from framework import tool
from framework.context.entity_resolvers import resolve_entities
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.mentions.catalog import get_mention_type
from framework.mentions.models import MentionDefinition

MAX_MENTION_TYPE_CHARS = 128
MAX_MENTION_ID_CHARS = 256

TOOL_NAME = "get_mention_context"

MentionTypeKey = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_MENTION_TYPE_CHARS,
        description="Mention type key exactly as it appears in the mention's `type` attribute, e.g. `meeting`.",
    ),
]
MentionId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_MENTION_ID_CHARS,
        description="The mention's `id` attribute. Must come from a mention tag, tool output, or context ref.",
    ),
]


def _context_ref(definition: MentionDefinition, mention_id: str) -> dict[str, Any]:
    """Build the canonical context ref for a mention definition.

    ``ref_config`` is the routing contract for both system and tenant-defined
    mentions, so this produces exactly the ref shape the composer sends for the
    same mention — the two paths cannot diverge.
    """
    ref_config = definition.ref_config
    ref: dict[str, Any] = {
        "ref_system": ref_config["system"],
        "ref_type": ref_config["type"],
        "ref_id": mention_id,
    }
    if "mention_type_id" in ref_config:
        ref["metadata"] = {"mention_type_id": ref_config["mention_type_id"]}
    return ref


# reason from ``resolve_entities`` -> (message template, error_type, retryable). Unreadable and
# nonexistent entities share MENTION_NOT_FOUND so the result never reveals that a hidden entity exists.
_UNRESOLVED_REASONS: dict[str, tuple[str, str, bool]] = {
    "not_found": (
        "No {label} with id `{id}` is visible to you. It may have been deleted, or it was never shared with you.",
        "MENTION_NOT_FOUND",
        False,
    ),
    "disabled": ("Mention type `{key}` is not enabled for this tenant.", "MENTION_TYPE_DISABLED", False),
    "unsupported": (
        "Mention type `{key}` cannot be resolved in this deployment: no resolver is registered for it.",
        "MENTION_TYPE_UNSUPPORTED",
        False,
    ),
    "error": (
        "The {label} source failed while looking up `{id}`, so it could not be checked. "
        "It was not reported missing; retry once before telling the user it is unavailable.",
        "MENTION_PROVIDER_ERROR",
        True,
    ),
    "timeout": (
        "The {label} source did not respond in time while looking up `{id}`. "
        "It was not reported missing; retry once before telling the user it is unavailable.",
        "MENTION_PROVIDER_TIMEOUT",
        True,
    ),
}


def _mention_error(
    message: str,
    *,
    error_type: str,
    mention_type: str,
    mention_id: str,
    reason: str,
    retryable: bool = False,
) -> ToolError:
    return ToolError(
        message,
        tool_name=TOOL_NAME,
        error_type=error_type,
        is_retryable=retryable,
        details={"mention_type": mention_type, "mention_id": mention_id, "reason": reason},
    )


@tool(
    label="Get Mention Context",
    tags=["mentions", "context"],
    group="Agent Capabilities",
    icon="keyword-tag",
    cache="never",
    description=(
        "Resolve a mention reference to the entity's current name and summary context. "
        "Use when you hold a mention's type and id — from a <mention> tag, a sub-agent's "
        "reply, or runtime context — and need to know what it refers to. Works for every "
        "mention type, including tenant-configured ones. Returns a summary; when a "
        "domain-specific information tool is available for that record type, prefer it for "
        "full detail such as related records and engagement history."
    ),
)
async def get_mention_context(mention_type: MentionTypeKey, mention_id: MentionId) -> str:
    """Resolve one mention reference to its current context block."""
    db = await get_database()

    definition = await get_mention_type(db, mention_type)
    if definition is None:
        raise _mention_error(
            f"Unknown mention type `{mention_type}`. Use a type key from <available_mention_types>.",
            error_type="MENTION_TYPE_UNKNOWN",
            mention_type=mention_type,
            mention_id=mention_id,
            reason="unknown_type",
        )
    if not definition.is_enabled:
        raise _mention_error(
            f"Mention type `{definition.key}` is not enabled for this tenant.",
            error_type="MENTION_TYPE_DISABLED",
            mention_type=definition.key,
            mention_id=mention_id,
            reason="disabled",
        )

    resolution = await resolve_entities([_context_ref(definition, mention_id)], db=db)
    if resolution.entities:
        return resolution.entities[0]["content"]

    [unavailable] = resolution.unavailable
    reason = unavailable["reason"]
    message, error_type, retryable = _UNRESOLVED_REASONS[reason]
    raise _mention_error(
        message.format(label=definition.label.lower(), key=definition.key, id=mention_id),
        error_type=error_type,
        mention_type=definition.key,
        mention_id=mention_id,
        reason=reason,
        retryable=retryable,
    )
