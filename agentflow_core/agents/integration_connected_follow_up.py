"""Durable hidden root turn after an explicitly accepted integration card."""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa

from agentflow_core.agents.goal_background_run_guard import ensure_goal_background_run_slot
from agentflow_core.agents.root_agent_follow_up_service import AgentFollowUpResult, trigger_agent_follow_up
from agentflow_core.batch.job_store import create_job
from agentflow_core.chat_runs.agent_chat_runtime import conversation_run_freshness, settle_conversation_run
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import visible_root_message_sql
from agentflow_core.execution.model_policy_snapshot import require_runtime_model_policy_overlay
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from agentflow_core.integrations.action_completion import (
    INTEGRATION_CONNECTED_FOLLOW_UP_OPERATION,
    integration_follow_up_call_id,
    integration_follow_up_seed_id,
)
from agentflow_core.integrations.action_requests import parse_action_request_id
from agentflow_core.integrations.integration_follow_up_tasks import _running_follow_ups
from agentflow_core.integrations.oauth_continuation import _mint_oauth_continuation_authority
from agentflow_core.job_admission import JobMetadata
from agentflow_core.settings.run_preferences import load_follow_up_memory_capabilities
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def _completion_prompt(
    *, conversation_id: str, request_id: str, session: AsyncSession | None = None
) -> str | None:
    async with session_scope(await get_database(), session) as read_session:
        record = (
            await read_session.execute(
                sa.text(f"""
            SELECT action.dismissed_at, action.resolved_at, connected.content, EXISTS (
                SELECT 1 FROM conversation_parts newer
                WHERE newer.conversation_id = action.conversation_id AND newer.part_type = 'user'
                  AND newer.seq > action.original_user_seq AND {visible_root_message_sql("newer")}
            ) AS newer_user
            FROM integration_action_requests action
            LEFT JOIN conversation_parts connected ON connected.id = action.connected_part_id
            WHERE action.id = :id AND action.conversation_id = :conversation_id
        """),  # noqa: S608  # QRY-5[sql-builder]: visible_root_message_sql() over the fixed alias "newer"
                {"id": parse_action_request_id(request_id), "conversation_id": conversation_id},
            )
        ).first()
    if record is None or record.resolved_at is None:
        raise ValueError("Integration action has no recorded completion")
    if record.dismissed_at is not None or record.newer_user:
        return None
    if not isinstance(record.content, str) or not record.content:
        raise ValueError("Integration completion has no system event")
    return record.content


async def enqueue_integration_connected_follow_up(payload: JsonObject, *, session: AsyncSession) -> str:
    tenant_id = get_current_tenant()
    if not tenant_id:
        raise ValueError("Integration follow-up requires tenant context")
    request_id = payload["request_id"]
    parse_action_request_id(request_id)
    job_id = integration_follow_up_call_id(request_id)
    await create_job(
        job_id,
        payload["user_id"],
        [],
        JobMetadata(
            operation=INTEGRATION_CONNECTED_FOLLOW_UP_OPERATION,
            config={"conversation_id": payload["conversation_id"], "request_id": request_id},
            budget_context=require_runtime_budget_context(payload, owner="integration-connected follow-up").model_dump(
                mode="json", by_alias=True
            ),
            model_policy_overlay=require_runtime_model_policy_overlay(payload, owner="integration-connected follow-up"),
            runtime_scope_snapshot=require_runtime_scope_snapshot(payload, owner="integration-connected follow-up"),
        ),
        session=session,
    )
    return job_id


async def trigger_integration_connected_follow_up(
    *, conversation_id: str, request_id: str
) -> AgentFollowUpResult | None:
    root_id = integration_follow_up_call_id(request_id)
    run = await ConversationService.get_run_by_root_call_id(root_id)
    if run is not None and run.status in {"completed", "failed", "cancelled"}:
        return None
    run_id = run.id if run is not None else None
    prompt = await _completion_prompt(conversation_id=conversation_id, request_id=request_id)
    if prompt is None:
        await settle_conversation_run(run_id=run_id, status="completed")
        return None
    with _running_follow_ups.running((get_current_tenant(), request_id)) as stop:
        await ensure_goal_background_run_slot(conversation_id=conversation_id, root_call_id=root_id)

        async def prepare_prompt() -> str | None:
            return await _completion_prompt(conversation_id=conversation_id, request_id=request_id)

        authority = await _mint_oauth_continuation_authority(
            request_id=request_id, conversation_id=conversation_id, root_call_id=root_id
        )
        async with conversation_run_freshness(run_id):
            result = await trigger_agent_follow_up(
                conversation_id=conversation_id,
                prompt=prompt,
                prepare_prompt=prepare_prompt,
                seed_part_id=integration_follow_up_seed_id(request_id),
                trigger_type=INTEGRATION_CONNECTED_FOLLOW_UP_OPERATION,
                trigger_display="Integration connected",
                call_id_prefix="integration_follow_up",
                root_call_id=root_id,
                extra_metadata={"integration_action_request_id": request_id, "fully_hidden": True},
                run_on_incomplete_duplicate_seed=True,
                run_kwargs={
                    "cancellation_token": stop,
                    "request_context": RuntimeContext(
                        agent_invocation_mode=AgentInvocationMode.DIRECT,
                        **await load_follow_up_memory_capabilities(conversation_id, get_user_id()),
                        interactive_client=False,
                        oauth_continuation_authority=authority,
                    ),
                },
                conversation_run_id=run_id,
            )
    if result.failed:
        raise RuntimeError(f"Integration follow-up failed for {request_id}: {result.error}")
    return result
