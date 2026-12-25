"""Owned model-round budgets for ordinary background sub-agent recovery.

This is a scalar checkpoint, not permission to replay a tool or external effect.
Native event waits retain their stronger slot/participant-specific checkpoint.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from agentflow_core.context.tool_context import get_tenant_id, get_user_id
from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost, BatchJobOwnership
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.execution.delegation_events import DelegationResumeState
from agentflow_core.models.turn_budget import parse_turn_budget_checkpoint
from agentflow_core.observability.usage_context import get_agent_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _scope() -> dict[str, str]:
    user_id, tenant_id = get_user_id(), get_tenant_id()
    if not user_id or not tenant_id:
        raise PermissionError("Delegated checkpoint requires authenticated user and tenant scope")
    return {"user_id": user_id, "tenant_id": tenant_id}


def _parameters(claim: BatchJobOwnership) -> dict[str, Any]:
    return {
        "job_id": claim.job_id,
        "claim_token": claim.token,
        "claim_generation": claim.generation,
        "claim_owner_id": claim.owner_id,
        **_scope(),
    }


def _saved_checkpoint(value: Any) -> tuple[str, Mapping[str, int | bool]]:
    if not isinstance(value, dict) or set(value) != {"version", "executing_agent_id", "budget"}:
        raise ValueError("Malformed delegated turn checkpoint")
    agent_id = value["executing_agent_id"]
    if type(value["version"]) is not int or value["version"] != 1:
        raise ValueError("Unsupported delegated turn checkpoint version")
    if not isinstance(agent_id, str) or not agent_id or agent_id != agent_id.strip():
        raise ValueError("Invalid delegated checkpoint agent identity")
    budget = value["budget"]
    parse_turn_budget_checkpoint(budget)
    return agent_id, budget


async def save_delegated_turn_checkpoint(
    claim: BatchJobOwnership,
    *,
    conversation_id: str,
    call_id: str,
    checkpoint: Mapping[str, int | bool],
    session: AsyncSession | None = None,
) -> None:
    """One short fenced transaction per boundary; identical state locks without a JSONB rewrite."""
    agent_id = get_agent_id()
    if not agent_id or claim.job_id != sub_agent_async_job_id(conversation_id, call_id):
        raise PermissionError("Delegated checkpoint lost its exact invocation identity")
    # Version 5 carries this retired field so workers that read only versions 1-5 can resume it.
    budget = {**checkpoint, "version": 5, "turn_budget_warning_injected": False}
    saved = {"version": 1, "executing_agent_id": agent_id, "budget": budget}
    _saved_checkpoint(saved)
    async with tenant_write_scope(session) as write_session:
        row = (
            await write_session.execute(
                sa.text("""
                WITH owned AS MATERIALIZED (
                    SELECT id,metadata FROM batch_jobs
                    WHERE id=:job_id AND status='processing'
                      AND claim_token=:claim_token AND claim_generation=:claim_generation
                      AND claim_owner_id=:claim_owner_id AND lease_expires_at > clock_timestamp()
                      AND created_by_user_id=:user_id
                      AND operation='sub_agent_async'
                      AND metadata #>> '{config,conversation_id}'=:conversation_id
                      AND metadata #>> '{config,tool_call_id}'=:call_id
                      AND NOT (metadata->'config' ? 'event_wait')
                    FOR UPDATE
                ), changed AS (
                    UPDATE batch_jobs b SET metadata=jsonb_set(
                        owned.metadata,'{config,delegated_turn_checkpoint}',CAST(:checkpoint AS jsonb))
                    FROM owned WHERE b.id=owned.id AND owned.metadata #> '{config,delegated_turn_checkpoint}'
                        IS DISTINCT FROM CAST(:checkpoint AS jsonb)
                    RETURNING b.id
                ) SELECT metadata->'config' ? 'delegated_turn_checkpoint' AS present,
                    metadata #> '{config,delegated_turn_checkpoint}' AS saved FROM owned
            """),
                {
                    **_parameters(claim),
                    "conversation_id": conversation_id,
                    "call_id": call_id,
                    "checkpoint": json.dumps(saved),
                },
            )
        ).first()
        if row is None:
            raise BatchJobClaimLost("Delegated checkpoint lost its current processing claim")
        if row.present:
            previous_agent_id, _budget = _saved_checkpoint(row.saved)
            if previous_agent_id != agent_id:
                raise PermissionError("Delegated checkpoint belongs to another executing agent")


async def prepare_delegated_turn_resume(
    claim: BatchJobOwnership, *, session: AsyncSession | None = None
) -> DelegationResumeState | None:
    """Read only this reclaimed invocation's checkpoint, under its new current claim."""
    async with tenant_session_scope(session) as read_session:
        row = (
            await read_session.execute(
                sa.text("""
                SELECT metadata->'config' ? 'delegated_turn_checkpoint' AS present,
                    metadata #> '{config,delegated_turn_checkpoint}' AS saved,
                    metadata #>> '{config,conversation_id}' AS conversation_id,
                    metadata #>> '{config,tool_call_id}' AS call_id
                FROM batch_jobs WHERE id=:job_id AND status='processing'
                  AND claim_token=:claim_token AND claim_generation=:claim_generation
                  AND claim_owner_id=:claim_owner_id AND lease_expires_at > clock_timestamp()
                  AND created_by_user_id=:user_id
                  AND operation='sub_agent_async'
                  AND NOT (metadata->'config' ? 'event_wait')
                FOR UPDATE
            """),
                _parameters(claim),
            )
        ).first()
        if row is None:
            raise BatchJobClaimLost("Delegated resume lost its current processing claim")
        if not row.present:
            return None  # Historical jobs keep their existing transcript-only recovery contract.
        if not isinstance(row.conversation_id, str) or not isinstance(row.call_id, str):
            raise ValueError("Delegated checkpoint has no persisted invocation identity")
        if claim.job_id != sub_agent_async_job_id(row.conversation_id, row.call_id):
            raise PermissionError("Delegated checkpoint has mismatched invocation identity")
        agent_id, budget = _saved_checkpoint(row.saved)
        return DelegationResumeState(
            task_id=claim.job_id,
            claim_token=claim.token,
            claim_generation=claim.generation,
            turn_budget_checkpoint=MappingProxyType(dict(budget)),
            executing_agent_id=agent_id,
        )
