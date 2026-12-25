"""Durable native decisions use the existing batch claims, items and cancellation registry."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import hashlib
import json
from time import perf_counter
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa

from agentflow_core import cancellation
from agentflow_core.batch import job_cancellation, job_store as store
from agentflow_core.budget import budget_context_scope
from agentflow_core.cancellation import deregister_call
from agentflow_core.context.call_registration import register_call
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database.admission_retry import interactive_admission_retry
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.decisions.models import (
    DecisionProgress,
    DecisionRequest,
    DecisionResponse,
    DecisionResult,
    DecisionRetry,
    DecisionSubmission,
)
from agentflow_core.decisions.service import (
    DecisionNotDispatched,
    PreparedDecision,
    evaluate_decision_item,
    prepare_decision,
)
from agentflow_core.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot, require_runtime_scope_snapshot
from agentflow_core.execution.scoped_runtime import capture_runtime_model_policy_overlay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import RunBudget
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.encryption import get_encryption_service
from agentflow_core.utils.principal_ref import PrincipalRef

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

_PAGE_SIZE = 40

DecisionStarter = Callable[[str, dict, AuthenticatedPrincipal], None]


class DecisionConflict(ValueError):
    """A logical operation identity cannot be reused for different input or funding."""


async def _owned_job(job_id: str, principal: AuthenticatedPrincipal, *, session: AsyncSession | None = None):
    return _validate_owner(await store.get_status(job_id, session=session), principal)


def _validate_owner(job: dict | None, principal: AuthenticatedPrincipal):
    if job is None or job["created_by_user_id"] != principal.user_id:
        raise LookupError("Decision operation not found")
    metadata = parse_metadata_dict(job["metadata"])
    if metadata is None:
        raise ValueError("Decision job metadata is malformed")
    saved_scope = require_runtime_scope_snapshot(metadata, owner="decision operation")
    active_scope = RuntimeScopeSnapshot.capture(principal)
    if (
        metadata.get("operation") != "decision"
        or saved_scope is None
        or active_scope is None
        or (
            saved_scope.runtime_provider != active_scope.runtime_provider
            or saved_scope.runtime_scope_path != active_scope.runtime_scope_path
        )
    ):
        raise LookupError("Decision operation not found in this runtime scope")
    return job, metadata


async def decision_status(job_id: str, principal: AuthenticatedPrincipal) -> DecisionResponse:
    async with session_scope(await get_database(), None) as session:
        job, metadata = await _owned_job(job_id, principal, session=session)
        records = await store.get_results(job_id, limit=1000, session=session)
    config = metadata["config"]["request"]
    results = []
    item_progress = []
    counts = dict.fromkeys(
        ("pending", "processing", "succeeded", "refused", "failed", "submission_unknown", "cancelled"), 0
    )
    for record in records:
        status = record["status"]
        if record["result"] is not None:
            result = DecisionResult.model_validate(record["result"])
            results.append(result)
            counts[result.status] += 1
            status = result.status
        elif record["status"] in {"failed", "cancelled"}:
            results.append(DecisionResult(id=record["input"]["id"], status=record["status"], error=record["error"]))
            counts[record["status"]] += 1
        else:
            counts[record["status"]] += 1
        item_progress.append({"id": record["input"]["id"], "status": status})
    return DecisionResponse(
        id=job_id,
        status=job["status"],
        model=config["model"],
        questions=config["questions"],
        results=results,
        progress=DecisionProgress(total=len(records), items=item_progress, **counts),
        error=job.get("error"),
    )


def decision_job_id(request_id: str, principal: AuthenticatedPrincipal) -> str:
    return str(uuid5(NAMESPACE_URL, f"decision:{principal.tenant_name}:{principal.user_id}:{request_id}"))


async def cancel_decision_request(request_id: str, principal: AuthenticatedPrincipal) -> DecisionResponse:
    """Atomically retain Stop even when it wins the race with the original submission."""

    job_id = decision_job_id(request_id, principal)
    existing = await store.get_status(job_id)
    if existing is not None:
        _validate_owner(existing, principal)
        if existing["status"] not in {"queued", "processing"}:
            return await decision_status(job_id, principal)
        await job_cancellation.mark_cancelled(job_id, "Decision operation cancelled by its owner")
    else:
        metadata = store.JobMetadata(
            operation="decision",
            config={"input_digest": None, "request": {"model": None, "questions": {}}},
            budget_context=principal.runtime_budget_context.model_dump(mode="json", by_alias=True)
            if principal.runtime_budget_context is not None
            else None,
            model_policy_overlay=capture_runtime_model_policy_overlay(principal),
            runtime_scope_snapshot=RuntimeScopeSnapshot.capture(principal),
        )
        # Boundary: the suppressed job commits before the cancellation below is broadcast.
        async with write_scope(await get_database(), None) as session:
            await store.create_job_in_session(
                session, job_id=job_id, user_id=principal.user_id, items=[], metadata=metadata
            )
            await job_cancellation.mark_cancelled_in_session(
                session, job_id, "Decision request suppressed before submission"
            )
    await cancellation.cancel_call(f"batch_{job_id}", tenant=principal.tenant_name, user_id=principal.user_id)
    return await decision_status(job_id, principal)


@interactive_admission_retry("decision")
async def submit_decisions(
    submission: DecisionSubmission,
    principal: AuthenticatedPrincipal,
    *,
    start_queued: DecisionStarter | None = None,
    request_started_at: float | None = None,
    usage_context: LLMUsageContext | None = None,
    cancellation_token: asyncio.Event | None = None,
) -> DecisionResponse:
    """Both blocking and queued calls address the same immutable, owner-bound operation."""
    if principal.runtime_budget_context is None:
        raise ValueError("A trusted budget context is required for decisions")
    job_id = decision_job_id(submission.request_id, principal)
    digest_payload = submission.model_dump(mode="json", exclude={"blocking", "request_id", "callback"})
    if submission.callback is not None:
        digest_payload["callback"] = {
            "url": submission.callback.url,
            "secret_digest": hashlib.sha256(submission.callback.secret.get_secret_value().encode()).hexdigest(),
        }
    digest_json = (
        submission.model_dump_json(exclude={"blocking", "request_id", "callback"})
        if submission.callback is None
        else json.dumps(digest_payload, sort_keys=True, separators=(",", ":"))
    )
    digest = hashlib.sha256(digest_json.encode()).hexdigest()
    started = perf_counter()
    existing = await store.get_status(job_id)
    loaded = perf_counter()
    ownership = None
    initial_page = None
    if existing is None:
        prepared = await prepare_decision(submission, principal.tenant_name)
        prepared_at = perf_counter()
        request = DecisionRequest.model_validate(
            submission.model_dump(exclude={"blocking", "request_id", "callback"})
        ).model_copy(update={"model": prepared.model})
        context = (
            usage_context
            if usage_context is not None
            else LLMUsageContext(budget_context=principal.runtime_budget_context)
        )
        config = {
            "input_digest": digest,
            "conversation_id": context.conversation_id,
            "tool_call_id": f"batch_{job_id}",
            "parent_call_id": context.call_id,
            "root_call_id": context.root_call_id,
            "agent_id": context.agent_id,
            "request": request.model_dump(mode="json", exclude={"items"}),
            "usage_context": {
                name: getattr(context, name)
                for name in ("agent_id", "agent_name", "conversation_id", "call_id", "parent_call_id", "root_call_id")
            },
            "run_budget": principal.runtime_run_budget.model_dump(mode="json")
            if principal.runtime_run_budget is not None
            else None,
            "identity": principal.identity.model_dump(mode="json", exclude={"user_id"}),
        }
        if submission.callback is not None:
            config["completion_callback"] = {
                "url": submission.callback.url,
                "request_id": submission.request_id,
                "secret_enc": get_encryption_service().encrypt(
                    submission.callback.secret.get_secret_value(), associated_data=job_id.encode()
                ),
            }
        metadata = store.JobMetadata(
            operation="decision",
            config=config,
            budget_context=principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
            model_policy_overlay=capture_runtime_model_policy_overlay(principal),
            runtime_scope_snapshot=RuntimeScopeSnapshot.capture(principal),
        )
        acquiring = perf_counter()
        async with write_scope(await get_database(), None) as session:
            admitted = perf_counter()
            await session.connection()
            connected = perf_counter()
            collision = await store.create_job_in_session(
                session,
                job_id=job_id,
                user_id=principal.user_id,
                items=[item.model_dump(mode="json") for item in submission.items],
                metadata=metadata,
            )
            # Validate the persisted operation even when another submit or cancellation won.
            job, metadata = await _owned_job(job_id, principal, session=session)
            inserted = perf_counter()
            if collision is None and submission.blocking:
                # Publish the new job already owned. A poller must not steal it
                # between the insert commit and the inline worker's checkout.
                ownership = await store.claim_job_in_session(session, job_id)
                if ownership is None:
                    raise RuntimeError("Fresh decision job could not be claimed")
                if len(request.items) <= _PAGE_SIZE:
                    initial_page = (request, prepared)
            claimed = perf_counter()
        logger.info(
            "Decision submission prepared",
            event="decision.prepared",
            data={
                "run_id": job_id,
                "inline_claim": ownership is not None,
                "request_to_lookup_ms": round((started - request_started_at) * 1000)
                if request_started_at is not None
                else None,
                "lookup_ms": round((loaded - started) * 1000),
                "prepare_ms": round((prepared_at - loaded) * 1000),
                "metadata_ms": round((acquiring - prepared_at) * 1000),
                "session_ms": round((admitted - acquiring) * 1000),
                "checkout_ms": round((connected - admitted) * 1000),
                "insert_verify_ms": round((inserted - connected) * 1000),
                "claim_ms": round((claimed - inserted) * 1000),
                "commit_ms": round((perf_counter() - claimed) * 1000),
            },
        )
    else:
        job, metadata = _validate_owner(existing, principal)
    if metadata["config"]["input_digest"] is None and job["status"] == "cancelled":
        return await decision_status(job_id, principal)
    if metadata["config"]["input_digest"] != digest or metadata[
        "budget_context"
    ] != principal.runtime_budget_context.model_dump(mode="json", by_alias=True):
        raise DecisionConflict("request_id already identifies different decision input or funding")
    if not submission.blocking:
        response = await decision_status(job_id, principal)
        if (
            start_queued is not None
            and existing is None
            and submission.callback is not None
            and response.status == "queued"
        ):
            start_queued(job_id, _decision_payload(metadata), principal)
        return response

    await process_decision_job(
        job_id,
        _decision_payload(metadata),
        principal.tenant_name,
        principal.user_id,
        cancellation_token=cancellation_token,
        initial_page=initial_page,
        ownership=ownership,
    )
    # Another worker may have won the same claim. Wait for its outcome, never start another operation.
    async with asyncio.timeout(300):
        while True:
            response = await decision_status(job_id, principal)
            if response.status not in {"queued", "processing"}:
                return response
            if cancellation_token is not None and cancellation_token.is_set():
                await job_cancellation.mark_cancelled(job_id)
            await asyncio.sleep(0.2)


def _decision_payload(metadata: dict) -> dict:
    return metadata["config"] | {
        key: metadata[key] for key in ("budget_context", "model_policy_overlay", "runtime_scope_snapshot")
    }


async def _claim_items(
    ownership: store.BatchJobOwnership, indexes: list[int], *, session: AsyncSession | None = None
) -> set[int]:
    """Mark pending items processing under the job's claim. The worker loop passes no session, so each claim
    commits before its item reaches the provider."""
    async with write_scope(await get_database(), session) as scoped:
        await store.lock_processing_claim_in_session(scoped, ownership)
        rows = await scoped.execute(
            sa.text(
                "UPDATE batch_job_items SET status='processing' WHERE job_id=:job AND item_index=ANY(:indexes) "
                "AND status='pending' RETURNING item_index"
            ),
            {"job": ownership.job_id, "indexes": indexes},
        )
        return set(rows.scalars().all())


@interactive_admission_retry("decision")
async def process_decision_job(
    job_id: str,
    request_payload: dict,
    tenant_id: str,
    user_id: str | None,
    *,
    cancellation_token: asyncio.Event | None = None,
    initial_page: tuple[DecisionRequest, PreparedDecision] | None = None,
    ownership: store.BatchJobOwnership | None = None,
) -> None:
    """A reclaimed processing item is uncertain and is never sent to the provider twice."""
    async with tenant_context(tenant_id):
        if ownership is None:
            ownership = await store.mark_processing(job_id)
            if ownership is None:
                return
        elif ownership.job_id != job_id:
            raise ValueError("Decision claim does not belong to this job")
        processing_started = perf_counter()
        call_id = f"batch_{job_id}"
        token = None
        registered = False
        try:
            budget = require_runtime_budget_context(request_payload, owner="decision job")
            scope = require_runtime_scope_snapshot(request_payload, owner="decision job")
            overlay = require_runtime_model_policy_overlay(request_payload, owner="decision job")
            identity = PrincipalRef.model_validate(request_payload["identity"])
            if identity.user_id != user_id:
                raise ValueError("Queued decision owner differs from its captured identity")
            principal = AuthenticatedPrincipal(
                identity=identity,
                tenant_name=tenant_id,
                token_use="internal_proxy",
                token_scopes=("agentflow:background_async",),
                runtime_budget_context=budget,
                **(scope.principal_updates() if scope is not None else {}),
            )
            if request_payload["run_budget"] is not None:
                principal = principal.model_copy(
                    update={"runtime_run_budget": RunBudget.model_validate(request_payload["run_budget"])}
                )
            token = current_auth_principal.set(principal)
            registered_token = await register_call(call_id, tenant=tenant_id, user_id=user_id, require_distributed=True)
            registered = True

            async def run():
                with budget_context_scope(budget), runtime_model_policy_overlay_scope(overlay, principal=principal):
                    while True:
                        if registered_token.is_set() or (
                            cancellation_token is not None and cancellation_token.is_set()
                        ):
                            await job_cancellation.mark_cancelled(job_id)
                            return
                        # Only the first owner of a newly inserted, single-page request has
                        # the exact inputs and policy already in hand. Recovery reads durable state.
                        if initial_page is not None and ownership.generation == 1:
                            request, prepared = initial_page
                            indexes = list(range(len(request.items)))
                            last_page = True
                        else:
                            pending = await store.get_pending_items(job_id, limit=_PAGE_SIZE)
                            if not pending:
                                break
                            request = DecisionRequest.model_validate(
                                request_payload["request"] | {"items": [item.data for item in pending]}
                            )
                            prepared = await prepare_decision(request, tenant_id)
                            indexes = [item.index for item in pending]
                            last_page = len(pending) < _PAGE_SIZE
                        semaphore = asyncio.Semaphore(request.max_concurrent)
                        context = LLMUsageContext(**request_payload["usage_context"], budget_context=budget)

                        async def evaluate(
                            index, item, request=request, prepared=prepared, semaphore=semaphore, context=context
                        ):
                            async with semaphore:
                                if registered_token.is_set() or (
                                    cancellation_token is not None and cancellation_token.is_set()
                                ):
                                    return
                                claiming = perf_counter()
                                claimed = await _claim_items(ownership, [index])
                                if index == 0:
                                    logger.info(
                                        "First decision item claim finished",
                                        event="decision.item_claim",
                                        data={
                                            "run_id": job_id,
                                            "setup_ms": round((claiming - processing_started) * 1000),
                                            "item_claim_ms": round((perf_counter() - claiming) * 1000),
                                            "acquired": index in claimed,
                                        },
                                    )
                                result = DecisionResult(
                                    id=item.id,
                                    status="submission_unknown",
                                    model=prepared.model,
                                    error="Previous dispatch may have occurred; automatic resubmission is refused",
                                )
                                if index in claimed:
                                    try:
                                        result = await evaluate_decision_item(
                                            item=item,
                                            request=request,
                                            prepared=prepared,
                                            tenant_id=tenant_id,
                                            usage_context=context,
                                            usage_event_key=f"decision:{job_id}:{index}",
                                        )
                                    except Exception as exc:  # noqa: BLE001 - Per-item execution boundary preserves failures.
                                        logger.warning(
                                            "Decision item failed", event="decisions.item_failed", exc_info=True
                                        )
                                        result = DecisionResult(
                                            id=item.id,
                                            status="failed",
                                            model=prepared.model,
                                            error=redact_text(str(exc), max_chars=400),
                                            retryable=isinstance(exc, DecisionNotDispatched),
                                        )
                                await store.save_results(
                                    ownership,
                                    [
                                        {
                                            "index": index,
                                            "success": True,
                                            "result": result.model_dump(mode="json"),
                                            "error": None,
                                        }
                                    ],
                                    recount_progress=len(request.items) == 1,
                                )

                        await asyncio.gather(
                            *(evaluate(index, item) for index, item in zip(indexes, request.items, strict=True))
                        )
                        if len(indexes) > 1:
                            await store.refresh_progress(ownership)
                        if last_page:
                            break
                    if registered_token.is_set() or (cancellation_token is not None and cancellation_token.is_set()):
                        await job_cancellation.mark_cancelled(job_id)
                    else:
                        await store.mark_completed(ownership)

            await store.run_with_processing_lease(run(), ownership)
        except store.BatchJobClaimLost:
            return
        except Exception as exc:
            await store.mark_failed(ownership, redact_text(str(exc), max_chars=400))
            raise
        finally:
            if token is not None:
                current_auth_principal.reset(token)
            if registered:
                await deregister_call(call_id)


async def retry_decisions(
    job_id: str, retry: DecisionRetry, principal: AuthenticatedPrincipal, *, start_queued: DecisionStarter | None = None
) -> DecisionResponse:
    """Only a provider-declined, explicitly retryable item can be submitted as a new operation."""
    _, metadata = await _owned_job(job_id, principal)
    records = await store.get_results(job_id, limit=1000)
    selected = set(retry.item_ids)
    if len(selected) != len(retry.item_ids):
        raise ValueError("Retry item IDs must be unique")
    items = []
    for record in records:
        if record["input"]["id"] in selected:
            result = DecisionResult.model_validate(record["result"]) if record["result"] is not None else None
            if result is None or not result.retryable or result.status != "failed":
                raise DecisionConflict(
                    "Only explicitly retryable failed items may be retried; uncertain or charged items cannot be resent"
                )
            items.append(record["input"])
    if len(items) != len(selected):
        raise ValueError("Retry contains unknown item IDs")
    return await submit_decisions(
        DecisionSubmission.model_validate(
            metadata["config"]["request"]
            | {
                "request_id": retry.request_id,
                "items": items,
                "blocking": retry.blocking,
                "callback": retry.callback,
            }
        ),
        principal,
        start_queued=start_queued,
    )
