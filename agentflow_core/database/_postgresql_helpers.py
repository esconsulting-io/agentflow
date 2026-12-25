from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast as typing_cast

from agentflow_core.database.migration_models import Attachment
from agentflow_core.utils.validation import is_unpadded_str

# SQL fragment that rewrites a bind-parameter query string into a tsquery
# with OR semantics, with two guards baked in:
#  * ``replace(..., '&', '|')`` turns the default AND join from
#    ``plainto_tsquery`` into an OR for natural-language memory/conversation recall.
#    KB keyword search deliberately retains PostgreSQL websearch (AND/phrase/OR) syntax.
#  * ``NULLIF(..., '')`` traps stopword-only queries (e.g. ``"what is the"``)
#    that ``plainto_tsquery`` returns as the empty tsquery: ``''::tsquery``
#    raises ``syntax error in tsquery``, but ``NULL::tsquery`` is fine and
#    ``tsvector @@ NULL`` evaluates to NULL → the row is excluded by the
#    surrounding WHERE.
#
# The fragment references the same ``:query`` bind every site uses; embed it
# inline wherever a tsquery is built so both recall paths stay in sync.
FTS_QUERY_TSQUERY_SQL = "NULLIF(replace(plainto_tsquery('english', :query)::text, '&', '|'), '')::tsquery"


# Both orphan entry points name their candidate row `run`. A live durable
# successor, unlike an absent transcript/result, is positive recovery authority.
RECOVERABLE_FOREGROUND_STEP_SQL = """
EXISTS (
    SELECT 1 FROM foreground_approval_checkpoints checkpoint
    JOIN approval_dispatch_waits wait ON wait.job_id=checkpoint.job_id
    JOIN batch_jobs job ON job.id=checkpoint.job_id
    WHERE checkpoint.run_id=run.id
      AND checkpoint.parked_at IS NOT NULL AND checkpoint.started_at IS NOT NULL
      AND checkpoint.checkpoint->>'kind'='agent_tool' AND wait.protocol='foreground_v1'
      AND checkpoint.step_recovery->'version'='1'::jsonb
      AND checkpoint.step_recovery->>'phase' IN ('prepared','tool_complete')
      AND checkpoint.step_recovery->'issuer'=run.extra_metadata->'_writer_fence'->'issuer'
      AND checkpoint.step_recovery->'issuer'->'generation'=to_jsonb(run.root_turn_generation)
      AND run.extra_metadata->'_writer_fence'->'sealed'='false'::jsonb
      AND run.extra_metadata->'_writer_fence'->'revoked_response_root_call_ids'='[]'::jsonb
      AND jsonb_typeof(checkpoint.step_recovery->'generations')='array'
      AND checkpoint.step_recovery->'generations'->1 IS NOT NULL
      AND checkpoint.step_recovery->'generations'->3 IS NULL
      AND job.status IN ('queued','processing') AND job.created_by_user_id=run.user_id
      AND job.operation='foreground_approval'
      AND job.metadata->'config'->>'run_id'=run.id
      AND job.metadata->'config'->>'conversation_id'=run.conversation_id
      AND job.metadata->'config'->>'root_call_id'=run.root_call_id
      AND job.metadata->'config'->>'approval_wait_id'=wait.approval_id
      AND NOT EXISTS (
          SELECT 1 FROM conversation_root_turn_leases newer
          WHERE newer.conversation_id=run.conversation_id AND newer.generation>run.root_turn_generation
      )
)
OR EXISTS (
    SELECT 1 FROM foreground_continuations checkpoint
    JOIN batch_jobs job ON job.id=checkpoint.job_id
    WHERE checkpoint.run_id=run.id AND checkpoint.phase='joined'
      AND checkpoint.issuer=run.extra_metadata->'_writer_fence'->'issuer'
      AND checkpoint.issuer->'generation'=to_jsonb(run.root_turn_generation)
      AND run.extra_metadata->'_writer_fence'->'sealed'='false'::jsonb
      AND run.extra_metadata->'_writer_fence'->'revoked_response_root_call_ids'='[]'::jsonb
      AND jsonb_array_length(checkpoint.generations)<4
      AND job.status IN ('queued','processing') AND job.created_by_user_id=run.user_id
      AND job.operation='foreground_continuation'
      AND job.metadata->'config'->>'run_id'=run.id
      AND job.metadata->'config'->>'conversation_id'=run.conversation_id
      AND job.metadata->'config'->>'root_call_id'=run.root_call_id
      AND NOT EXISTS (
          SELECT 1 FROM conversation_root_turn_leases newer
          WHERE newer.conversation_id=run.conversation_id AND newer.generation>run.root_turn_generation
      )
)
"""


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
    if not is_unpadded_str(value):
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    return value


def _validate_agent_name(value: Any) -> str:
    """Validate agent names at the persistence boundary without silently repairing them."""
    if not isinstance(value, str) or not value:
        raise ValueError("Agent name is required")
    if not is_unpadded_str(value):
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


def _utc_position(position: tuple[datetime, str]) -> tuple[datetime, str]:
    """A keyset position for a ``timestamptz`` column, as an aware UTC instant; a naive timestamp is taken as UTC.

    A naive bound would be read in the session's time zone, shifting the position on a non-UTC session.
    """
    at, row_id = position
    return (at.astimezone(UTC) if at.tzinfo is not None else at.replace(tzinfo=UTC)), row_id
