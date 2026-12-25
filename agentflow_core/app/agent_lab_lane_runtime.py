"""HTTP-owned Lab dispatch and the recoverable worker entry point."""

import asyncio
from contextlib import contextmanager
from typing import Any, Awaitable, Iterator, TypeVar

from fastapi import BackgroundTasks
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel

from agentflow_core.agent_lab.conversations import agent_lab_lane_job_id
from agentflow_core.agent_lab.tool_behavior import agent_lab_tool_behavior_scope, stored_tool_behavior
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_chat_execution import execute_agent_chat
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.candidate_setup import require_unchanged_setup
from agentflow_core.app.endpoints.agent_lab_dispatch import build_stored_dispatch_request, stored_dispatch_fingerprint
from agentflow_core.app.endpoints.shared import (
    ERROR_CODE_DUPLICATE_IN_FLIGHT,
    ERROR_CODE_TURN_IN_FLIGHT,
    SubAgentCallRequest,
)
from agentflow_core.app.evaluation_tool_behavior import validate_saved_tool_mocks
from agentflow_core.app.sub_agent_start_service import start_sub_agent
from agentflow_core.batch.job_store import (
    defer_processing_job,
    expire_stopped_dispatch_claim,
    get_job,
    mark_completed,
    mark_failed,
    mark_processing,
    parse_job_metadata,
    run_with_processing_lease,
)
from agentflow_core.context.tool_context import set_full_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.access_control_service import require_conversation_access
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.job_control.job_claim import (
    BatchJobClaimLost,
    BatchJobOwnership,
    job_claim_scope,
    lock_processing_claim_in_session,
)
from agentflow_core.database.proposed_assignments import proposed_setup_scope
from agentflow_core.evals.context import EvalChatContext
from agentflow_core.execution.model_policy_snapshot import require_runtime_model_policy_overlay
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution.scoped_runtime import capture_runtime_model_policy_overlay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.candidate_config_overrides import SETUP_KEY
from agentflow_core.models.proposed_setup import ProposedSetup
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.invariants import present
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.workers.agent_lab_dispatch_jobs import RequestLaneClaim, lane_principal_snapshot
from agentflow_core.workers.batch_capacity import job_capacity_context
from agentflow_core.workers.batch_worker import _request_payload_from_job


@contextmanager
def request_lane_publication(
    background_tasks: BackgroundTasks | None,
    principal: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
) -> Iterator[list[RequestLaneClaim] | None]:
    claims: list[RequestLaneClaim] | None = [] if background_tasks is not None else None
    try:
        yield claims
    except BaseException:
        for claim in claims or ():
            claim.capacity.release()
        raise
    else:
        if background_tasks is not None and claims:
            background_tasks.add_task(_run_request_owned_lanes, tuple(claims), principal, credentials)


async def _run_request_owned_lanes(
    claims: tuple[RequestLaneClaim, ...],
    principal: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
) -> None:
    async def run(claim: RequestLaneClaim) -> None:
        claim.started = True
        try:
            async with tenant_context(principal.tenant_name):
                job = await get_job(claim.ownership.job_id)
                if job is None:
                    return

                payload = _request_payload_from_job(job, parse_job_metadata(job))
                await process_agent_lab_lane_job(
                    job_id=claim.ownership.job_id,
                    request_payload=payload,
                    tenant_id=principal.tenant_name,
                    user_id=principal.user_id,
                    ownership=claim.ownership,
                    credentials=credentials,
                    request_principal=principal,
                )
        finally:
            claim.capacity.release()

    tasks = [
        asyncio.create_task(run(claim), context=job_capacity_context(claim.ownership.job_id, claim.capacity))
        for claim in claims
    ]
    # allow[ASYNC-3/unbounded-gather:capped-upstream]: claims are already capped by the claimed job capacity
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for claim, result in zip(claims, results, strict=True):
        if isinstance(result, BaseException):
            get_logger().error(
                "Request-owned Lab dispatch interrupted",
                data={
                    "job_id": claim.ownership.job_id,
                    "error_type": type(result).__name__,
                },
            )


class RequestOwnedLabResponse(JSONResponse):
    """Release admission when send fails before Starlette can start background work."""

    def __init__(self, result: BaseModel, *, tasks: BackgroundTasks, claims: list[RequestLaneClaim], tenant: str):
        super().__init__(result.model_dump(mode="json", by_alias=True), background=tasks)
        self.claims = tuple(claims)
        self.tenant = tenant

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            for claim in self.claims:
                claim.capacity.release()
            # A response-send failure must not leave undispatched claims waiting for their full lease.
            undispatched = [claim for claim in self.claims if not claim.started]
            if undispatched:
                try:
                    async with tenant_context(self.tenant):
                        for claim in undispatched:
                            await expire_stopped_dispatch_claim(
                                job_id=claim.ownership.job_id, claim_generation=claim.ownership.generation
                            )
                except Exception as exc:  # noqa: BLE001 - expiry remains backed by the durable lease.
                    get_logger().warning(
                        "Could not expire undispatched Lab claims",
                        data={"error_type": type(exc).__name__},
                        exc_info=True,
                    )


_Result = TypeVar("_Result", bound=BaseModel)


def request_owned_lab_response(
    result: _Result,
    *,
    tasks: BackgroundTasks | None,
    claims: list[RequestLaneClaim] | None,
    principal: AuthenticatedPrincipal,
) -> _Result | JSONResponse:
    if tasks is None or not claims:
        return result
    return RequestOwnedLabResponse(result, tasks=tasks, claims=claims, tenant=principal.tenant_name)


async def process_agent_lab_lane_job(
    *,
    job_id: str,
    request_payload: JsonObject,
    tenant_id: str,
    user_id: str | None,
    ownership: BatchJobOwnership | None = None,
    credentials: HTTPAuthorizationCredentials | None = None,
    request_principal: AuthenticatedPrincipal | None = None,
) -> None:
    async with tenant_context(tenant_id):
        if ownership is None:
            ownership = await mark_processing(job_id)
        if ownership is None:
            return
        try:
            async with session_scope(await get_database(), None) as session:
                await lock_processing_claim_in_session(session, ownership)
            if credentials is not None:
                if (
                    request_principal is None
                    or lane_principal_snapshot(request_principal) != request_payload["principal"]
                ):
                    raise ValueError("The active request does not match the accepted Lab actor and scope")
                if (
                    request_principal.runtime_budget_context is None
                    or request_principal.runtime_budget_context.model_dump(mode="json", by_alias=True)
                    != request_payload["budget_context"]
                ):
                    raise ValueError("The active request budget differs from the accepted Lab action")
                active_overlay = capture_runtime_model_policy_overlay(request_principal)
                if (active_overlay.to_payload() if active_overlay is not None else None) != request_payload.get(
                    "model_policy_overlay"
                ):
                    raise ValueError("The active request model policy differs from the accepted Lab action")
            principal = AuthenticatedPrincipal.model_validate(
                {
                    **request_payload["principal"],
                    "runtime_budget_context": BudgetContext.model_validate(request_payload["budget_context"]),
                    "runtime_model_policy_overlay": (
                        overlay.to_payload()
                        if (overlay := require_runtime_model_policy_overlay(request_payload, owner="Lab lane"))
                        is not None
                        else None
                    ),
                }
            )
            if (
                principal.tenant_name != tenant_id
                or principal.user_id != user_id
                or principal.user_id != request_payload["requested_by_user_id"]
            ):
                raise ValueError("Lab lane actor does not match its tenant and job owner")

            set_full_context(bearer_token=None, auth_principal=principal)
            parent = await ConversationService.get_conversation(request_payload["session_id"])
            if parent is None:
                raise ValueError("Lab session is unavailable")
            with bound_scope_partition(parent.scope_partition_key, creation_scope=parent.creation_scope):
                await require_conversation_access(parent.id, principal.user_id, required_access_level="editor")
                await agent_lab_sessions.require_writable_agent_lab_session(parent)
                candidates = [
                    c for c in agent_lab_sessions.stored_candidates(parent) if c.id == request_payload["candidate_id"]
                ]
                if len(candidates) != 1:
                    raise ValueError("Lab candidate removed")
                candidate = candidates[0]
                if candidate.conversation_id != request_payload["conversation_id"]:
                    raise ValueError("Lab candidate conversation changed")
                part = await ConversationService.get_conversation_part(
                    request_payload["summary_id"], conversation_id=parent.id
                )
                if part is None or not isinstance(part.content, str):
                    raise ValueError("Lab prompt is unavailable")
                responses = [
                    r
                    for r in agent_lab_sessions.stored_message_responses(part)
                    if r.candidate_id == candidate.id and r.message_id == request_payload["message_id"]
                ]
                if len(responses) != 1:
                    raise ValueError("Lab response missing")
                response = responses[0]
                if response.observed or job_id != agent_lab_lane_job_id(candidate.conversation_id, response.message_id):
                    raise ValueError("Lab response is not this job's dispatch target")
                attachment_ids = agent_lab_sessions.stored_attachment_ids(part)
                behavior = stored_tool_behavior(part.extra_metadata)
                setup = await _require_dispatched_configuration(
                    parent,
                    candidate,
                    response,
                    prompt=part.content,
                    attachment_ids=attachment_ids,
                    tool_behavior=behavior,
                    dispatch_fingerprint=request_payload["dispatch_fingerprint"],
                )
                runs = await ConversationService.list_runs(
                    candidate.conversation_id, message_id=response.message_id, limit=1
                )
                if runs:
                    if (
                        runs[0].status in {"queued", "running", "waiting_for_user"}
                        and await ConversationService.reap_orphaned_run(runs[0]) is None
                    ):
                        await defer_processing_job(ownership, "Waiting for the accepted Lab run", delay_seconds=2)
                    else:
                        await mark_completed(ownership)
                    return
                if behavior is not None:
                    await validate_saved_tool_mocks(behavior.tool_mocks)
                request = build_stored_dispatch_request(
                    candidate,
                    response,
                    prompt=part.content,
                    attachment_ids=attachment_ids,
                    stream=False,
                )
                with (
                    job_claim_scope(ownership),
                    agent_lab_tool_behavior_scope(behavior),
                    proposed_setup_scope(setup),
                ):
                    work = _lane_work(candidate, request, principal, credentials, setup)
                    await run_with_processing_lease(work, ownership)
                await mark_completed(ownership)
        except ApiError as exc:
            if exc.code in {ERROR_CODE_DUPLICATE_IN_FLIGHT, ERROR_CODE_TURN_IN_FLIGHT}:
                await defer_processing_job(ownership, "Waiting for the candidate conversation", delay_seconds=2)
            else:
                await mark_failed(ownership, f"{exc.code}: {redact_text(exc.message, max_chars=512)}")
        except BatchJobClaimLost:
            return
        except Exception as exc:  # noqa: BLE001 - terminal job boundary persists safe failure.
            get_logger().warning(
                "Agent Lab lane job failed",
                event="agent_lab.lane_job.failed",
                data={"error_type": type(exc).__name__},
                exc_info=True,
            )
            await mark_failed(ownership, redact_text(str(exc), max_chars=512))


async def _require_dispatched_configuration(
    parent: Any,
    candidate: Any,
    response: Any,
    *,
    prompt: str,
    attachment_ids: list[str],
    tool_behavior: Any,
    dispatch_fingerprint: str,
) -> ProposedSetup | None:
    """Refuse a lane whose recorded request, agent or setup changed since dispatch; return the setup it runs with.

    The setup was fingerprinted as the session owner sees the agent.
    """
    if (
        stored_dispatch_fingerprint(
            candidate, response, prompt=prompt, attachment_ids=attachment_ids, tool_behavior=tool_behavior
        )
        != dispatch_fingerprint
    ):
        raise ValueError(
            "Lab configuration changed after dispatch was accepted. Use Retry to run the new configuration."
        )
    current_source = await agent_lab_sessions.dispatched_source_fingerprints(parent, [candidate.agent_id])
    if current_source[candidate.agent_id] != response.source_config_fingerprint:
        raise ValueError(
            "The candidate agent changed after dispatch was accepted. Use Retry to run its current configuration."
        )
    if response.setup is None:
        return None
    await require_unchanged_setup(
        {SETUP_KEY: response.setup.model_dump(mode="json")},
        present(parent.owner_user_id, "an Agent Lab session belongs to its creator"),
    )
    return response.setup.proposed


def _lane_work(
    candidate: Any,
    request: Any,
    principal: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    setup: ProposedSetup | None,
) -> Awaitable[Any]:
    """The lane's turn: its agent's chat, or its sub-agent called directly through its parent, under ``setup``.

    The chat binds ``setup`` itself; a sub-agent turn runs inside the caller's ``proposed_setup_scope``.
    """
    if candidate.kind == "agent":
        return execute_agent_chat(
            evaluation=EvalChatContext(proposed_setup=setup),
            request=request,
            id=candidate.agent_id,
            current_user=principal,
            credentials=credentials,
            allow_root_agent_switch=True,
        )
    if candidate.parent_agent_id is None:
        raise ValueError("Lab sub-agent is missing its parent")
    return start_sub_agent(
        SubAgentCallRequest.model_validate(request.model_dump(exclude_none=True)),
        id=candidate.parent_agent_id,
        subagent_id=candidate.agent_id,
        current_user=principal,
        credentials=credentials,
    )
