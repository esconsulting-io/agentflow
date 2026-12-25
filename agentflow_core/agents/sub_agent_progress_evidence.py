"""Public activity and metadata-only descendant receipts for an authorized closed task."""

from __future__ import annotations

from collections.abc import Mapping
import json
from typing import TYPE_CHECKING, Any, TypedDict

import sqlalchemy as sa
from sqlalchemy.orm import aliased

from agentflow_core.citations.egress import expand_visible_citation_parts
from agentflow_core.context.prompt_text import sanitize_assistant_artifacts
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.migration_models import Agent, AgentSubagents, BatchJob, Conversation, ConversationPart
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.execution_contract import EXECUTION_REQUEST_PART_TYPES
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.streaming.artifact_draft_projection import load_artifact_privacy_context, withhold_drafts_from_parts
from agentflow_core.tools.runtime_context import ToolRuntimeContext
from agentflow_core.utils.validation import require_trimmed_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

EVIDENCE_LIMIT = 20
CLOSED_TASK_EVIDENCE_SUMMARY = (
    "Recorded activity is incomplete evidence, not completed analysis. Completed tool effects may "
    "remain; cancellation does not roll them back. Descendant receipts prove a recorded tool "
    "completion, not an external effect; arguments, results and reasoning of descendants are excluded. "
    "Descendants without a provable active parent/target binding are omitted."
)


def _activity(parts: list[ConversationPartData]) -> list[dict[str, Any]]:
    records = []
    for part in parts:
        truncated = False
        if part.part_type in {"user", AGENT_TEXT_PART_TYPE}:
            if not part.content:
                continue
            content = sanitize_assistant_artifacts(part.content)
        elif part.part_type in EXECUTION_REQUEST_PART_TYPES:
            content = f"Called {part.tool_name} ({part.status})"
        else:
            payload = part.output_data
            brief = json.dumps(redact_value(payload, max_depth=3, max_items=10, max_string=500), ensure_ascii=False)
            truncated = len(brief) > 500
            content = f"{part.tool_name} ({part.status}): {brief[:500]}"
        content = redact_text(content)
        records.append(
            {
                "part_id": part.id,
                "seq": part.seq,
                "part_type": part.part_type,
                "call_id": part.call_id,
                "status": part.status,
                "content": content[:2000],
                "content_truncated": truncated or len(content) > 2000,
            }
        )
    return records


def _require_parent_task_coordinates(
    task_id: str, coordinates: tuple[str, str, str], config: dict[str, Any], runtime: ToolRuntimeContext
) -> tuple[str, str, str]:
    """Validate exact task coordinates and the caller's parent binding; return tenant, user and agent ids."""
    conversation_id, call_id, root_call_id = coordinates
    tenant_id = require_trimmed_str(runtime.identity.tenant_id, "tenant_id")
    user_id = require_trimmed_str(runtime.identity.user_id, "user_id")
    agent_id = require_trimmed_str(runtime.identity.agent_id, "agent_id")
    for value in (task_id, conversation_id, call_id, root_call_id, tenant_id, user_id, agent_id):
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError("Closed-task evidence requires exact authenticated task coordinates")
    caller_is_root = runtime.execution.parent_call_id == runtime.execution.root_call_id
    expected_parent = root_call_id if caller_is_root else runtime.execution.parent_call_id
    if config["parent_call_id"] != expected_parent or (
        not caller_is_root and runtime.execution.root_call_id != root_call_id
    ):
        raise PermissionError("Only the immediate delegating parent may inspect this task")
    return tenant_id, user_id, agent_id


def _eligible_tasks_cte(*, conversation_id: str, root_call_id: str, user_id: str) -> sa.CTE:
    """Async tasks of this root the user may inspect, with each one's executing agent."""
    job_config = BatchJob.job_metadata["config"]
    operation = BatchJob.operation
    dispatcher = aliased(Agent)
    target = aliased(Agent)
    assignment = aliased(AgentSubagents)
    # agent_id is the dispatcher. The worker resolves its exact tool_name
    # through the active child catalog; each edge must belong to that target.
    executing_agent_id = sa.case((operation == "sub_agent_async", assignment.child_id), else_=dispatcher.id)
    eligible = (
        sa.select(
            BatchJob.id,
            BatchJob.job_metadata["config"]["tool_call_id"].astext.label("call_id"),
            BatchJob.job_metadata["config"]["parent_call_id"].astext.label("parent_call_id"),
            BatchJob.job_metadata["config"]["agent_id"].astext.label("agent_id"),
            executing_agent_id.label("executing_agent_id"),
        )
        .join(Conversation, Conversation.id == job_config["conversation_id"].astext)
        .outerjoin(
            dispatcher,
            sa.and_(dispatcher.id == job_config["agent_id"].astext, dispatcher.archived_at.is_(None)),
        )
        .outerjoin(
            target,
            sa.and_(
                operation == "sub_agent_async",
                target.name == job_config["tool_name"].astext,
                target.archived_at.is_(None),
            ),
        )
        .outerjoin(
            assignment,
            sa.and_(
                assignment.parent_id == dispatcher.id,
                assignment.child_id == target.id,
                assignment.archived_at.is_(None),
            ),
        )
        .where(
            Conversation.id == conversation_id,
            Conversation.scope_partition_key.is_not_distinct_from(current_runtime_scope_partition()),
            sa.or_(
                Conversation.owner_user_id == user_id,
                ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="editor"),
            ),
            BatchJob.created_by_user_id == user_id,
            BatchJob.job_metadata["config"]["root_call_id"].astext == root_call_id,
            BatchJob.operation.in_(("sub_agent_async", "tool_async")),
            *(
                sa.and_(
                    sa.func.jsonb_typeof(job_config[key]) == "string",
                    sa.func.btrim(job_config[key].astext) != "",
                    sa.func.btrim(job_config[key].astext) == job_config[key].astext,
                )
                for key in (
                    "agent_id",
                    "conversation_id",
                    "tool_call_id",
                    "tool_name",
                    "parent_call_id",
                    "root_call_id",
                )
            ),
        )
        .cte("eligible")
    )
    return eligible


def _descendant_receipts_statements(
    eligible: sa.CTE, *, task_id: str, call_id: str, agent_id: str, conversation_id: str, root_call_id: str
) -> tuple[sa.Select[Any], sa.Select[Any]]:
    """Return the task's authorization anchor and the bounded completed-descendant receipt query."""
    anchor = sa.select(eligible.c.id, eligible.c.call_id, eligible.c.executing_agent_id).where(
        eligible.c.id == task_id, eligible.c.call_id == call_id, eligible.c.agent_id == agent_id
    )
    subtree = anchor.cte("subtree", recursive=True)
    subtree = subtree.union(
        sa.select(eligible.c.id, eligible.c.call_id, eligible.c.executing_agent_id)
        .join(
            subtree,
            sa.and_(
                eligible.c.parent_call_id == subtree.c.call_id,
                eligible.c.agent_id == subtree.c.executing_agent_id,
            ),
        )
        .where(eligible.c.executing_agent_id.is_not(None))
    )
    stmt = (
        sa.select(
            subtree.c.id.label("task_id"),
            ConversationPart.id.label("part_id"),
            ConversationPart.call_id,
            ConversationPart.tool_name,
            ConversationPart.status,
            ConversationPart.completed_at,
        )
        .join(subtree, ConversationPart.parent_call_id == subtree.c.call_id)
        .where(
            subtree.c.id != task_id,
            ConversationPart.conversation_id == conversation_id,
            ConversationPart.root_call_id == root_call_id,
            ConversationPart.part_type == "tool_response",
            ConversationPart.status == "completed",
            ConversationPart.completed_at.is_not(None),
            ConversationPart.call_id.is_not(None),
            ConversationPart.tool_name.is_not(None),
            ConversationPart.tool_name != "",
            ConversationPart.replaced_at.is_(None),
            ConversationPart.error_info.is_(None),
        )
        .order_by(ConversationPart.seq.desc(), ConversationPart.completed_at.desc(), ConversationPart.id.desc())
        .limit(EVIDENCE_LIMIT + 1)
    )
    return anchor, stmt


def _recorded_activity_statement(
    eligible: sa.CTE, *, task_id: str, agent_id: str, conversation_id: str, root_call_id: str
) -> sa.Select[Any]:
    """Return the bounded read of the task's own public transcript parts."""
    return (
        sa.select(
            ConversationPart.id,
            ConversationPart.conversation_id,
            ConversationPart.part_type,
            ConversationPart.seq,
            ConversationPart.content,
            ConversationPart.call_id,
            ConversationPart.parent_call_id,
            ConversationPart.root_call_id,
            ConversationPart.tool_name,
            ConversationPart.status,
            ConversationPart.output_data,
        )
        .join(eligible, ConversationPart.parent_call_id == eligible.c.call_id)
        .where(
            eligible.c.id == task_id,
            eligible.c.agent_id == agent_id,
            ConversationPart.conversation_id == conversation_id,
            ConversationPart.root_call_id == root_call_id,
            ConversationPart.part_type.in_(
                {
                    "user",
                    AGENT_TEXT_PART_TYPE,
                    "tool_request",
                    "tool_response",
                    "sub_agent_request",
                    "sub_agent_response",
                }
            ),
            ConversationPart.replaced_at.is_(None),
            ConversationPart.extra_metadata["ui_hidden"].astext.is_distinct_from("true"),
        )
        .order_by(ConversationPart.seq.desc(), ConversationPart.id.desc())
        .limit(EVIDENCE_LIMIT)
    )


class CompletedDescendantToolExecution(TypedDict):
    task_id: str
    part_id: str
    call_id: str
    tool_name: str
    status: str
    completed_at: str


class ClosedTaskEvidence(TypedDict):
    """Bounded recorded evidence of a closed background task, merged into its progress snapshot."""

    summary_mode: str
    summary: str
    recorded_activity: list[dict[str, Any]]
    completed_descendant_tool_executions: list[CompletedDescendantToolExecution]
    completed_descendant_tool_executions_truncated: bool


async def closed_task_evidence(
    *,
    task_id: str,
    job: Mapping[str, Any],
    runtime: ToolRuntimeContext,
    session: AsyncSession | None = None,
) -> ClosedTaskEvidence:
    """Four bounded reads, independent of transcript size and descendant count; never invokes a child."""
    config = job["metadata"]["config"]
    conversation_id, call_id, root_call_id = (
        config[key] for key in ("conversation_id", "tool_call_id", "root_call_id")
    )
    tenant_id, user_id, agent_id = _require_parent_task_coordinates(
        task_id, (conversation_id, call_id, root_call_id), config, runtime
    )
    eligible = _eligible_tasks_cte(conversation_id=conversation_id, root_call_id=root_call_id, user_id=user_id)
    anchor, stmt = _descendant_receipts_statements(
        eligible,
        task_id=task_id,
        call_id=call_id,
        agent_id=agent_id,
        conversation_id=conversation_id,
        root_call_id=root_call_id,
    )
    activity_stmt = _recorded_activity_statement(
        eligible, task_id=task_id, agent_id=agent_id, conversation_id=conversation_id, root_call_id=root_call_id
    )
    async with tenant_session_scope(session) as read_session:
        authorized = (await read_session.execute(anchor.limit(1))).first()
        if authorized is None:
            raise PermissionError("Closed-task evidence is no longer authorized in this conversation")
        rows = (await read_session.execute(stmt)).mappings().all()
        public_parts = (await read_session.execute(activity_stmt)).mappings().all()
    parts = [ConversationPartData.model_validate(part) for part in reversed(public_parts)]
    privacy = await load_artifact_privacy_context(
        conversation_id, call_ids=sorted({part.call_id for part in parts if part.call_id is not None})
    )
    parts = withhold_drafts_from_parts(parts, privacy)
    parts = await expand_visible_citation_parts(parts, surface="closed_task_evidence")
    return {
        "summary_mode": "recorded_partial",
        "summary": CLOSED_TASK_EVIDENCE_SUMMARY,
        "recorded_activity": _activity(parts),
        "completed_descendant_tool_executions": [
            {
                "task_id": row["task_id"],
                "part_id": row["part_id"],
                "call_id": row["call_id"],
                "tool_name": redact_text(row["tool_name"]),
                "status": row["status"],
                "completed_at": row["completed_at"].isoformat(),
            }
            for row in reversed(rows[:EVIDENCE_LIMIT])
        ],
        "completed_descendant_tool_executions_truncated": len(rows) > EVIDENCE_LIMIT,
    }
