"""Explicit client-correlation admission fences, separate from server execution handles."""

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.batch.subtree_cancellation import (
    AdmissionCancellationSource,
    RetainedRootStop,
    RootCancellationScope,
    enqueue_retained_root_stops_in_session,
    read_subtree_cancellation_results,
)
from agentflow_core.cancellation import OperationCancelled, deliver_call_cancellation, wait_for_call_inactive
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.context.tool_context import get_auth_principal, get_tenant_id, get_user_id
from agentflow_core.database.connection import tenant_write_scope
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.job_control.job_identity import SUBTREE_CANCELLATION_OPERATION
from agentflow_core.database.migration_models import (
    BatchJob,
    ClientRequestCancellationFence,
    ClientRequestExecutionAdmission,
    Conversation,
)
from agentflow_core.database.response_write_fences import revoke_run_writers_in_session
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition, verified_scope_path
from agentflow_core.execution_contract import TERMINAL_OUTCOME_USER_STOPPED
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.models.client_request_cancellation import (
    ClientRequestCancellationReceipt,
    PreparedClientRequestScope,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.utils.principal_ref import PrincipalRef, parse_canonical_principal_id

logger = get_logger()
_STOP_PAGE_SIZE = 32


class ClientRequestSuppressed(OperationCancelled):
    """A durable Stop already forbids admitting another root in this explicit scope."""


@dataclass(frozen=True)
class ClientRequestScope:
    tenant_id: str
    user_id: str
    scope_partition_key: str | None
    client_call_id: str
    authorization_scope_path: tuple[ScopeRef, ...]

    def __post_init__(self) -> None:
        if len(self.authorization_scope_path) > 32 or any(
            not value or value != value.strip()
            for ref in self.authorization_scope_path
            for value in (ref.provider, ref.scope_type, ref.scope_id)
        ):
            raise ValueError("Client-request authorization requires an exact bounded scope path")
        if self.authorization_scope_path and len({ref.provider for ref in self.authorization_scope_path}) != 1:
            raise ValueError("Client-request authorization path must use one provider")
        if self.scope_partition_key is not None and self.scope_partition_key != self.authorization_scope_key:
            raise ValueError("Client-request physical partition does not match its verified authorization path")

    @property
    def authorization_scope_key(self) -> str:
        return canonical_scope_partition(
            self.tenant_id,
            [
                {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id}
                for ref in self.authorization_scope_path
            ],
        )

    @property
    def fence_id(self) -> str:
        payload = [
            "durable_v1",
            self.tenant_id,
            self.user_id,
            self.scope_partition_key,
            self.authorization_scope_key,
            self.client_call_id,
        ]
        return hashlib.sha256(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class ClientRequestAdmission:
    """The real producer's private cleanup reference, not an externally writable receipt."""

    id: UUID
    scope: ClientRequestScope
    conversation_id: str
    root_call_id: str
    agent_id: str


def current_client_request_scope(client_call_id: str) -> ClientRequestScope:
    tenant_id, user_id = get_tenant_id(), get_user_id()
    principal = get_auth_principal()
    if (
        not tenant_id
        or not user_id
        or principal is None
        or principal.user_id != user_id
        or principal.tenant_name != tenant_id
    ):
        raise PermissionError("Client-request cancellation requires an authenticated tenant and actor")
    if (
        not isinstance(client_call_id, str)
        or not client_call_id
        or client_call_id != client_call_id.strip()
        or len(client_call_id) > 255
    ):
        raise ValueError("client_call_id must be an exact identifier of at most 255 characters")
    return ClientRequestScope(
        tenant_id, user_id, current_runtime_scope_partition(), client_call_id, verified_scope_path(principal)
    )


async def _lock_fence(session: AsyncSession, scope: ClientRequestScope) -> ClientRequestCancellationFence:
    await session.execute(
        insert(ClientRequestCancellationFence)
        .values(
            id=scope.fence_id,
            user_id=scope.user_id,
            scope_partition_key=scope.scope_partition_key,
            client_call_id=scope.client_call_id,
            authorization_scope_key=scope.authorization_scope_key,
            authorization_scope_path=[ref.model_dump(mode="json") for ref in scope.authorization_scope_path],
        )
        .on_conflict_do_nothing(index_elements=[ClientRequestCancellationFence.id])
    )
    return await _lock_existing_fence(session, scope)


async def _lock_existing_fence(session: AsyncSession, scope: ClientRequestScope) -> ClientRequestCancellationFence:
    fence = await session.scalar(
        sa.select(ClientRequestCancellationFence)
        .where(
            ClientRequestCancellationFence.id == scope.fence_id,
            ClientRequestCancellationFence.user_id == scope.user_id,
            ClientRequestCancellationFence.scope_partition_key.is_not_distinct_from(scope.scope_partition_key),
            ClientRequestCancellationFence.client_call_id == scope.client_call_id,
            ClientRequestCancellationFence.authorization_scope_key == scope.authorization_scope_key,
            ClientRequestCancellationFence.authorization_scope_path
            == [ref.model_dump(mode="json") for ref in scope.authorization_scope_path],
        )
        .with_for_update()
    )
    if fence is None:
        raise ValueError("Client-request fence does not match its exact scope")
    return fence


async def admit_client_request_root(
    *,
    client_call_id: str,
    scope_id: str,
    conversation_id: str,
    root_call_id: str,
    agent_id: str,
    session: AsyncSession | None = None,
) -> ClientRequestAdmission:
    """Register the actual authorized server root before its producer does executable work.

    The HTTP caller's correlation is never used as a cancellation handle.
    The route supplies its freshly generated root and registers cleanup on the
    actual execution owner, including detached streaming/non-stream consumers.
    """
    scope = current_client_request_scope(client_call_id)
    if scope.fence_id != scope_id:
        raise PermissionError("Prepared client-request scope no longer matches the authenticated execution identity")
    for value in (conversation_id, root_call_id, agent_id):
        if not isinstance(value, str) or not value or value != value.strip() or len(value) > 255:
            raise ValueError("Client-request admission requires exact server execution coordinates")
    async with tenant_write_scope(session) as write_session:
        # Request admission already serializes its conversation. Acquire that
        # same row before the fence. Stop commits/releases the fence before
        # ever awaiting cancellation or taking conversation/job locks.
        conversation = await write_session.scalar(
            sa.select(Conversation.id)
            .where(
                Conversation.id == conversation_id,
                Conversation.agent_id == agent_id,
                Conversation.scope_partition_key.is_not_distinct_from(scope.scope_partition_key),
                sa.or_(
                    Conversation.owner_user_id == scope.user_id,
                    ConversationGrantStore.conversation_grant_exists(
                        user_id=scope.user_id, required_access_level="editor"
                    ),
                ),
            )
            .with_for_update()
        )
        if conversation is None:
            raise PermissionError("Client-request execution is not writable in the selected scope")
        fence = await _lock_fence(write_session, scope)
        if fence.stop_requested_at is not None:
            raise ClientRequestSuppressed(root_call_id, terminal_outcome=TERMINAL_OUTCOME_USER_STOPPED)
        admission = ClientRequestAdmission(uuid4(), scope, conversation_id, root_call_id, agent_id)
        write_session.add(
            ClientRequestExecutionAdmission(
                id=admission.id,
                fence_id=scope.fence_id,
                conversation_id=conversation_id,
                root_call_id=root_call_id,
                agent_id=agent_id,
            )
        )
        return admission


async def prepare_client_request_scope(
    client_call_id: str, *, session: AsyncSession | None = None
) -> PreparedClientRequestScope:
    """Inspect the actual authenticated owner/namespace before any executable root exists."""
    scope = current_client_request_scope(client_call_id)
    principal = get_auth_principal()
    if principal is None:
        raise PermissionError("Client-request preparation requires an authenticated execution identity")
    async with tenant_write_scope(session) as write_session:
        fence = await _lock_fence(write_session, scope)
        accepting = fence.stop_requested_at is None
    return PreparedClientRequestScope(
        protocol="durable_v1",
        scope_id=scope.fence_id,
        client_call_id=client_call_id,
        tenant_id=scope.tenant_id,
        scope_partition_key=scope.scope_partition_key,
        authorization_scope_path=scope.authorization_scope_path,
        execution_actor=principal.identity,
        accepting_executions=accepting,
    )


async def begin_client_request_execution(
    admission: ClientRequestAdmission, *, session: AsyncSession | None = None
) -> None:
    """Cross the executable-effect boundary under the exact durable fence.

    A closed admission with no such marker is suppressed before work. Neither
    age nor run status proves lost cleanup; recovery needs separate authority
    and activity evidence.
    """
    current = current_client_request_scope(admission.scope.client_call_id)
    if current != admission.scope:
        raise PermissionError("Client-request admission does not match the authenticated scope")
    async with tenant_write_scope(session) as write_session:
        fence = await _lock_existing_fence(write_session, current)
        row = await write_session.scalar(
            sa.select(ClientRequestExecutionAdmission)
            .where(
                ClientRequestExecutionAdmission.fence_id == current.fence_id,
                ClientRequestExecutionAdmission.id == admission.id,
                ClientRequestExecutionAdmission.root_call_id == admission.root_call_id,
                ClientRequestExecutionAdmission.conversation_id == admission.conversation_id,
                ClientRequestExecutionAdmission.agent_id == admission.agent_id,
            )
            .with_for_update()
        )
        if row is None:
            raise PermissionError("Client-request admission was not found")
        if fence.stop_requested_at is not None:
            raise ClientRequestSuppressed(admission.root_call_id, terminal_outcome=TERMINAL_OUTCOME_USER_STOPPED)
        if row.drained_at is not None:
            raise ValueError("A drained client-request producer cannot begin executable work")
        if row.execution_started_at is None:
            row.execution_started_at = sa.func.now()


async def record_client_request_producer_drained(
    admission: ClientRequestAdmission, *, session: AsyncSession | None = None
) -> None:
    """Private producer cleanup: never infer completion from time or run status."""
    current = current_client_request_scope(admission.scope.client_call_id)
    if current != admission.scope:
        raise PermissionError("Client-request admission does not match the authenticated scope")
    async with tenant_write_scope(session) as write_session:
        result = await write_session.execute(
            sa.update(ClientRequestExecutionAdmission)
            .where(
                ClientRequestExecutionAdmission.id == admission.id,
                ClientRequestExecutionAdmission.fence_id == current.fence_id,
                ClientRequestExecutionAdmission.conversation_id == admission.conversation_id,
                ClientRequestExecutionAdmission.root_call_id == admission.root_call_id,
                ClientRequestExecutionAdmission.agent_id == admission.agent_id,
            )
            .values(drained_at=sa.func.coalesce(ClientRequestExecutionAdmission.drained_at, sa.func.now()))
        )
        if cast(CursorResult[Any], result).rowcount != 1:  # stub: AsyncSession.execute drops CursorResult
            raise ValueError("Client-request producer drain has no matching admission")


async def _record_client_request_stop(
    principal: AuthenticatedPrincipal,
    current_scope: ClientRequestScope,
    *,
    scope_id: str,
    client_call_id: str,
    execution_principal_id: str,
    authority: Literal["owner", "tenant_admin"],
    session: AsyncSession | None = None,
) -> tuple[ClientRequestScope, PrincipalRef]:
    """Lock the prepared fence in the authorized namespace and commit its Stop suppression."""
    async with tenant_write_scope(session) as write_session:
        fence = await write_session.scalar(
            sa.select(ClientRequestCancellationFence)
            .where(
                ClientRequestCancellationFence.id == scope_id,
                ClientRequestCancellationFence.scope_partition_key.is_not_distinct_from(
                    current_scope.scope_partition_key
                ),
                ClientRequestCancellationFence.client_call_id == client_call_id,
                ClientRequestCancellationFence.user_id == execution_principal_id,
                *((ClientRequestCancellationFence.user_id == principal.user_id,) if authority == "owner" else ()),
            )
            .with_for_update()
        )
        if fence is None:
            raise PermissionError("Prepared client-request scope was not found in the authorized namespace")
        if not isinstance(fence.authorization_scope_path, list):
            raise ValueError("Prepared client-request scope has no verified path")
        # The fence lives in the caller's tenant database, and its id hashes that tenant.
        scope = ClientRequestScope(
            current_scope.tenant_id,
            fence.user_id,
            fence.scope_partition_key,
            fence.client_call_id,
            tuple(ScopeRef.model_validate(ref) for ref in fence.authorization_scope_path),
        )
        if scope.fence_id != scope_id or scope.authorization_scope_key != fence.authorization_scope_key:
            raise ValueError("Prepared client-request scope does not match its persisted identity")
        if (
            principal.is_runtime_session or current_scope.authorization_scope_path
        ) and current_scope.authorization_scope_path != scope.authorization_scope_path:
            raise PermissionError("Prepared client-request scope is outside the authenticated path ceiling")
        execution_actor = parse_canonical_principal_id(fence.user_id)
        if fence.stop_requested_at is None:
            fence.stop_requested_at = sa.func.now()
            fence.stop_requested_by_user_id = principal.user_id
            fence.stop_authority = authority
        # Release suppression before touching jobs or delivering cancellation.
        # Admission uses conversation -> fence, so Stop never inverts that lock order.
    return scope, execution_actor


async def _suppress_admitted_client_runs(
    session: AsyncSession, scope: ClientRequestScope, rows: list[ClientRequestExecutionAdmission]
) -> None:
    """Revoke writers and mark background cancellation on the actual runs behind saved admissions."""
    # Resolve only actual saved admission coordinates. A prepared fence
    # without a matching server run remains suppression, never a guessed run.
    admitted_runs = (
        (
            await session.execute(
                sa.text("""
                    SELECT admission.id AS admission_id, run.id AS run_id, run.conversation_id
                    FROM client_request_execution_admissions admission
                    JOIN client_request_cancellation_fences fence ON fence.id=admission.fence_id
                    JOIN conversation_runs run ON run.conversation_id=admission.conversation_id
                      AND run.root_call_id=admission.root_call_id AND run.user_id=fence.user_id
                      AND run.agent_id=admission.agent_id
                    JOIN conversations conversation ON conversation.id=run.conversation_id
                    WHERE admission.id=ANY(CAST(:admission_ids AS uuid[])) AND fence.id=:fence_id
                      AND fence.user_id=:user_id
                      AND fence.scope_partition_key IS NOT DISTINCT FROM CAST(:partition AS text)
                      AND conversation.scope_partition_key IS NOT DISTINCT FROM fence.scope_partition_key
                      AND fence.authorization_scope_path=CAST(:scope_path AS jsonb)
                """),
                {
                    "admission_ids": [str(row.id) for row in rows],
                    "fence_id": scope.fence_id,
                    "user_id": scope.user_id,
                    "partition": scope.scope_partition_key,
                    "scope_path": json.dumps([ref.model_dump(mode="json") for ref in scope.authorization_scope_path]),
                },
            )
        )
        .mappings()
        .all()
    )
    if len({row["admission_id"] for row in admitted_runs}) != len(admitted_runs):
        raise PermissionError("Saved admission matches more than one actual run")
    pairs = sorted({(row["conversation_id"], row["run_id"]) for row in admitted_runs})
    await revoke_run_writers_in_session(session, pairs)
    if pairs:
        await session.execute(
            sa.text("""
                        UPDATE conversation_runs run SET extra_metadata=jsonb_set(
                            run.extra_metadata, '{background_cancelled}', 'true'::jsonb)
                        FROM jsonb_to_recordset(CAST(:pairs AS jsonb)) selected(conversation_id text, run_id text)
                        WHERE run.id=selected.run_id AND run.conversation_id=selected.conversation_id
                    """),
            {
                "pairs": json.dumps(
                    [{"conversation_id": conversation_id, "run_id": run_id} for conversation_id, run_id in pairs]
                )
            },
        )


async def _load_prior_client_stop_jobs(
    session: AsyncSession, scope: ClientRequestScope, rows: list[ClientRequestExecutionAdmission]
) -> dict[Any, BatchJob]:
    prior_ids = [row.stop_job_id for row in rows if row.stop_job_id is not None]
    return (
        {
            job.id: job
            for job in (
                await session.scalars(
                    sa.select(BatchJob)
                    .where(
                        BatchJob.id.in_(prior_ids),
                        BatchJob.created_by_user_id == scope.user_id,
                        BatchJob.operation == SUBTREE_CANCELLATION_OPERATION,
                    )
                    .order_by(BatchJob.id)
                )
            ).all()
        }
        if prior_ids
        else {}
    )


def _plan_client_request_stops(
    rows: list[ClientRequestExecutionAdmission],
    scope: ClientRequestScope,
    prior_jobs: dict[Any, BatchJob],
    *,
    stop_ids: dict[UUID, str],
    expected_configs: dict[UUID, dict[str, Any]],
) -> tuple[list[RetainedRootStop], list[UUID], bool]:
    """Fill reusable Stop links and expected configs; return new Stops to reserve and whether any row is unknown."""
    unknown = False
    new_stops: list[RetainedRootStop] = []
    new_admissions: list[UUID] = []
    for row in rows:
        if row.execution_started_at is None:
            # Only the actual producer's closed cleanup can prove this
            # admission never crossed its executable-effect boundary.
            if row.stop_job_id is not None:
                unknown = True
            continue
        root_scope = RootCancellationScope(
            root_call_id=row.root_call_id,
            agent_id=row.agent_id,
            scope_partition_key=scope.scope_partition_key,
        )
        source = AdmissionCancellationSource(kind="client_request_admission", admission_id=str(row.id))
        expected_configs[row.id] = {
            "background_auth_mode": "internal_proxy",
            "conversation_id": row.conversation_id,
            "parent_call_id": row.root_call_id,
            "root_scope": root_scope.model_dump(),
            "scope_source": source.model_dump(),
        }
        if row.stop_job_id is not None:
            prior = prior_jobs.get(row.stop_job_id)
            if (
                prior is None
                or not isinstance(prior.job_metadata, dict)
                or prior.job_metadata.get("config") != expected_configs[row.id]
            ):
                unknown = True
                continue
            stop_ids[row.id] = prior.id
            if prior.status not in {"failed", "cancelled"}:
                continue
        new_stops.append(
            RetainedRootStop(
                conversation_id=row.conversation_id,
                root_scope=root_scope,
                source=source,
                retry_of_job_id=row.stop_job_id,
            )
        )
        new_admissions.append(row.id)
    return new_stops, new_admissions, unknown


async def _link_new_client_request_stops(
    session: AsyncSession,
    scope: ClientRequestScope,
    new_stops: list[RetainedRootStop],
    new_admissions: list[UUID],
    stop_ids: dict[UUID, str],
) -> None:
    admission = ClientRequestExecutionAdmission
    reserved = await enqueue_retained_root_stops_in_session(
        session, tenant_id=scope.tenant_id, user_id=scope.user_id, stops=new_stops
    )
    links = [(admission_id, job_id) for admission_id, (job_id, _payload) in zip(new_admissions, reserved, strict=True)]
    stop_ids.update(links)
    linked = sa.values(sa.column("id", sa.Uuid()), sa.column("stop_job_id", sa.String())).data(links).alias("linked")
    await session.execute(
        sa.update(admission)
        .where(admission.fence_id == scope.fence_id, admission.id == linked.c.id)
        .values(stop_job_id=linked.c.stop_job_id)
        .execution_options(synchronize_session=False)
    )


async def _deliver_client_request_stops(
    rows: list[ClientRequestExecutionAdmission], scope: ClientRequestScope
) -> tuple[set[UUID], bool]:
    """Signal each admitted root; return the admissions proven inactive and whether delivery is unknown."""
    unknown = False
    inactive_ids: set[UUID] = set()
    if not config_settings.REDIS_URL:
        unknown = bool(rows)
    else:
        for row in rows:
            if not await deliver_call_cancellation(row.root_call_id, tenant=scope.tenant_id, user_id=scope.user_id):
                unknown = True
                continue
            try:
                if await wait_for_call_inactive(row.root_call_id, timeout=0, require_visibility=True):
                    inactive_ids.add(row.id)
            except OperationCancelled:
                unknown = True
    return inactive_ids, unknown


def _proven_client_request_stops(
    rows: list[ClientRequestExecutionAdmission],
    inactive_ids: set[UUID],
    *,
    stop_ids: dict[UUID, str],
    outcomes: dict[str, Any],
    expected_configs: dict[UUID, dict[str, Any]],
) -> tuple[list[tuple[UUID, str | None]], bool]:
    """Admissions whose drain and exact Stop outcome are proven, and whether any proof is unknown."""
    unknown = False
    proven: list[tuple[UUID, str | None]] = []
    for row in rows:
        if row.id not in inactive_ids:
            continue
        if row.execution_started_at is None:
            if row.stop_job_id is None:
                proven.append((row.id, None))
            continue
        if row.drained_at is None and row.producer_recovered_at is None:
            continue
        stop_id = stop_ids.get(row.id)
        outcome = outcomes.get(stop_id) if stop_id is not None else None
        if outcome is None:
            unknown = True
            continue
        metadata = outcome["metadata"]
        if not isinstance(metadata, dict) or metadata.get("config") != expected_configs[row.id]:
            unknown = True
        elif outcome["status"] == "completed":
            if outcome["item_count"] == 1 and outcome["completed_count"] == 1:
                proven.append((row.id, stop_id))
            else:
                unknown = True
        elif outcome["status"] not in {"queued", "processing"}:
            unknown = True
    return proven, unknown


async def _confirm_proven_client_request_stops(
    session: AsyncSession, scope: ClientRequestScope, proven: list[tuple[UUID, str | None]]
) -> None:
    admission = ClientRequestExecutionAdmission
    proof = sa.values(sa.column("id", sa.Uuid()), sa.column("stop_job_id", sa.String())).data(proven).alias("proof")
    await session.execute(
        sa.update(admission)
        .where(
            admission.fence_id == scope.fence_id,
            admission.id == proof.c.id,
            admission.stop_job_id.is_not_distinct_from(proof.c.stop_job_id),
            sa.or_(
                admission.execution_started_at.is_(None),
                admission.drained_at.is_not(None),
                admission.producer_recovered_at.is_not(None),
            ),
            admission.stop_confirmed_at.is_(None),
        )
        .values(
            stop_confirmed_at=sa.func.now(),
            # A closed admission that never began cannot cross the
            # executable fence later. Its missing finalizer is not a drain.
            producer_recovered_at=sa.case(
                (
                    admission.drained_at.is_(None),
                    sa.func.coalesce(admission.producer_recovered_at, sa.func.now()),
                ),
                else_=admission.producer_recovered_at,
            ),
        )
        .execution_options(synchronize_session=False)
    )


async def cancel_client_request_scope(
    *,
    client_call_id: str,
    scope_id: str,
    execution_principal_id: str,
    authority: Literal["owner", "tenant_admin"],
    after_admission_id: UUID | None = None,
) -> ClientRequestCancellationReceipt:
    """Suppress admission, then advance one bounded pass over actual producers.

    The signed HTTP admin guard supplies authority. The prepared scope and
    principal are preconditions, never permission or namespace suggestions.
    A cursor advances scanned admissions, never asserts an atomic drain. The
    caller starts another pass after the last page while confirmed is false.
    """
    principal = get_auth_principal()
    current_scope = current_client_request_scope(client_call_id)
    if principal is None or authority not in {"owner", "tenant_admin"}:
        raise PermissionError("Client-request Stop requires authenticated cancellation authority")
    scope, execution_actor = await _record_client_request_stop(
        principal,
        current_scope,
        scope_id=scope_id,
        client_call_id=client_call_id,
        execution_principal_id=execution_principal_id,
        authority=authority,
    )

    logger.info(
        "Durable client-request Stop requested",
        event="client_request.stop_requested",
        data={
            "client_call_id": client_call_id,
            "tenant_id": scope.tenant_id,
            "scope_partition_key": scope.scope_partition_key,
            "actor_user_id": principal.user_id,
            "execution_user_id": execution_actor.user_id,
            "authority": authority,
        },
    )
    stop_ids: dict[UUID, str] = {}
    expected_configs: dict[UUID, dict[str, Any]] = {}
    rows, next_id, unknown = await _queue_client_request_stop_page(
        scope, after_admission_id=after_admission_id, stop_ids=stop_ids, expected_configs=expected_configs
    )
    inactive_ids, delivery_unknown = await _deliver_client_request_stops(rows, scope)
    unknown = unknown or delivery_unknown
    pending, proof_unknown = await _confirm_client_request_stop_page(
        scope, rows, inactive_ids, stop_ids=stop_ids, expected_configs=expected_configs
    )
    unknown = unknown or proof_unknown
    status: Literal["STOPPING", "STOPPED", "UNKNOWN"]
    if not config_settings.REDIS_URL or (pending and unknown):
        status = "UNKNOWN"
    elif pending:
        status = "STOPPING"
    else:
        status = "STOPPED"
    return ClientRequestCancellationReceipt(
        protocol="durable_v1",
        scope_id=scope.fence_id,
        client_call_id=client_call_id,
        tenant_id=scope.tenant_id,
        scope_partition_key=scope.scope_partition_key,
        authorization_scope_path=scope.authorization_scope_path,
        actor=principal.identity,
        execution_actor=execution_actor,
        authority=authority,
        status=status,
        confirmed=status == "STOPPED",
        next_admission_id=next_id,
    )


async def _queue_client_request_stop_page(
    scope: ClientRequestScope,
    *,
    after_admission_id: UUID | None,
    stop_ids: dict[UUID, str],
    expected_configs: dict[UUID, dict[str, Any]],
    session: AsyncSession | None = None,
) -> tuple[list[ClientRequestExecutionAdmission], str | None, bool]:
    """Suppress one page of open admissions and queue their Stop jobs; return the page, its cursor and ``unknown``.

    Fills ``stop_ids`` and ``expected_configs``. A caller that passes ``session`` commits before delivering.
    """
    admission = ClientRequestExecutionAdmission
    async with tenant_write_scope(session) as write_session:
        await _lock_existing_fence(write_session, scope)
        query = sa.select(admission).where(
            admission.fence_id == scope.fence_id,
            admission.stop_confirmed_at.is_(None),
        )
        if after_admission_id is not None:
            query = query.where(admission.id > after_admission_id)
        scanned = list(
            (
                await write_session.scalars(query.order_by(admission.id).limit(_STOP_PAGE_SIZE + 1).with_for_update())
            ).all()
        )
        rows = scanned[:_STOP_PAGE_SIZE]
        next_id = str(rows[-1].id) if len(scanned) > _STOP_PAGE_SIZE else None
        if rows:
            await _suppress_admitted_client_runs(write_session, scope, rows)
        prior_jobs = await _load_prior_client_stop_jobs(write_session, scope, rows)
        new_stops, new_admissions, unknown = _plan_client_request_stops(
            rows, scope, prior_jobs, stop_ids=stop_ids, expected_configs=expected_configs
        )
        if new_stops:
            await _link_new_client_request_stops(write_session, scope, new_stops, new_admissions, stop_ids)
        # The existing tenant batch worker owns delivery of these queued jobs.
        # Do not fan out a second worker per row from the HTTP request.
    return rows, next_id, unknown


async def _confirm_client_request_stop_page(
    scope: ClientRequestScope,
    rows: list[ClientRequestExecutionAdmission],
    inactive_ids: set[UUID],
    *,
    stop_ids: dict[UUID, str],
    expected_configs: dict[UUID, dict[str, Any]],
    session: AsyncSession | None = None,
) -> tuple[bool, bool]:
    """Confirm the page's proven Stops; return whether any admission is still pending and whether proof is unknown."""
    admission = ClientRequestExecutionAdmission
    async with tenant_write_scope(session) as write_session:
        outcomes = await read_subtree_cancellation_results(
            write_session, list(stop_ids.values()), user_id=scope.user_id
        )
        proven, proof_unknown = _proven_client_request_stops(
            rows, inactive_ids, stop_ids=stop_ids, outcomes=outcomes, expected_configs=expected_configs
        )
        if proven:
            await _confirm_proven_client_request_stops(write_session, scope, proven)
        pending = await write_session.scalar(
            sa.select(sa.exists().where(admission.fence_id == scope.fence_id, admission.stop_confirmed_at.is_(None)))
        )
    return bool(pending), proof_unknown
