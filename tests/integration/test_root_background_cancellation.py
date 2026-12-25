"""Stop on a terminal root fences its owned background subtree and settles its live calls.

Real PostgreSQL, Redis, outbox and cancellation registry. Retained Stop-inventory rows are explicitly legacy
business fixtures; they do not prove current producer admission. Provider SDK substitution applies to live consumers.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
import json
import uuid

from fastapi import HTTPException
from fastapi.responses import JSONResponse
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core import cancellation, conversation_part_store
from agentflow_core.agents import message_queue
from agentflow_core.app.endpoints.cancellation import (
    CancelConversationMessageRequest,
    _cancel_conversation_run,
    cancel_conversation_message,
    cancel_conversation_run,
)
from agentflow_core.app.endpoints.principal_guards import MACHINE_TENANT_ADMIN_SCOPE
from agentflow_core.batch import job_cancellation, job_store
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.cancellation import cancelled_outcome, deregister_call
from agentflow_core.context.call_registration import register_call
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import retained_run_cancellation
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_async_session, set_current_tenant, tenant_context
from agentflow_core.database.conversation_call_store import ConversationCallStore
from agentflow_core.database.job_control import job_identity
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.execution_contract import (
    TERMINAL_OUTCOME_USER_STOPPED,
    RootTurnAuthorityLost,
    build_execution_part_id,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal, DelegatedActor
from agentflow_core.job_admission import JobMetadata
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.principal_ref import parse_canonical_principal_id
from agentflow_core.utils.redis_pool import get_shared_redis
from agentflow_core.workers.batch_worker import BatchJobWorker
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import (
    authenticated_principal_fixture,
    canonical_test_user_id,
    set_full_context_fixture,
)
from tests.fixtures.session_database import clone_migrated_tenant
from tests.integration.conftest import (
    _OWNED_TENANT_PREFIX,
    CompletionIntent,
    _drop_tenant_database,
)
from tests.integration.test_background_completion_coalescing import queue_follow_up

pytestmark = [pytest.mark.integration, pytest.mark.database]

ROOT = "original_root"


async def background_child(
    state: CompletionIntent,
    *,
    parent_call_id: str = ROOT,
    root_call_id: str = ROOT,
    owner: str | None = None,
    status: str = "processing",
    depth: int = 1,
    follow_up_capable: bool = False,
) -> tuple[str, str]:
    """Seed retained pre-protocol job/request business state for actual Stop handling.

    This is not a generated writer or claimed producer proof; modern producer
    admission and terminal seals are covered by the real outbox lifecycle flow.
    Notice-routing scenarios opt into the explicit funding/model projection required
    by today's follow-up consumer; Stop-only legacy rows retain their original metadata.
    """
    call_id = f"stop_child_{uuid.uuid4().hex}"
    job_id = job_identity.sub_agent_async_job_id(state.cid, call_id)
    metadata = JobMetadata(
        operation="sub_agent_async",
        config={
            "agent_id": state.agent_id,
            "conversation_id": state.cid,
            "tool_call_id": call_id,
            "tool_name": state.child_name,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "depth": depth,
            "request_context": RuntimeContext(memory_enabled=True, background_task_id=job_id).to_payload(),
        },
    )
    if follow_up_capable:
        metadata = replace(
            metadata,
            budget_context=tenant_budget_context(state.tenant).model_dump(mode="json", by_alias=True),
            model_policy_overlay=None,
            runtime_scope_snapshot=None,
        )
    await job_store.create_job(job_id, owner or state.owner, [], metadata)
    with bound_scope_partition(state.partition):
        seq = await conversation_part_store.reserve_conversation_part_seq_block(state.cid, block_size=1)
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=build_execution_part_id(state.cid, call_id),
                conversation_id=state.cid,
                part_type="sub_agent_request",
                seq=seq,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                tool_name=state.child_name,
                input_data={"input": "Keep working"},
                status="running",
                started_at=utc_now_aware(),
            )
        )
    if status == "processing":
        assert await job_store.mark_processing(job_id) is not None
    return call_id, job_id


async def root_run(
    state: CompletionIntent, *, status: str, root_call_id: str = ROOT, message_id: str | None = None
) -> str:
    run_id = f"run_{uuid.uuid4().hex}"
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "INSERT INTO conversation_runs "
                "(id, conversation_id, message_id, root_call_id, user_id, status, extra_metadata) "
                "VALUES (:id, :cid, :message_id, :root, :owner, :status, CAST(:meta AS jsonb))"
            ),
            {
                "id": run_id,
                "cid": state.cid,
                "message_id": message_id,
                "root": root_call_id,
                "owner": state.owner,
                "status": status,
                "meta": f'{{"agent_id": "{state.agent_id}", "execution_kind": "foreground"}}',
            },
        )
        await session.commit()
    return run_id


async def statuses(*job_ids: str) -> dict[str, str]:
    async with get_async_session() as session:
        rows = await session.execute(
            sa.text("SELECT id, status FROM batch_jobs WHERE id = ANY(:ids)"), {"ids": list(job_ids)}
        )
    return {row.id: row.status for row in rows}


async def stop_run(state: CompletionIntent, run_id: str) -> dict | JSONResponse:
    set_full_context_fixture(bearer_token=None, tenant_id=state.tenant, user_id=state.owner, agent_id=state.agent_id)
    with bound_scope_partition(state.partition):
        principal = get_auth_principal()
        assert principal is not None
        return await _cancel_conversation_run(run_id, principal, authority="owner")


async def live_call(state: CompletionIntent, call_id: str, *, linger: float = 0.0) -> asyncio.Task[str]:
    """A worker-held background registration (under its job id) that unwinds ``linger`` seconds after its Stop."""
    token = await register_call(call_id, tenant=state.tenant, user_id=state.owner, require_distributed=True)
    assert not token.is_set()

    async def hold() -> str:
        try:
            await token.wait()
            await asyncio.sleep(linger)
            return cancelled_outcome(token)
        finally:
            await deregister_call(call_id)

    return asyncio.create_task(hold())


async def test_real_redis_activity_lease_is_generation_fenced_and_keeps_stop_tombstone(completion_intent):
    """Fails if an expired lease renews, a stale owner erases its replacement, or retirement drops a Stop."""
    redis = await get_shared_redis()
    call_id = f"lease_proof_{uuid.uuid4().hex}"
    active_key = cancellation._active_key(call_id)
    cancel_key = cancellation._cancel_key(call_id)
    owner = {"tenant": completion_intent.tenant, "user_id": completion_intent.owner}
    try:
        lease = cancellation._DISTRIBUTED_ACTIVE_LEASE_SECONDS
        assert await cancellation._write_distributed_active_call(call_id, **owner, generation="old", ttl_seconds=lease)
        assert 0 < await redis.ttl(active_key) <= lease
        assert await cancellation.queue_call_cancellation(call_id, **owner)
        await redis.expire(active_key, 0)
        assert await redis.eval(cancellation._RENEW_ACTIVE_LUA, 1, active_key, "old", lease) == 0
        assert await redis.get(active_key) is None

        assert await cancellation._write_distributed_active_call(
            call_id, **owner, generation="replacement", ttl_seconds=lease
        )
        await cancellation._retire_distributed_active_call(call_id, "old")
        assert await redis.get(active_key) is not None
        assert await redis.eval(cancellation._RENEW_ACTIVE_LUA, 1, active_key, "replacement", lease) == 1
        await cancellation._retire_distributed_active_call(call_id, "replacement")
        assert await redis.get(active_key) is None
        assert await redis.get(cancel_key) is not None
    finally:
        await redis.delete(active_key, cancel_key)


async def cancellation_event(run_id: str) -> str | None:
    async with get_async_session() as session:
        return await session.scalar(
            sa.text("SELECT content FROM conversation_parts WHERE id=:id"), {"id": f"user_cancel_run_{run_id}"}
        )


@pytest.mark.parametrize("root_status", ["completed", "cancelled"])
async def test_terminal_root_stop_fences_owned_subtree_and_leaves_independent_work(
    completion_intent, root_status, monkeypatch
):
    """Fails if Stop misses a nested or queued delivery, touches another root or owner, rewrites the root,
    or confirms a completed root as stopped (the SPA reconciles a completion that won Stop on 409)."""
    state = completion_intent
    run_id = await root_run(state, status=root_status)
    manager_call, manager_job = await background_child(state)
    leaf_call, leaf_job = await background_child(state, parent_call_id=manager_call, depth=2)
    other_root = f"other_root_{uuid.uuid4().hex}"
    _, other_root_job = await background_child(state, parent_call_id=other_root, root_call_id=other_root)
    _, foreign_job = await background_child(
        state,
        owner=canonical_test_user_id(f"foreign_{uuid.uuid4().hex}"),
        parent_call_id=other_root,
        root_call_id=other_root,
    )
    delivery_job = await queue_follow_up(state, state.payload)
    manager_worker = await live_call(state, manager_job, linger=0.3)
    leaf_worker = await live_call(state, leaf_job)
    complete = ExecutionService.complete_execution_part
    settlement_probed = False

    async def inspect_cancellation_settlement(part_id, **kwargs):
        nonlocal settlement_probed
        if part_id == build_execution_part_id(state.cid, manager_call) and not settlement_probed:
            # Enter only through the real pending -> cancelled transaction.
            # Its cleanup capability must not become a general writer grant.
            with pytest.raises(RootTurnAuthorityLost):
                await complete(part_id=build_execution_part_id(state.cid, leaf_call), **kwargs)
            with pytest.raises(RootTurnAuthorityLost):
                await complete(part_id=part_id, **{**kwargs, "status": "completed"})

            async def other_writer() -> None:
                # Another request's session; it runs on its own task as that request would.
                async with get_async_session() as other_session:
                    with pytest.raises(RootTurnAuthorityLost):
                        await complete(part_id=part_id, **{**kwargs, "session": other_session})

            await asyncio.create_task(other_writer())
            settlement_probed = True
        return await complete(part_id=part_id, **kwargs)

    monkeypatch.setattr(ExecutionService, "complete_execution_part", staticmethod(inspect_cancellation_settlement))

    if root_status == "completed":
        response = await stop_run(state, run_id)
        assert isinstance(response, JSONResponse) and response.status_code == 409
        content = json.loads(response.body)
        assert content["detail"] == f"Conversation run '{run_id}' is already completed and cannot be cancelled"
        assert content["code"] == "conflict"
        assert content["message"] == content["detail"]
        assert content["details"] is None
        assert content["request_id"] == response.headers["X-Request-ID"]
        assert content["cancellation_receipt"]["run_id"] == run_id
        assert content["cancellation_receipt"]["status"] == "STOPPED"
        assert content["cancellation_receipt"]["confirmed"] is True
    else:
        assert (await stop_run(state, run_id))["fully_cancelled"] is True
    if root_status == "cancelled":
        assert settlement_probed
    assert await cancellation_event(run_id) is not None
    assert await asyncio.wait_for(manager_worker, 5) == TERMINAL_OUTCOME_USER_STOPPED
    assert await asyncio.wait_for(leaf_worker, 5) == TERMINAL_OUTCOME_USER_STOPPED
    assert await statuses(manager_job, leaf_job, delivery_job, other_root_job, foreign_job, state.source_id) == {
        manager_job: "cancelled",
        leaf_job: "cancelled",
        delivery_job: "cancelled",
        other_root_job: "processing",
        foreign_job: "processing",
        state.source_id: "completed",
    }
    async with get_async_session() as session:
        root = (
            await session.execute(
                sa.text("SELECT status, extra_metadata FROM conversation_runs WHERE id=:id"), {"id": run_id}
            )
        ).one()
        parts = dict(
            (
                await session.execute(
                    sa.text("SELECT id, status FROM conversation_parts WHERE id = ANY(:ids)"),
                    {"ids": [build_execution_part_id(state.cid, call) for call in (manager_call, leaf_call)]},
                )
            ).all()
        )
    assert (root.status, root.extra_metadata["background_cancelled"]) == (root_status, True)
    assert parts == {
        build_execution_part_id(state.cid, manager_call): "cancelled",
        build_execution_part_id(state.cid, leaf_call): "cancelled",
    }

    # A completion that reaches the root after Stop is cancelled, never delivered.
    await job_cancellation.mark_cancelled(delivery_job)
    async with get_async_session() as session:
        await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": delivery_job})
        await session.commit()
    late = await queue_follow_up(state, state.payload)
    # The post-commit dispatch can already fence this late delivery before the simulated crash.
    # Poll the real worker without requiring it to claim work that is already terminal.
    worker = BatchJobWorker(tenant=state.tenant)
    try:
        await worker.poll()
        tasks = tuple(worker._async_job_tasks.values())
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
    finally:
        await worker.shutdown_background_tasks()
    set_current_tenant(state.tenant)
    await drain_background_tasks(timeout=10)
    assert (await statuses(late))[late] == "cancelled"
    assert state.provider_calls == []


async def test_completed_root_with_only_settled_history_conflicts_without_a_stop_notice(completion_intent):
    """A completed root with settled, inactive children keeps its 409 and confirms no outstanding producer,
    without creating a Stop notice or signalling an already settled child again."""
    state = completion_intent
    run_id = await root_run(state, status="completed")
    _, old_job = await background_child(state, status="queued")
    assert await job_cancellation.mark_cancelled(old_job)
    await drain_background_tasks(timeout=10)
    redis = await get_shared_redis()
    prior_cancel_marker = await redis.get(cancellation._cancel_key(old_job))
    response = await stop_run(state, run_id)
    assert isinstance(response, JSONResponse) and response.status_code == 409
    content = json.loads(response.body)
    assert content["detail"] == f"Conversation run '{run_id}' is already completed and cannot be cancelled"
    assert content["cancellation_receipt"]["run_id"] == run_id
    assert content["cancellation_receipt"]["status"] == "STOPPED"
    assert content["cancellation_receipt"]["confirmed"] is True
    assert await cancellation_event(run_id) is None
    assert await redis.get(cancellation._cancel_key(old_job)) == prior_cancel_marker


async def test_retained_stop_retry_keeps_its_original_intent_cutoff(completion_intent, monkeypatch):
    """A linked retry re-signals work settled after its first intent, while older history stays untouched."""
    from agentflow_core.workers import agent_jobs as processor

    state = completion_intent
    run_id = await root_run(state, status="completed")
    _, old_job = await background_child(state, status="queued")
    _, pending_job = await background_child(state, status="queued")
    assert await job_cancellation.mark_cancelled(old_job)
    await drain_background_tasks(timeout=10)
    redis = await get_shared_redis()
    old_marker = await redis.get(cancellation._cancel_key(old_job))
    dispatches = []
    dispatch = processor.process_async_job

    async def unavailable_dispatch(job_id, *, request_payload, tenant_id, user_id):
        if (
            request_payload.get("operation") == "subtree_cancellation"
            and request_payload.get("conversation_id") == state.cid
        ):
            dispatches.append(job_id)
            raise ConnectionError("Owned Stop dispatcher unavailable")
        return await dispatch(job_id, request_payload=request_payload, tenant_id=tenant_id, user_id=user_id)

    # Fault only the dispatch boundary after the actual owner has committed its
    # Stop job/backlink. No synthetic failure status or authority is inserted.
    with monkeypatch.context() as patch:
        for consumer in (message_queue, retained_run_cancellation):
            patch.setattr(consumer, "process_async_job", unavailable_dispatch)
        first = await stop_run(state, run_id)
    assert isinstance(first, JSONResponse) and first.status_code == 409
    first_receipt = json.loads(first.body)["cancellation_receipt"]
    assert first_receipt["status"] == "UNKNOWN" and first_receipt["reason_code"] == "DELIVERY_UNAVAILABLE"
    [first_stop] = dispatches
    assert first_receipt["stop_job_id"] == first_stop
    assert await job_cancellation.mark_cancelled(first_stop)
    assert await job_cancellation.mark_cancelled(pending_job)
    await drain_background_tasks(timeout=10)
    pending_marker = await redis.get(cancellation._cancel_key(pending_job))
    assert pending_marker is None

    with monkeypatch.context() as patch:
        for consumer in (message_queue, retained_run_cancellation):
            patch.setattr(consumer, "process_async_job", unavailable_dispatch)
        second = await stop_run(state, run_id)
    assert isinstance(second, JSONResponse) and second.status_code == 409
    receipt = json.loads(second.body)["cancellation_receipt"]
    assert receipt["status"] == "UNKNOWN" and receipt["reason_code"] == "DELIVERY_UNAVAILABLE"
    retry_stop = receipt["stop_job_id"]
    assert dispatches == [first_stop, retry_stop] and retry_stop != first_stop
    original = await job_store.get_status(first_stop)
    retry = await job_store.get_status(retry_stop)
    pending = await job_store.get_status(pending_job)
    assert original is not None and retry is not None and pending is not None
    assert original["status"] == "cancelled" and retry["status"] == "queued"
    assert retry["metadata"]["retry_of_job_id"] == first_stop
    assert original["created_at"] <= pending["completed_at"] < retry["created_at"]
    saved = await ConversationService.get_run(run_id)
    assert saved is not None
    assert saved.metadata["retained_stop"]["started_at"] == original["created_at"].isoformat()
    # The current intent owns its saved cutoff; deleting an obsolete ancestor
    # cannot strand the real queued retry or force a replacement timestamp.
    assert await job_store.delete_job(first_stop)
    assert await job_store.get_status(first_stop) is None
    resumed = await stop_run(state, run_id)
    assert isinstance(resumed, JSONResponse) and resumed.status_code == 409
    resumed_receipt = json.loads(resumed.body)["cancellation_receipt"]
    assert resumed_receipt["stop_job_id"] == retry_stop
    assert resumed_receipt["status"] == "STOPPED" and resumed_receipt["confirmed"] is True
    assert await statuses(retry_stop) == {retry_stop: "completed"}
    saved = await ConversationService.get_run(run_id)
    assert saved is not None
    assert saved.metadata["retained_stop"]["started_at"] == original["created_at"].isoformat()
    assert await redis.get(cancellation._cancel_key(old_job)) == old_marker
    pending_marker = await redis.get(cancellation._cancel_key(pending_job))
    assert pending_marker is not None
    assert json.loads(pending_marker) == {
        "generation": None,
        "tenant": state.tenant,
        "user_id": state.owner,
        "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
    }


# --- Tenant-admin Stop: an admin stops another user's run in its own tenant and partition ---


def delegated_admin(tenant: str) -> AuthenticatedPrincipal:
    """The principal a Core API delegated M2M token presents for a tenant admin (actor = the admin)."""
    admin = parse_canonical_principal_id(canonical_test_user_id(f"auth0|tenant_admin_{uuid.uuid4().hex}"))
    return authenticated_principal_fixture(
        identity=admin,
        credential_identity=parse_canonical_principal_id(canonical_test_user_id("svc|core-api")),
        delegated_actor=DelegatedActor(identity=admin),
        tenant_name=tenant,
        token_scopes=(MACHINE_TENANT_ADMIN_SCOPE, "agentflow:delegate"),
    )


def tenant_member(tenant: str) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"auth0|member_{uuid.uuid4().hex}"), tenant_name=tenant
    )


def act_as(state: CompletionIntent, principal: AuthenticatedPrincipal) -> AuthenticatedPrincipal:
    set_full_context_fixture(
        bearer_token=None,
        tenant_id=principal.tenant_name,
        user_id=principal.user_id,
        agent_id=state.agent_id,
        auth_principal=principal,
    )
    return principal


async def cancellation_event_metadata(run_id: str) -> dict | None:
    async with get_async_session() as session:
        return await session.scalar(
            sa.text("SELECT extra_metadata FROM conversation_parts WHERE id=:id"), {"id": f"user_cancel_run_{run_id}"}
        )


async def stop_message_as(
    state: CompletionIntent, principal: AuthenticatedPrincipal, message_id: str, *, partition: str | None
) -> dict:
    act_as(state, principal)
    with bound_scope_partition(partition):
        return await cancel_conversation_message(
            CancelConversationMessageRequest(conversation_id=state.cid, message_id=message_id), current_user=principal
        )


async def stop_run_as(
    state: CompletionIntent, principal: AuthenticatedPrincipal, run_id: str, *, partition: str | None
) -> dict:
    act_as(state, principal)
    with bound_scope_partition(partition):
        return await cancel_conversation_run(run_id=run_id, current_user=principal)


async def refused(call) -> HTTPException:
    with pytest.raises(HTTPException) as refusal:
        await call
    return refusal.value


@pytest_asyncio.fixture
async def foreign_tenant() -> AsyncIterator[str]:
    """A second migrated tenant database, left unbound so the test chooses when to act in it."""
    tenant = f"{_OWNED_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await clone_migrated_tenant(tenant)
    try:
        yield tenant
    finally:
        await _drop_tenant_database(provisioner, tenant)


async def test_tenant_admin_stops_another_users_run_and_its_background_subtree(completion_intent):
    """Fails if a tenant admin cannot Stop another user's run and its background descendants through the
    grant-free message route, if Stop reaches another owner's work, or if the audit omits the admin."""
    state = completion_intent
    message_id = f"msg_{uuid.uuid4().hex}"
    run_id = await root_run(state, status="cancelled", message_id=message_id)
    manager_call, manager_job = await background_child(state)
    leaf_call, leaf_job = await background_child(state, parent_call_id=manager_call, depth=2)
    foreign_root = f"foreign_root_{uuid.uuid4().hex}"
    _, foreign_job = await background_child(
        state,
        owner=canonical_test_user_id(f"foreign_{uuid.uuid4().hex}"),
        parent_call_id=foreign_root,
        root_call_id=foreign_root,
    )
    manager_worker = await live_call(state, manager_job)
    leaf_worker = await live_call(state, leaf_job)
    admin = delegated_admin(state.tenant)
    assert admin.principal_kind == "human" and admin.user_id != state.owner

    response = await stop_message_as(state, admin, message_id, partition=state.partition)

    assert (response["run_id"], response["fully_cancelled"], response["authority"]) == (run_id, True, "tenant_admin")
    assert await asyncio.wait_for(manager_worker, 5) == TERMINAL_OUTCOME_USER_STOPPED
    assert await asyncio.wait_for(leaf_worker, 5) == TERMINAL_OUTCOME_USER_STOPPED
    assert await statuses(manager_job, leaf_job, foreign_job) == {
        manager_job: "cancelled",
        leaf_job: "cancelled",
        foreign_job: "processing",
    }
    async with get_async_session() as session:
        parts = dict(
            (
                await session.execute(
                    sa.text("SELECT id, status FROM conversation_parts WHERE id = ANY(:ids)"),
                    {"ids": [build_execution_part_id(state.cid, call) for call in (manager_call, leaf_call)]},
                )
            ).all()
        )
    assert set(parts.values()) == {"cancelled"}
    audit = await cancellation_event_metadata(run_id)
    assert audit is not None
    assert (audit["triggered_by_user_id"], audit["authority"]) == (admin.user_id, "tenant_admin")
    assert audit["trigger_display"] == "A tenant admin cancelled conversation run"
    await drain_background_tasks(timeout=10)


async def test_only_a_tenant_admin_may_stop_another_users_live_run(completion_intent):
    """Fails if a non-admin without a grant is not refused 404, a non-owner editor is not refused 403, either
    refusal signals the owner's live root, or the admin's Stop does not reach the owner's registered root."""
    state = completion_intent
    message_id = f"msg_{uuid.uuid4().hex}"
    root_call_id = f"admin_live_root_{uuid.uuid4().hex}"
    run_id = await root_run(state, status="running", root_call_id=root_call_id, message_id=message_id)
    token = await register_call(root_call_id, tenant=state.tenant, user_id=state.owner, require_distributed=True)
    try:
        stranger = tenant_member(state.tenant)
        assert (
            await refused(stop_message_as(state, stranger, message_id, partition=state.partition))
        ).status_code == 404
        assert (await refused(stop_run_as(state, stranger, run_id, partition=state.partition))).status_code == 404

        editor = tenant_member(state.tenant)
        await ConversationService.upsert_grant(
            conversation_id=state.cid, grantee_type="user", grantee_id=editor.user_id, access_level="editor"
        )
        not_owner = await refused(stop_message_as(state, editor, message_id, partition=state.partition))
        assert (not_owner.status_code, not_owner.detail) == (403, "Not authorized to cancel this conversation run")
        assert not token.is_set()

        admin = delegated_admin(state.tenant)
        response = await stop_run_as(state, admin, run_id, partition=state.partition)

        assert (response["status"], response["authority"]) == ("cancellation_requested", "tenant_admin")
        assert token.is_set()
        assert cancelled_outcome(token) == TERMINAL_OUTCOME_USER_STOPPED
    finally:
        await deregister_call(root_call_id)
    await drain_background_tasks(timeout=10)


async def test_tenant_admin_stop_is_refused_outside_its_partition_and_tenant(completion_intent, foreign_tenant):
    """Fails if a tenant admin reaches a run from another runtime partition (selected or unpartitioned)
    or from another tenant, or if any refused attempt signals the owner's live root."""
    state = completion_intent
    message_id = f"msg_{uuid.uuid4().hex}"
    root_call_id = f"admin_scoped_root_{uuid.uuid4().hex}"
    run_id = await root_run(state, status="running", root_call_id=root_call_id, message_id=message_id)
    token = await register_call(root_call_id, tenant=state.tenant, user_id=state.owner, require_distributed=True)
    try:
        admin = delegated_admin(state.tenant)
        for partition in (f"test:other:{uuid.uuid4().hex}", None):
            assert (await refused(stop_message_as(state, admin, message_id, partition=partition))).status_code == 404
            assert (await refused(stop_run_as(state, admin, run_id, partition=partition))).status_code == 404

        foreign_admin = delegated_admin(foreign_tenant)
        async with tenant_context(foreign_tenant):
            assert (
                await refused(stop_message_as(state, foreign_admin, message_id, partition=state.partition))
            ).status_code == 404
            assert (
                await refused(stop_run_as(state, foreign_admin, run_id, partition=state.partition))
            ).status_code == 404
        assert not token.is_set()
    finally:
        await deregister_call(root_call_id)


async def test_cancel_all_resolves_a_batch_without_selecting_a_reused_child_handle(processing_tenant):
    from uuid import uuid4

    from sqlalchemy import event, text

    from agentflow_core.database.connection import get_async_session, get_database

    db = await get_database()
    left, right = uuid4().hex, uuid4().hex
    async with get_async_session() as session, session.begin():
        await session.execute(
            text("INSERT INTO conversations (id,origin_type) VALUES (:a,'user_chat'),(:b,'user_chat')"),
            {"a": left, "b": right},
        )
        await session.execute(
            text("""
            INSERT INTO conversation_parts (id,conversation_id,seq,part_type,call_id,root_call_id)
            SELECT :left || n, :left, n,'tool_request','child-' || n,'root-a' FROM generate_series(1,40) n
            UNION ALL SELECT :right, :right, 1,'tool_request','child-1','root-b'
            """),
            {"left": left, "right": right},
        )
        engine = session.bind.sync_engine

    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert await ConversationCallStore(db).get_cancelled_call_roots(["child-1"]) == {}
        expected = {f"child-{i}": (left, "root-a") for i in range(2, 41)}
        assert (
            await ConversationCallStore(db).get_cancelled_call_roots(["child-1", *expected, "background-job"])
            == expected
        )
        assert len(statements) == 2
        assert all("output_data" not in statement for statement in statements)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
