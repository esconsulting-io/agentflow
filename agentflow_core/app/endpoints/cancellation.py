# pyright: reportArgumentType=false
"""
Cancellation Endpoints

This module provides endpoints for cancelling active agent executions:
- POST /cancel/{call_id} - Cancel a specific execution
- POST /cancel/run/{run_id} - Cancel a conversation run by lifecycle row
- POST /cancel/conversation-message - Cancel by conversation/message IDs
- POST /cancel/all - Cancel all active executions
- POST /cancel/background-task/{task_id} - Cancel a background async task
- GET /active-calls - Get list of active calls
"""

import asyncio
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Security
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from agentflow_core import conversation_part_store
from agentflow_core.app.api_errors import ApiError, api_error_content
from agentflow_core.app.authorization import authorize, user_or_machine_scope
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints.execution_principal import bind_selected_scope_partition
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    MACHINE_CANCELLATIONS_SCOPE,
    is_tenant_admin_user_principal,
    require_user_or_scoped_machine_principal,
)
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.batch.client_request_cancellation import cancel_client_request_scope, prepare_client_request_scope
from agentflow_core.batch.job_cancellation import cancel_processing_sub_agent, mark_cancelled
from agentflow_core.batch.job_store import get_status, validate_async_job_access
from agentflow_core.cancellation import (
    cancel_all_calls,
    cancel_call,
    get_active_calls,
    queue_call_cancellation,
    wait_for_call_inactive,
)
from agentflow_core.chat_runs.agent_chat_runtime import conversation_interaction_marker_id
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.retained_run_cancellation import stop_retained_run
from agentflow_core.conversations.system_events import write_system_event
from agentflow_core.database.base import CONVERSATION_RUN_OPEN_STATUSES, ConversationPartData, ConversationRunData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_call_store import ConversationCallStore
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.conversation_part_statuses import read_part_statuses
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.errors import DATABASE_UNREACHABLE_ERRORS, DatabaseError
from agentflow_core.database.job_control.job_identity import (
    SUB_AGENT_ASYNC_JOB_ID_PREFIX,
    TOOL_ASYNC_JOB_ID_PREFIX,
    async_job_id,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.execution_contract import (
    TERMINAL_OUTCOME_USER_STOPPED,
    is_execution_request_part_type,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.logging.enhanced_logger import request_id_var
from agentflow_core.models.approval_models import ApprovalRequest
from agentflow_core.models.client_request_cancellation import (
    ClientRequestCancellationReceipt,
    PreparedClientRequestScope,
)
from agentflow_core.models.executable import EventType
from agentflow_core.models.retained_run_cancellation import RetainedRunCancellationReceipt
from agentflow_core.models.system_events import SystemEventKind
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_value
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.principal_ref import parse_canonical_principal_id
from agentflow_core.utils.validation import is_unpadded_str

logger = get_logger()

router = APIRouter(
    prefix="/cancel",
    tags=["cancellation"],
    dependencies=[Depends(bind_selected_scope_partition)],
)

# Maps the internal ``scope`` tag to its human-readable label for both the
# rendered event body and the SPA timeline ``trigger_display``. ``call`` =
# single-execution cancel, ``run`` = conversation-run cancel (also used by
# ``cancel_conversation_message`` since that path delegates to the run cancel),
# ``all`` = ``cancel_all_executions``.
_SCOPE_LABELS = {
    "call": "execution",
    "run": "conversation run",
    "all": "executions for this conversation",
    "descendants": "background work",
}


SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS = 2.0
_TENANT_ADMIN_CANCEL_DETAIL = "Tenant admin permission is required to cancel another user's conversation run."

# Who authorized a cancellation: the run's owner (or a conversation editor acting on
# their own calls), or a tenant admin stopping another user's run in its tenant and partition.
CancellationAuthority = Literal["owner", "tenant_admin"]
CONVERSATION_WRITE_ACCESS_LEVEL = "editor"
_ROOT_EXECUTION_CANCELLATION_REASON = "Root execution was cancelled by user request"


async def _record_cancelled_approval_projections(
    approvals: list[ApprovalRequest],
    *,
    conversation_id: str,
    root_call_id: str,
) -> None:
    """Persist terminal timeline events and retire attention markers."""
    approvals_with_calls = [approval for approval in approvals if approval.call_id]
    if not approvals_with_calls:
        return

    try:
        first_seq = await conversation_part_store.reserve_conversation_part_seq_block(
            conversation_id,
            block_size=len(approvals_with_calls),
        )
    except Exception:  # noqa: BLE001 - marker retirement must still run
        logger.warning(
            "Failed to reserve cancelled approval event sequences",
            event="cancellation.approval.seq_reserve_failed",
            exc_info=True,
        )
        first_seq = None
    for offset, approval in enumerate(approvals_with_calls):
        call_id = approval.call_id
        assert call_id is not None
        if first_seq is not None:
            try:
                await ExecutionService.record_interaction_event(
                    conversation_id=conversation_id,
                    call_id=call_id,
                    root_call_id=root_call_id,
                    event_type=EventType.APPROVAL_CANCELLED.value,
                    payload={
                        "id": approval.id,
                        "tool_name": approval.tool_name,
                        "reason": _ROOT_EXECUTION_CANCELLATION_REASON,
                    },
                    seq=first_seq + offset,
                    parent_call_id=call_id,
                    part_id=f"cancelled_approval_{approval.id}",
                    extra_metadata={
                        "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
                        "execution_status": "cancelled",
                    },
                )
            except Exception:  # noqa: BLE001 - durable approval cancellation already succeeded
                logger.warning(
                    f"Failed to persist cancelled approval event {approval.id}",
                    event="cancellation.approval.event_persist_failed",
                    exc_info=True,
                )
        try:
            await ConversationService.resolve_marker(
                conversation_interaction_marker_id(conversation_id, "needs_approval", approval.id)
            )
        except Exception:  # noqa: BLE001 - durable approval cancellation already succeeded
            logger.warning(
                f"Failed to resolve cancelled approval marker {approval.id}",
                event="cancellation.approval.marker_resolve_failed",
                exc_info=True,
            )


async def _record_user_cancellation_event(
    *,
    conversation_id: str,
    cancelled_call_ids: list[str],
    scope: Literal["call", "run", "all", "descendants"],
    triggered_by_user_id: str,
    authority: CancellationAuthority,
    root_call_id: str | None = None,
    run_id: str | None = None,
) -> bool:
    """Best-effort write of a ``system_event`` describing a user cancellation.

    The event is durable and surfaces in the agent's next-turn rendered context
    via ``history_rebuilder``'s ``SYSTEM_EVENT_PART_TYPES`` path, and in the SPA
    timeline on cold reload via ``timeline_service`` rendering. The event row
    is always written at the top of the conversation (``parent_call_id=None``)
    because ``timeline_service._extract_system_events`` only surfaces system
    events whose root parts the timeline visits — nesting the row under the
    cancelled call would hide it from the SPA forever.

    Content is wrapped in the standard ``<system_events><user_cancellation>``
    envelope via ``system_event_block`` so ``conversation_memory`` recognizes
    it as a system event (not a real user turn) during pruning and
    summarization. ``extra_metadata`` uses the codebase's canonical
    ``trigger_type`` / ``trigger_display`` keys so the SPA timeline renders it
    without bespoke handling.

    The rendered body never includes ``triggered_by_user_id`` — that value is
    an Auth0 sub like ``auth0|abc123`` and the event content is replayed back
    to the LLM as a user-role message on every subsequent turn. In multi-user
    conversations (workflow-triggered runs where the owner differs from the
    cancel actor) the LLM could otherwise echo that sub back to another user.
    The sub is retained in ``extra_metadata.triggered_by_user_id`` for audit
    only — that field is not part of the LLM-visible content. ``authority``
    records whether that actor stopped the run as its owner or as a tenant admin.

    Run confirmations use a deterministic ``part_id`` so retries write the same
    notice. Other cancellation scopes retain their per-request timestamp identity.
    Failures are swallowed so we never break the cancel response, and the
    write itself is bounded by ``SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS`` so a
    slow database does not block the response.

    Returns ``True`` when the durable write completed, ``False`` on timeout or
    exception. Callers surface this on the cancel response as
    ``system_event_written`` so the SPA can skip its refresh-replace step when
    the in-memory synthesized pill is the only surviving signal.
    """
    try:
        now = utc_now_aware()
        scope_label = _SCOPE_LABELS.get(scope, scope)
        actor_label = "A tenant admin" if authority == "tenant_admin" else "User"
        body = f"{actor_label} cancelled the in-flight {scope_label} at {now.isoformat()}."
        if cancelled_call_ids:
            body += f" Cancelled call IDs: {', '.join(cancelled_call_ids)}."
        trigger_display = f"{actor_label} cancelled {scope_label}"
        identity_key = root_call_id or run_id or (cancelled_call_ids[0] if cancelled_call_ids else conversation_id)
        part_id = f"user_cancel_run_{run_id}" if run_id else f"user_cancel_{identity_key}_{int(now.timestamp() * 1000)}"
        await asyncio.wait_for(
            write_system_event(
                conversation_id=conversation_id,
                part_id=part_id,
                kind=SystemEventKind.USER_CANCELLATION,
                trigger_display=trigger_display,
                body=body,
                metadata={
                    "cancelled_call_ids": cancelled_call_ids,
                    "cancelled_at": now.isoformat(),
                    "scope": scope,
                    "triggered_by_user_id": triggered_by_user_id,
                    "authority": authority,
                    "root_call_id": root_call_id,
                    "run_id": run_id,
                },
                parent_call_id=None,
                root_call_id=None,
            ),
            timeout=SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS,
        )
        return True
    except TimeoutError:
        logger.warning(
            f"user_cancellation system_event write timed out for {conversation_id} after "
            f"{SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS}s",
            event="user_cancellation_event_write_timeout",
            data={
                "conversation_id": conversation_id,
                "scope": scope,
                "timeout_seconds": SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS,
            },
        )
        return False
    except Exception as exc:  # noqa: BLE001 — system_event is best-effort; never break the cancel response
        logger.warning(
            f"Failed to record user_cancellation system_event for {conversation_id}: {redact_value(str(exc))}",
            event="user_cancellation_event_write_failed",
            data={"conversation_id": conversation_id, "scope": scope, "error": redact_value(str(exc))},
            exc_info=True,
        )
        return False


_CANCELLATION_SCOPE_DENIED = "Machine principals require the 'agentflow:cancellations' scope for cancellation APIs."


async def authenticate_cancellation_principal(
    current_principal: Annotated[
        AuthenticatedPrincipal, Security(get_current_principal, scopes=[MACHINE_CANCELLATIONS_SCOPE])
    ],
) -> AuthenticatedPrincipal:
    """Authenticate cancellation APIs, including scoped M2M delegated-user calls (no authorization decision)."""
    return current_principal


# Cancellation routes: any user, or a machine token carrying agentflow:cancellations.
CancellationPrincipal = authorize(
    user_or_machine_scope(MACHINE_CANCELLATIONS_SCOPE),
    detail=_CANCELLATION_SCOPE_DENIED,
    principal=Depends(authenticate_cancellation_principal),
)


async def get_cancellation_principal(
    current_principal: Annotated[AuthenticatedPrincipal, Depends(authenticate_cancellation_principal)],
) -> AuthenticatedPrincipal:
    """Authenticate and authorize a cancellation caller imperatively (routes not yet on ``CancellationPrincipal``)."""
    require_user_or_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_CANCELLATIONS_SCOPE,
        detail=_CANCELLATION_SCOPE_DENIED,
    )
    return current_principal


class CancelConversationMessageRequest(BaseModel):
    """Request payload for cancelling a run before the root call id is known client-side."""

    model_config = ConfigDict(extra="forbid", strict=True)

    conversation_id: str = Field(..., min_length=1, max_length=128)
    message_id: str = Field(..., min_length=1, max_length=128)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    require_unique_run: StrictBool = False

    @field_validator("conversation_id", "message_id", "run_id")
    @classmethod
    def exact_run_selector(cls, value: str | None) -> str | None:
        if value is not None and not is_unpadded_str(value):
            raise ValueError("Conversation run selectors must be exact identities")
        return value

    @model_validator(mode="after")
    def one_run_selector(self) -> "CancelConversationMessageRequest":
        if self.run_id is not None and self.require_unique_run:
            raise ValueError("Pass run_id or require_unique_run, not both")
        return self


class PrepareClientRequest(BaseModel):
    """Inert preparation under the actual authenticated execution identity."""

    model_config = ConfigDict(extra="forbid", strict=True)

    client_call_id: str = Field(min_length=1, max_length=255)

    @field_validator("client_call_id")
    @classmethod
    def exact_correlation(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("client_call_id must be an exact identity")
        return value


class CancelClientRequest(PrepareClientRequest):
    """An explicit prepared scope, never an arbitrary server call handle."""

    scope_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    execution_principal_id: str = Field(min_length=1, max_length=255)
    after_admission_id: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )

    @field_validator("execution_principal_id")
    @classmethod
    def exact_principal(cls, value: str) -> str:
        parse_canonical_principal_id(value)
        return value


async def tenant_admin_cancellation_authority(current_user: AuthenticatedPrincipal) -> CancellationAuthority:
    """Resolve whether a canceller acts as a tenant admin or under the owner/grant rules.

    Only a user principal carrying the signed ``agentflow:admin`` permission is a tenant
    admin here, including a delegated machine token whose actor is that admin. A bare
    machine token represents a service, not a human admin, so it keeps the owner rules.
    """
    if await is_tenant_admin_user_principal(current_user, detail=_TENANT_ADMIN_CANCEL_DETAIL):
        return "tenant_admin"
    return "owner"


async def _require_conversation_in_current_partition(conversation_id: str) -> None:
    """Admit a tenant admin to a conversation only in the request's exact runtime partition.

    The tenant boundary is the request's tenant database; the partition boundary is exact,
    so an unpartitioned request addresses only unpartitioned conversations.
    """
    db = await get_database()
    conversation = await ConversationStore(db).get_conversation(conversation_id)
    if conversation is None or conversation.scope_partition_key != current_runtime_scope_partition():
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, "Conversation not found")


async def _cancel_conversation_run(
    run_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    authority: CancellationAuthority,
    conversation_access_checked: bool = False,
) -> dict[str, Any] | JSONResponse:
    """Cancel a conversation run using its server-side lifecycle row.

    An owner-authority caller needs a conversation write grant and, for an owned run,
    must be its owner. A tenant-admin caller skips both, but only for a conversation in
    its own tenant and exact runtime partition; the stop is then delivered to the run's
    owner's execution (registry handles, background jobs) and audited as the admin.
    """
    request_id = request_id_var.get(None) or "unknown"
    run, execution_user_id = await _authorize_run_cancellation(
        run_id=run_id,
        authority=authority,
        conversation_access_checked=conversation_access_checked,
        current_user=current_user,
    )

    async def cancellation_response(
        fully_cancelled: bool, *, receipt: RetainedRunCancellationReceipt | None = None
    ) -> dict[str, Any]:
        return await _run_cancellation_response(
            fully_cancelled=fully_cancelled,
            run=run,
            current_user=current_user,
            authority=authority,
            run_id=run_id,
            receipt=receipt,
        )

    async def terminal_response(
        terminal_run: ConversationRunData, *, conflict_detail: str
    ) -> dict[str, Any] | JSONResponse:
        # The root's in-process children and approvals settle with the root; its
        # background subtree settles through a durable Stop job.
        children_settled = (
            await _safe_mark_children_cancelled(
                terminal_run.conversation_id,
                terminal_run.root_call_id,
                tenant=current_user.tenant_name,
                user_id=execution_user_id,
            )
            if terminal_run.status == "cancelled" and terminal_run.root_call_id
            else True
        )
        try:
            stopped = await stop_retained_run(terminal_run, current_user, authority=authority)
        except PermissionError as exc:
            raise ApiError(
                404, ErrorCode.TERMINAL_RUN_MISSING, "The owned terminal run source is no longer available"
            ) from exc
        except (DatabaseError, ConnectionError, TimeoutError, ValueError) as exc:
            raise ApiError(
                503, ErrorCode.CANCEL_EVIDENCE_UNAVAILABLE, "Retained run cancellation evidence is unavailable"
            ) from exc
        receipt = stopped.receipt
        if not children_settled:
            receipt = receipt.model_copy(
                update={"status": "UNKNOWN", "confirmed": False, "reason_code": "CHILD_DRAIN_UNAVAILABLE"}
            )
        if terminal_run.status == "cancelled":
            return await cancellation_response(receipt.confirmed, receipt=receipt)
        # A root that completed or failed won the race with Stop: its answer is not
        # cancelled (the SPA reconciles on 409), but its remaining background work is.
        if stopped.stopped_any:
            await _record_user_cancellation_event(
                conversation_id=run.conversation_id,
                cancelled_call_ids=[],
                scope="descendants",
                triggered_by_user_id=current_user.user_id,
                authority=authority,
                root_call_id=run.root_call_id,
                run_id=run_id,
            )
        return JSONResponse(
            status_code=409,
            content=api_error_content(
                code=ErrorCode.CONFLICT,
                message=conflict_detail,
                request_id=request_id,
                legacy_fields={"cancellation_receipt": receipt.model_dump(mode="json")},
            ),
            headers={"X-Request-ID": request_id},
        )

    def already_finished(status: str) -> str:
        return f"Conversation run '{run_id}' is already {status} and cannot be cancelled"

    if run.status in {"cancelled", "completed", "failed"}:
        return await terminal_response(run, conflict_detail=already_finished(run.status))
    if not run.root_call_id:
        raise ApiError(
            409,
            ErrorCode.RUN_CANCEL_HANDLE_MISSING,
            f"Conversation run '{run_id}' does not have a cancellation handle yet",
        )

    success = await cancel_call(
        run.root_call_id,
        tenant=current_user.tenant_name,
        user_id=execution_user_id,
    )
    if not success:
        fresh_run = await ConversationService.get_run(run_id)
        if fresh_run is not None and fresh_run.status in {"cancelled", "completed", "failed"}:
            return await terminal_response(fresh_run, conflict_detail=already_finished(fresh_run.status))
        queued = await queue_call_cancellation(
            run.root_call_id,
            tenant=current_user.tenant_name,
            user_id=execution_user_id,
        )
        if not queued:
            raise ApiError(
                503,
                ErrorCode.CANCELLATION_DELIVERY_UNAVAILABLE,
                f"Cancellation delivery for conversation run '{run_id}' is temporarily unavailable",
            )
        # The call may not have registered yet, or its registry entry may have
        # disappeared just before durable finalization. The owner-scoped marker
        # closes the former race; the run row remains the confirmation source.
        return await cancellation_response(False)

    await _safe_mark_children_cancelled(
        run.conversation_id,
        run.root_call_id,
        tenant=current_user.tenant_name,
        user_id=execution_user_id,
    )

    # The run row is the authority used by timeline, metadata and reconnect.
    # Deregistration can precede finalization, so it cannot confirm Stop.
    for _ in range(4):
        fresh_run = await ConversationService.get_run(run_id)
        if fresh_run is not None and fresh_run.status in {"cancelled", "completed", "failed"}:
            return await terminal_response(
                fresh_run, conflict_detail=f"Conversation run '{run_id}' finished as {fresh_run.status}"
            )
        await asyncio.sleep(0.25)

    logger.info(f"Cancellation requested for conversation run {run_id} (root_call_id={run.root_call_id})")
    return await cancellation_response(False)


async def _authorize_run_cancellation(
    *,
    run_id: str,
    authority: CancellationAuthority,
    conversation_access_checked: bool,
    current_user: AuthenticatedPrincipal,
) -> tuple[ConversationRunData, str]:
    run = await ConversationService.get_run(run_id)
    if run is None:
        raise ApiError(404, ErrorCode.CONVERSATION_RUN_NOT_FOUND, f"Conversation run '{run_id}' not found")

    if authority == "tenant_admin":
        if not conversation_access_checked:
            await _require_conversation_in_current_partition(run.conversation_id)
        if run.user_id is None:
            raise ApiError(409, ErrorCode.RUN_OWNER_MISSING, f"Conversation run '{run_id}' has no owner to cancel as")
        execution_user_id = run.user_id
        logger.info(
            f"Tenant admin cancelling conversation run {run_id}",
            event="tenant_admin_run_cancellation",
            data={
                "run_id": run_id,
                "conversation_id": run.conversation_id,
                "admin_user_id": current_user.user_id,
                "run_owner_user_id": run.user_id,
            },
        )
    else:
        if not conversation_access_checked:
            await require_conversation_access(
                run.conversation_id,
                current_user.user_id,
                required_access_level=CONVERSATION_WRITE_ACCESS_LEVEL,
            )
        if run.user_id and run.user_id != current_user.user_id:
            raise ApiError(403, ErrorCode.RUN_CANCEL_DENIED, "Not authorized to cancel this conversation run")
        execution_user_id = current_user.user_id
    return run, execution_user_id


async def _run_cancellation_response(
    *,
    fully_cancelled: bool,
    run: ConversationRunData,
    current_user: AuthenticatedPrincipal,
    authority: CancellationAuthority,
    run_id: str,
    receipt: RetainedRunCancellationReceipt | None,
) -> dict[str, Any]:
    system_event_written = False
    if fully_cancelled:
        system_event_written = await _record_user_cancellation_event(
            conversation_id=run.conversation_id,
            cancelled_call_ids=[run.root_call_id] if run.root_call_id else [],
            scope="run",
            triggered_by_user_id=current_user.user_id,
            authority=authority,
            root_call_id=run.root_call_id,
            run_id=run_id,
        )
    response: dict[str, Any] = {
        "success": True,
        "message": f"Conversation run '{run_id}' cancelled"
        if fully_cancelled
        else f"Cancellation requested for conversation run {run_id}",
        "run_id": run_id,
        "conversation_id": run.conversation_id,
        "message_id": run.message_id,
        "root_call_id": run.root_call_id,
        "status": "cancelled" if fully_cancelled else "cancellation_requested",
        "fully_cancelled": fully_cancelled,
        "retryable": not fully_cancelled,
        "system_event_written": system_event_written,
        "authority": authority,
    }
    if receipt is not None:
        response["cancellation_receipt"] = receipt
    return response


async def mark_active_execution_children_cancelled(
    conversation_id: str,
    root_call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> bool:
    """Mark active execution request parts under a cancelled root call as cancelled.

    Only a child that runs as a background job has its own cancellation handle and job, both keyed by
    ``async_job_id`` (conversation id + the child's call id); in-process children share the root's token.
    ``cancel_call`` and ``mark_cancelled`` return ``False`` on the legitimate
    no-op case (unknown handle / non-cancellable job status); real DB or
    Redis failures raise. We tolerate per-child raises so one child's hiccup
    doesn't strand sibling cancels in the same loop.
    """
    db = await get_database()
    # Cancellation cares about runtime execution state, not UI visibility:
    # rows whose turn was just cascade-replaced by a regenerate may still
    # be queued/running and need their cancel tokens flipped.
    turn_parts = await ConversationPartReadStore(db).get_conversation_parts(
        conversation_id, root_call_id=root_call_id, include_replaced=True
    )
    all_children_confirmed = True
    approval_call_ids: set[str] = set()
    settled_request_ids: list[str] = []

    for part in turn_parts:
        scoped_call_id = getattr(part, "call_id", None)
        if scoped_call_id is not None and (not scoped_call_id or scoped_call_id != scoped_call_id.strip()):
            if is_execution_request_part_type(part.part_type) and part.status in {"queued", "running"}:
                all_children_confirmed = False
            continue
        if scoped_call_id:
            approval_call_ids.add(scoped_call_id)
        if not is_execution_request_part_type(part.part_type):
            continue
        if part.status not in {"queued", "running"}:
            continue
        try:
            cancellation_delivered = False
            job_cancelled = False
            if part.call_id:
                job_id = async_job_id(
                    SUB_AGENT_ASYNC_JOB_ID_PREFIX
                    if part.part_type == "sub_agent_request"
                    else TOOL_ASYNC_JOB_ID_PREFIX,
                    conversation_id,
                    part.call_id,
                )
                job = await get_status(job_id) if user_id is not None else None
                if job is not None and job["created_by_user_id"] != user_id:
                    # Another user's work cannot be cancelled or treated as settled by this Stop.
                    all_children_confirmed = False
                    continue
                cancellation_delivered = await cancel_call(job_id, tenant=tenant, user_id=user_id)
                job_cancelled = await mark_cancelled(job_id, reason=_ROOT_EXECUTION_CANCELLATION_REASON)
            if not cancellation_delivered and not job_cancelled:
                all_children_confirmed = False
                continue
            # mark_cancelled owns the exact request's terminal settlement transaction.
            # A delivered signal alone is not proof that an in-process producer settled.
            settled_request_ids.append(part.id)
        except Exception as exc:  # noqa: BLE001 — per-child best-effort; raising would strand sibling cancels
            all_children_confirmed = False
            logger.warning(
                f"Failed to cancel child execution part {part.id} under root {root_call_id}: {redact_value(str(exc))}",
                event="cancellation.child.cancel_failed",
                exc_info=True,
            )
            continue

    if approval_call_ids:
        try:
            cancelled_approvals = await get_approval_manager().cancel_pending_approvals_for_calls(
                approval_call_ids,
                conversation_id=conversation_id,
                canceller_id=user_id or "system",
                reason=_ROOT_EXECUTION_CANCELLATION_REASON,
            )
            await _record_cancelled_approval_projections(
                cancelled_approvals,
                conversation_id=conversation_id,
                root_call_id=root_call_id,
            )
        except Exception:  # noqa: BLE001 - root cancellation already succeeded
            logger.warning(
                f"Failed to cancel approvals under root {root_call_id}",
                event="cancellation.child.approvals_cancel_failed",
                exc_info=True,
            )

    if settled_request_ids:
        try:
            async with session_scope(db, None) as session:
                settled_statuses = await read_part_statuses(
                    session, conversation_id=conversation_id, root_call_id=root_call_id, part_ids=settled_request_ids
                )
            all_children_confirmed = all_children_confirmed and all(
                settled_statuses.get(part_id) == "cancelled" for part_id in settled_request_ids
            )
        except (*DATABASE_UNREACHABLE_ERRORS, ConnectionError, TimeoutError) as exc:
            logger.warning(
                "Child cancellation settlement could not be confirmed",
                event="cancellation.child_settlement_unavailable",
                data={
                    "conversation_id": conversation_id,
                    "root_call_id": root_call_id,
                    "error_type": type(exc).__name__,
                },
            )
            return False

    return all_children_confirmed


async def _single_conversation_parts_of_call(call_id: str) -> list[ConversationPartData]:
    """Return the parts recorded under a registered call id, when they belong to one conversation.

    A registry handle carries no conversation, and a ``call_id`` column value is only unique within one conversation
    (provider tool-call ids repeat across conversations). The handles resolved here are server-generated, so they
    normally resolve to one conversation; one recorded in several is logged and resolves to none of them rather than
    to whichever row sorts first.
    """
    db = await get_database()
    parts = await ConversationCallStore(db).get_parts_by_call_id(call_id)
    conversation_ids = sorted({part.conversation_id for part in parts})
    if len(conversation_ids) > 1:
        logger.warning(
            f"Cancelled call {call_id} is recorded in several conversations; not resolving it to one",
            event="cancelled_call_conversation_ambiguous",
            data={"call_id": call_id, "conversation_ids": conversation_ids},
        )
        return []
    return parts


async def _safe_mark_children_cancelled(
    conversation_id: str,
    root_call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> bool:
    """Best-effort wrapper around ``mark_active_execution_children_cancelled``.

    The root ``cancel_call`` has already succeeded by the time we reach here;
    flipping child part-row statuses is cleanup, so a DB hiccup must not turn
    a successful cancel into a 500.
    """
    try:
        return await mark_active_execution_children_cancelled(
            conversation_id, root_call_id, tenant=tenant, user_id=user_id
        )
    except Exception as exc:  # noqa: BLE001 — child cleanup is best-effort; root cancel already succeeded
        logger.warning(
            f"Failed to mark cancelled child execution parts for {root_call_id}: {redact_value(str(exc))}",
            event="cancellation.child.mark_cancelled_failed",
            exc_info=True,
        )
        return False


async def cancel_active_runs_for_conversation(
    conversation_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
    origin_type: str | None = None,
    settle_timeout_seconds: float = 1.0,
    require_settled: bool = False,
) -> list[str]:
    """Cancel matching open conversation runs, including runs waiting for input.

    Used by the regenerate flow: before cascade-replacing a turn's parts
    we must flip the cancel token on any still-running root call so its
    tools stop firing side effects and its assistant text stops streaming
    into rows that are about to be marked replaced.

    ``origin_type`` limits cancellation to one service-owned run category.
    Returns the list of root_call_ids whose cancellation was requested.
    ``require_settled`` prevents timeline replacement until cancellation was
    delivered and every matching root is known inactive. An unregistered
    queued root is not finished merely because it is absent from the registries.
    Other callers retain best-effort cancellation.
    """
    runs = await ConversationService.list_runs(
        conversation_id,
        statuses=CONVERSATION_RUN_OPEN_STATUSES,
        include_runs_with_active_children=require_settled,
        origin_type=origin_type,
        limit=None,
    )
    cancelled_root_call_ids: list[str] = []
    observed_roots: set[str] = set()
    unconfirmed_root_call_ids: list[str] = []
    runs_without_cancellation_handle: list[str] = []
    for run in runs:
        root_call_id = run.root_call_id
        if not root_call_id or root_call_id != root_call_id.strip():
            if require_settled:
                runs_without_cancellation_handle.append(run.id)
            continue
        observed_roots.add(root_call_id)
        requested = await cancel_call(root_call_id, tenant=tenant, user_id=user_id)
        if requested:
            cancelled_root_call_ids.append(root_call_id)
        elif require_settled and run.status in CONVERSATION_RUN_OPEN_STATUSES:
            unconfirmed_root_call_ids.append(root_call_id)
        if requested or require_settled:
            children_settled = await _safe_mark_children_cancelled(
                conversation_id, root_call_id, tenant=tenant, user_id=user_id
            )
            if require_settled and not children_settled:
                unconfirmed_root_call_ids.append(root_call_id)

    if not runs:
        return []

    deadline = asyncio.get_running_loop().time() + max(0.0, settle_timeout_seconds)
    pending = unconfirmed_root_call_ids
    for call_id in observed_roots if require_settled else cancelled_root_call_ids:
        if not await wait_for_call_inactive(call_id, timeout=max(0.0, deadline - asyncio.get_running_loop().time())):
            pending.append(call_id)

    if pending or runs_without_cancellation_handle:
        logger.warning(
            "Conversation runs did not confirm cancellation",
            event="conversation_run_cancellation_not_settled",
            data={
                "conversation_id": conversation_id,
                "root_call_ids": pending,
                "run_ids_without_cancellation_handle": runs_without_cancellation_handle,
            },
        )
        if require_settled:
            raise ApiError(
                409,
                ErrorCode.CANCELLATION_UNCONFIRMED,
                "The previous turn's cancellation is not yet confirmed. Reload the conversation and try again.",
            )
    return cancelled_root_call_ids


class CancelAllResponse(BaseModel):
    success: Literal[True]
    message: str
    cancelled_calls: list[str]
    count: int
    system_event_written: bool


class ActiveCallsResponse(BaseModel):
    success: Literal[True]
    active_calls: list[str]
    count: int


class TaskCancellationResponse(BaseModel):
    success: Literal[True]
    task_id: str
    status: Literal["cancelled", "cancellation_requested"]
    message: str


class RunCancellationResponse(BaseModel):
    success: Literal[True]
    message: str
    run_id: str
    conversation_id: str
    message_id: str | None
    root_call_id: str | None
    status: Literal["cancelled", "cancellation_requested"]
    fully_cancelled: bool
    retryable: bool
    system_event_written: bool
    authority: CancellationAuthority
    cancellation_receipt: RetainedRunCancellationReceipt | None = None


class RunCallCancellationResponse(RunCancellationResponse):
    call_id: str


class CallCancellationResponse(BaseModel):
    success: Literal[True]
    message: str
    call_id: str
    fully_cancelled: bool
    retryable: bool
    system_event_written: bool
    status: Literal["cancellation_requested"] | None = None


@router.post("/all", response_model=CancelAllResponse)
async def cancel_all_executions(
    current_user: AuthenticatedPrincipal = CancellationPrincipal,
):
    """
    Cancel all active executions.

    Returns:
        List of call IDs that were cancelled
    """
    cancelled_calls = await cancel_all_calls(
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
    )
    # ``cancel_all_calls`` returns every registered handle: run roots, other
    # self-registered executions, and background job ids (which own no parts,
    # so their cancelled rows are covered by their root's cascade). We collapse
    # calls onto their root_call_id before writing the event.
    # Each affected conversation gets a single system_event whose
    # ``cancelled_call_ids`` lists only roots — matching the "roots only"
    # contract the SPA timeline renders against.
    all_events_written = True
    targets: dict[str, tuple[str, str]] = {}
    if cancelled_calls:
        try:
            db = await get_database()
            targets = await ConversationCallStore(db).get_cancelled_call_roots(cancelled_calls)
        except DatabaseError:
            logger.exception("Failed to resolve cancelled calls", event="cancelled_call_lookup_failed")
            all_events_written = False

    roots_by_conversation: dict[str, dict[str, None]] = {}
    for call_id in cancelled_calls:
        target = targets.get(call_id)
        if target is None:
            continue
        conversation_id, root_call_id = target
        roots_by_conversation.setdefault(conversation_id, {})[root_call_id] = None
        if root_call_id == call_id:
            await _safe_mark_children_cancelled(
                conversation_id,
                root_call_id,
                tenant=current_user.tenant_name,
                user_id=current_user.user_id,
            )
    for conversation_id, roots in roots_by_conversation.items():
        if not await _record_user_cancellation_event(
            conversation_id=conversation_id,
            cancelled_call_ids=list(roots),
            scope="all",
            triggered_by_user_id=current_user.user_id,
            authority="owner",
        ):
            all_events_written = False

    logger.info(f"Cancellation requested for {len(cancelled_calls)} active calls")
    return {
        "success": True,
        "message": f"Cancellation requested for {len(cancelled_calls)} active calls",
        "cancelled_calls": cancelled_calls,
        "count": len(cancelled_calls),
        "system_event_written": all_events_written,
    }


@router.get("/active-calls", response_model=ActiveCallsResponse)
async def get_active_executions(
    current_user: AuthenticatedPrincipal = Depends(get_cancellation_principal),
):
    """
    Get list of currently active call IDs.

    Returns:
        List of active call IDs
    """
    active_calls = await get_active_calls(
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
    )

    return {
        "success": True,
        "active_calls": active_calls,
        "count": len(active_calls),
    }


@router.post("/run/{run_id}", response_model=RunCancellationResponse, response_model_exclude_unset=True)
async def cancel_conversation_run(
    run_id: str = Path(..., description="The server-side conversation run ID", min_length=1, max_length=128),
    current_user: AuthenticatedPrincipal = CancellationPrincipal,
):
    """Cancel an active conversation run by run ID (owner, conversation editor, or tenant admin)."""
    authority = await tenant_admin_cancellation_authority(current_user)
    return await _cancel_conversation_run(run_id, current_user, authority=authority)


@router.post("/conversation-message", response_model=RunCancellationResponse, response_model_exclude_unset=True)
async def cancel_conversation_message(
    request: CancelConversationMessageRequest,
    current_user: AuthenticatedPrincipal = CancellationPrincipal,
):
    """Cancel the newest run, retaining its identity for terminal retries.

    A tenant admin needs no conversation grant, only a conversation in its tenant and
    exact runtime partition; everyone else needs a conversation write grant.
    """
    authority = await tenant_admin_cancellation_authority(current_user)
    if authority == "tenant_admin":
        await _require_conversation_in_current_partition(request.conversation_id)
    else:
        await require_conversation_access(
            request.conversation_id,
            current_user.user_id,
            required_access_level=CONVERSATION_WRITE_ACCESS_LEVEL,
        )
    if request.run_id is not None:
        exact_run = await ConversationService.get_run(request.run_id)
        if (
            exact_run is None
            or exact_run.conversation_id != request.conversation_id
            or exact_run.message_id != request.message_id
        ):
            raise ApiError(404, ErrorCode.CONVERSATION_RUN_NOT_FOUND, "The exact conversation run was not found")
        return await _cancel_conversation_run(
            exact_run.id, current_user, authority=authority, conversation_access_checked=True
        )
    # Filter `message_id` in SQL so a conversation with many active runs cannot
    # bury the target row past a pagination ceiling.
    matching_runs = await ConversationService.list_runs(
        request.conversation_id,
        message_id=request.message_id,
        **({"limit": 2} if request.require_unique_run else {}),
    )
    if not matching_runs:
        raise ApiError(
            404,
            ErrorCode.CONVERSATION_RUN_NOT_FOUND,
            "No conversation run found for "
            f"conversation_id='{request.conversation_id}' and message_id='{request.message_id}'",
        )
    if request.require_unique_run and len(matching_runs) != 1:
        raise ApiError(
            409, ErrorCode.RUN_TARGET_AMBIGUOUS, "Conversation run target is ambiguous; provide its exact run_id"
        )
    # ``list_runs`` orders by ``updated_at`` for the inbox view, but "newest run"
    # for cancellation must be the most recently *started* one — sort explicitly.
    # `started_at` is NOT NULL on `conversation_runs` (migration 0040 sets a
    # `now()` server default), so queued rows still have a comparable value.
    newest_run = max(matching_runs, key=lambda run: run.started_at)
    return await _cancel_conversation_run(
        newest_run.id, current_user, authority=authority, conversation_access_checked=True
    )


@router.post("/background-task/{task_id}", response_model=TaskCancellationResponse)
async def cancel_background_task(
    task_id: str = Path(
        ...,
        description="The task_id / job_id of the background task to cancel",
        min_length=1,
        max_length=128,
    ),
    current_user: AuthenticatedPrincipal = CancellationPrincipal,
):
    """Cancel a queued or running background async task."""
    job = await get_status(task_id)
    if not job:
        raise ApiError(404, ErrorCode.BACKGROUND_TASK_NOT_FOUND, f"Background task '{task_id}' not found")

    try:
        metadata = validate_async_job_access(job, current_user.user_id)
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.TASK_CANCEL_DENIED, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(409, ErrorCode.TASK_CANCEL_CONFLICT, str(exc)) from exc

    status = str(job.get("status") or "")
    if metadata.get("operation") == "evaluation_run":
        # Cancelling the job alone would strand its run and leave its in-flight chats running.
        raise ApiError(
            409,
            ErrorCode.EVALUATION_CANCEL_REQUIRED,
            "Evaluation runs are cancelled with POST /api/v1/evals/runs/{run_id}/cancel",
        )
    if status == "cancelled":
        return {
            "success": True,
            "task_id": task_id,
            "status": "cancelled",
            "message": f"Background task '{task_id}' is already cancelled",
        }
    if status in {"completed", "failed"}:
        raise ApiError(
            409,
            ErrorCode.TASK_STATE_CONFLICT,
            f"Background task '{task_id}' is already {status} and cannot be cancelled",
        )

    config = metadata.get("config", {})

    tool_call_id = config.get("tool_call_id")

    if status == "processing" and metadata.get("operation") == "sub_agent_async":
        try:
            status, should_signal = await cancel_processing_sub_agent(task_id, current_user.user_id)
        except LookupError as exc:
            raise ApiError(404, ErrorCode.BACKGROUND_TASK_NOT_FOUND, str(exc)) from exc
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.TASK_CANCEL_DENIED, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(409, ErrorCode.TASK_CANCEL_CONFLICT, str(exc)) from exc

        if status in {"completed", "failed"}:
            raise ApiError(
                409,
                ErrorCode.TASK_STATE_CONFLICT,
                f"Background task '{task_id}' is already {status} and cannot be cancelled",
            )
        if not should_signal:
            return {
                "success": True,
                "task_id": task_id,
                "status": "cancelled",
                "message": f"Background task '{task_id}' has been cancelled",
            }

        await cancel_call(task_id, tenant=current_user.tenant_name, user_id=current_user.user_id)
        logger.info(
            "Processing background sub-agent task cancelled",
            data={"task_id": task_id, "tool_call_id": tool_call_id, "user_id": current_user.user_id},
        )
        return {
            "success": True,
            "task_id": task_id,
            "status": "cancelled",
            "message": f"Background task '{task_id}' has been cancelled",
        }

    if status == "queued":
        cancelled = await mark_cancelled(task_id)
        if not cancelled:
            fresh = await get_status(task_id)
            fresh_status = str(fresh.get("status") or "unknown") if fresh else "unknown"
            raise ApiError(
                409,
                ErrorCode.TASK_STATE_CONFLICT,
                f"Background task '{task_id}' could not be cancelled from state '{fresh_status}'",
            )

        logger.info("Queued background task cancelled", data={"task_id": task_id, "user_id": current_user.user_id})
        return {
            "success": True,
            "task_id": task_id,
            "status": "cancelled",
            "message": f"Background task '{task_id}' has been cancelled",
        }

    cancellation_requested = await cancel_call(
        task_id,
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
    )
    if not cancellation_requested:
        fresh = await get_status(task_id)
        fresh_status = str(fresh.get("status") or "unknown") if fresh else "unknown"
        if fresh_status == "cancelled":
            return {
                "success": True,
                "task_id": task_id,
                "status": "cancelled",
                "message": f"Background task '{task_id}' is already cancelled",
            }
        if fresh_status in {"completed", "failed"}:
            raise ApiError(
                409,
                ErrorCode.TASK_STATE_CONFLICT,
                f"Background task '{task_id}' is already {fresh_status} and cannot be cancelled",
            )
        raise ApiError(
            409,
            ErrorCode.TASK_CANCEL_HANDLE_MISSING,
            f"Background task '{task_id}' is running but has no active cancellation handle",
        )

    logger.info(
        "Background task cancellation requested",
        data={"task_id": task_id, "tool_call_id": tool_call_id, "user_id": current_user.user_id},
    )
    return {
        "success": True,
        "task_id": task_id,
        "status": "cancellation_requested",
        "message": f"Cancellation requested for background task '{task_id}'",
    }


@router.post("/client-request/prepare", response_model=PreparedClientRequestScope)
async def prepare_durable_client_request(
    request: PrepareClientRequest,
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            user_or_machine_scope(MACHINE_AGENT_CHAT_SCOPE),
            detail="Machine principals require agentflow:agent:chat for durable client-request preparation.",
            principal=Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE]),
        ),
    ],
) -> PreparedClientRequestScope:
    """Inspect the real execution namespace without starting or stopping a root."""
    try:
        return await prepare_client_request_scope(request.client_call_id)
    except PermissionError as exc:
        raise ApiError(
            403, ErrorCode.CANCEL_IDENTITY_MISSING, "Client-request execution identity is unavailable."
        ) from exc
    except (DatabaseError, ConnectionError, TimeoutError, ValueError) as exc:
        raise ApiError(
            503, ErrorCode.CANCEL_SCOPE_UNAVAILABLE, "Client-request scope preparation is unavailable."
        ) from exc


@router.post("/client-request", response_model=ClientRequestCancellationReceipt)
async def cancel_durable_client_request(
    request: CancelClientRequest,
    current_user: Annotated[AuthenticatedPrincipal, CancellationPrincipal],
) -> ClientRequestCancellationReceipt:
    """Commit durable suppression and advance one finite producer-drain page."""
    authority = await tenant_admin_cancellation_authority(current_user)
    try:
        return await cancel_client_request_scope(
            client_call_id=request.client_call_id,
            scope_id=request.scope_id,
            execution_principal_id=request.execution_principal_id,
            authority=authority,
            after_admission_id=UUID(request.after_admission_id) if request.after_admission_id is not None else None,
        )
    except PermissionError as exc:
        raise ApiError(
            404, ErrorCode.CANCEL_SCOPE_NOT_FOUND, "Client-request cancellation scope was not found."
        ) from exc
    except (DatabaseError, ConnectionError, TimeoutError, ValueError) as exc:
        raise ApiError(
            503, ErrorCode.CANCEL_STATE_UNAVAILABLE, "Client-request cancellation state is unavailable."
        ) from exc


@router.post(
    "/{call_id}",
    response_model=RunCallCancellationResponse | CallCancellationResponse,
    response_model_exclude_unset=True,
)
async def cancel_execution(
    call_id: str = Path(..., description="The call ID of the execution to cancel", min_length=1, max_length=128),
    current_user: AuthenticatedPrincipal = CancellationPrincipal,
):
    """
    Cancel a specific execution by call ID.

    Args:
        call_id: Unique identifier for the execution to cancel

    Returns:
        Success message if cancellation was requested, error if call not found
    """
    run_lookup_failed = False
    try:
        run = await ConversationService.get_run_by_root_call_id(call_id)
    except Exception as exc:  # noqa: BLE001 — still signal the live registry during a DB outage
        run_lookup_failed = True
        run = None
        logger.warning(
            f"Failed to resolve conversation run for call {call_id}: {redact_value(str(exc))}",
            event="cancellation.run.lookup_failed",
            exc_info=True,
        )
    if run is not None:
        authority = await tenant_admin_cancellation_authority(current_user)
        response = await _cancel_conversation_run(run.id, current_user, authority=authority)
        if isinstance(response, JSONResponse):
            return response
        return {**response, "call_id": call_id}

    success = await cancel_call(
        call_id,
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
    )

    if not success:
        if run_lookup_failed:
            raise ApiError(
                503,
                ErrorCode.CANCELLATION_DELIVERY_UNAVAILABLE,
                f"Cancellation delivery for call '{call_id}' is temporarily unavailable",
            )
        logger.warning(f"Call not found for cancellation: {call_id}", event="cancellation.call.not_found")
        raise ApiError(404, ErrorCode.ACTIVE_CALL_NOT_FOUND, f"Active call with ID '{call_id}' not found")

    if run_lookup_failed:
        # Cancellation was delivered, but without the durable run lookup we
        # cannot honestly claim lifecycle convergence or write its notice.
        return {
            "success": True,
            "message": f"Cancellation requested for call {call_id}",
            "call_id": call_id,
            "status": "cancellation_requested",
            "fully_cancelled": False,
            "retryable": True,
            "system_event_written": False,
        }

    # Non-chat executions can still own persisted conversation parts.
    conversation_id: str | None = None
    try:
        parts = await _single_conversation_parts_of_call(call_id)
    except Exception as exc:  # noqa: BLE001 — best-effort lookup; cancel succeeded regardless
        logger.warning(
            f"Failed to resolve conversation for cancelled call {call_id}: {redact_value(str(exc))}",
            event="cancellation.conversation.lookup_failed",
            exc_info=True,
        )
        parts = []
    if parts:
        conversation_id = parts[0].conversation_id
    else:
        logger.debug(
            f"No conversation resolvable for cancelled call {call_id}; skipping user_cancellation event",
            event="user_cancellation_conversation_unresolved",
            data={"call_id": call_id},
        )

    children_fully_cancelled = True
    system_event_written = False
    if conversation_id is not None:
        children_fully_cancelled = await _safe_mark_children_cancelled(
            conversation_id,
            call_id,
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
        )
        system_event_written = await _record_user_cancellation_event(
            conversation_id=conversation_id,
            cancelled_call_ids=[call_id],
            scope="call",
            triggered_by_user_id=current_user.user_id,
            authority="owner",
            root_call_id=call_id,
        )

    root_fully_cancelled = await wait_for_call_inactive(call_id, timeout=1.0, poll_interval=0.25)
    if root_fully_cancelled and not children_fully_cancelled and conversation_id is not None:
        children_fully_cancelled = await _safe_mark_children_cancelled(
            conversation_id,
            call_id,
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
        )
    fully_cancelled = root_fully_cancelled and children_fully_cancelled

    logger.info(f"Cancellation requested for call: {call_id} (fully_cancelled={fully_cancelled})")
    return {
        "success": True,
        "message": f"Cancellation requested for call {call_id}",
        "call_id": call_id,
        "fully_cancelled": fully_cancelled,
        "retryable": not fully_cancelled,
        "system_event_written": system_event_written,
    }
