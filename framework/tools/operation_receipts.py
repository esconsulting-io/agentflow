"""Durable dispatch evidence; results stay with their authorized transcript/job owner."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import uuid4

from pydantic import TypeAdapter
import sqlalchemy as sa

from config.settings import production_like_environment
from framework.artifacts.json_contract import canonical_json_hash
from framework.database.connection import require_resolved_tenant_name, tenant_write_scope
from framework.exceptions import ToolError
from framework.models.executable import ExecutionContext
from framework.services.conversation_root_turn_service import fence_current_root_turn
from framework.tools.runtime_context import ToolRuntimeContext

ToolSideEffects = Literal["unclassified", "none", "idempotent", "once"]
_JSON_ARGUMENTS = TypeAdapter(dict[str, Any])


def operation_key(runtime: ToolRuntimeContext) -> str:
    """One logical call remains one operation across approval and worker attempts."""
    conversation = runtime.conversation.conversation_id
    scope = (
        ["conversation", conversation]
        if conversation is not None
        else ["root", runtime.execution.root_call_id or runtime.execution.call_id]
    )
    return canonical_json_hash(["tool-operation-v1", runtime.identity.tenant_id, scope, runtime.execution.call_id])


def _refuse(tool_name: str, status: str) -> ToolError:
    completed = status == "completed"
    return ToolError(
        "This operation finished. Inspect its existing result or reconcile it before requesting a new action."
        if completed
        else (
            "An earlier attempt may have performed this operation. "
            "Reconcile its outcome before requesting a new action."
        ),
        tool_name=tool_name,
        error_type="TOOL_OPERATION_ALREADY_COMPLETED" if completed else "TOOL_OPERATION_OUTCOME_UNKNOWN",
        is_retryable=False,
        details={"operation_status": status},
    )


@asynccontextmanager
async def tool_operation_receipt(
    *,
    tool_name: str,
    side_effects: ToolSideEffects,
    arguments: dict[str, Any],
    context: ExecutionContext,
    runtime: ToolRuntimeContext,
) -> AsyncIterator[None]:
    """Admit a once body once, including its asynchronous iterator consumption.

    A started row is deliberately not stealable, even after its worker dies.
    Neither a lease timeout nor an exception proves that an external side effect
    did not happen. Idempotent implementations own their provider operation ID.
    """
    from framework.batch.job_store import (  # noqa: PLC0415  # LAYER-1: cycle via framework.batch.job_store
        current_job_claim,
        lock_processing_claim_in_session,
    )

    claim = current_job_claim()
    if claim is not None and claim.operation == "tool_async" and claim.tool_call_id == runtime.execution.call_id:
        captured = claim.tool_replay_policy
        if captured is not None and captured != side_effects:
            raise ToolError(
                "The queued tool replay policy changed; review this dispatch before creating a new action.",
                tool_name=tool_name,
                error_type="TOOL_REPLAY_POLICY_CHANGED",
                is_retryable=False,
            )
        if claim.failed_attempts > 0 and (captured is None or side_effects == "unclassified"):
            raise _refuse(tool_name, "unknown")
        if (
            captured is None
            and claim.generation > 1
            and not (
                claim.approval_wait_id is not None
                and claim.approval_wait_call_id == runtime.execution.call_id
                and claim.failed_attempts == 0
            )
        ):
            raise _refuse(tool_name, "unknown")
    if side_effects != "once":
        yield
        return
    tenant = runtime.identity.tenant_id
    if tenant is None:
        if production_like_environment():
            raise ToolError(
                "A durable tool operation requires an authenticated tenant.",
                tool_name=tool_name,
                error_type="TOOL_OPERATION_TENANT_REQUIRED",
                is_retryable=False,
            )
        # Explicit tenantless local calls cannot be resumed across a worker restart.
        yield
        return
    if require_resolved_tenant_name() != tenant:
        raise PermissionError("Tool operation tenant does not match its database binding")
    key = operation_key(runtime)
    intent = canonical_json_hash(
        {
            "tool_name": tool_name,
            "arguments": _JSON_ARGUMENTS.dump_python(arguments, mode="json"),
            "actor_id": runtime.identity.user_id,
            "agent_id": runtime.identity.agent_id,
            "conversation_id": runtime.conversation.conversation_id,
            "approval_evidence": (
                runtime.execution.approved_evidence.model_dump(mode="json")
                if runtime.execution.approved_evidence is not None
                else None
            ),
        }
    )
    attempt = uuid4()
    # Boundary: the receipt commits before the body runs, and settles in its own transaction after it.
    async with tenant_write_scope(None) as session:
        if claim is not None:
            await lock_processing_claim_in_session(session, claim)
        if context.conversation_id is not None:
            await fence_current_root_turn(session, context.conversation_id)
        admitted = await session.scalar(
            sa.text(
                "INSERT INTO tool_operation_receipts(idempotency_key,intent_digest,attempt_id,status) "
                "VALUES(:key,:intent,:attempt,'started') ON CONFLICT DO NOTHING RETURNING idempotency_key"
            ),
            {"key": key, "intent": intent, "attempt": attempt},
        )
        if admitted is None:
            existing = (
                (
                    await session.execute(
                        sa.text("SELECT intent_digest,status FROM tool_operation_receipts WHERE idempotency_key=:key"),
                        {"key": key},
                    )
                )
                .mappings()
                .one()
            )
            if existing["intent_digest"] != intent:
                raise ToolError(
                    "This call identity already belongs to a different immutable operation.",
                    tool_name=tool_name,
                    error_type="TOOL_OPERATION_IDENTITY_CONFLICT",
                    is_retryable=False,
                )
            raise _refuse(tool_name, existing["status"])
    status = "unknown"
    try:
        yield
        status = "completed"
    finally:
        # If this write fails or the process dies, 'started' preserves the same
        # no-replay decision. No result, arguments or provider secret is copied.
        async with tenant_write_scope(None) as session:
            updated = await session.scalar(
                sa.text(
                    "UPDATE tool_operation_receipts SET status=:status,finished_at=clock_timestamp() "
                    "WHERE idempotency_key=:key AND attempt_id=:attempt AND status='started' RETURNING idempotency_key"
                ),
                {"key": key, "attempt": attempt, "status": status},
            )
            if updated is None:
                raise RuntimeError("Tool operation receipt no longer belongs to its dispatch attempt")
