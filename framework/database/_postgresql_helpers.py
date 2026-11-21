from __future__ import annotations

from typing import Any, cast as typing_cast

from framework.database.migration_models import Attachment

# SQL fragment that rewrites a bind-parameter query string into a tsquery
# with OR semantics, with two guards baked in:
#  * ``replace(..., '&', '|')`` turns the default AND join from
#    ``plainto_tsquery`` into an OR — matches the looser ranking the KB
#    pgvector keyword path uses.
#  * ``NULLIF(..., '')`` traps stopword-only queries (e.g. ``"what is the"``)
#    that ``plainto_tsquery`` returns as the empty tsquery: ``''::tsquery``
#    raises ``syntax error in tsquery``, but ``NULL::tsquery`` is fine and
#    ``tsvector @@ NULL`` evaluates to NULL → the row is excluded by the
#    surrounding WHERE.
#
# The fragment references the same ``:query`` bind every site uses; embed it
# inline wherever a tsquery is built so both recall paths stay in sync.
FTS_QUERY_TSQUERY_SQL = "NULLIF(replace(plainto_tsquery('english', :query)::text, '&', '|'), '')::tsquery"


def _attachment_link_conflicts(
    attachment: Attachment,
    *,
    part_id: str,
    conversation_id: str | None,
) -> bool:
    attachment_conversation_id = typing_cast(str | None, attachment.conversation_id)
    attachment_part_id = typing_cast(str | None, attachment.part_id)

    if (
        conversation_id is not None
        and attachment_conversation_id is not None
        and attachment_conversation_id != conversation_id
    ):
        return True
    return attachment_part_id is not None and attachment_part_id != part_id


def _validate_optional_scope_filter(value: str | None, field_name: str) -> str | None:
    """Validate optional scoped conversation-search filters."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a non-empty string when provided")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    return value


def _validate_agent_name(value: Any) -> str:
    """Validate agent names at the persistence boundary without silently repairing them."""
    if not isinstance(value, str) or not value:
        raise ValueError("Agent name is required")
    if value != value.strip():
        raise ValueError("Agent name cannot include leading or trailing whitespace")
    return value


def _escape_like_pattern(value: str) -> str:
    """Escape user input for a literal ILIKE substring match."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _validate_positive_query_limit(method_name: str, limit: int) -> int:
    if type(limit) is not int:
        raise ValueError(f"{method_name}: limit must be an integer")
    if limit <= 0:
        raise ValueError(f"{method_name}: limit must be positive, got {limit}")
    return limit
