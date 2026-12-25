"""Exact admission, owner, scope and live catalog authority for native delegation events."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from agentflow_core.batch.job_store import validate_async_job_access
from agentflow_core.batch.subtree_cancellation import (
    require_background_source_not_stopped,
)
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.context.tool_context import get_auth_principal, get_conversation_id, get_tenant_id, get_user_id
from agentflow_core.database.connection import resolved_tenant_name, tenant_session_scope, tenant_write_scope
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.job_control.job_claim import BatchJobOwnership, current_job_claim
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.database.job_control.root_turn_authority import check_current_root_turn
from agentflow_core.database.migration_models import Agent, AgentSubagents, BatchJob, Conversation, ConversationPart
from agentflow_core.execution.admitted_runtime_identity import AdmittedRuntimeIdentity
from agentflow_core.execution.delegation_event_contract import (
    DelegatedExecutionTarget,
    DelegationEventConflict,
)
from agentflow_core.execution.delegation_events import DelegationResumeUnavailable
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.execution.runtime_partition import (
    bound_scope_partition,
    current_runtime_scope_partition,
    verified_scope_path,
)
from agentflow_core.execution_contract import build_execution_part_id
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.plugins.contracts import PluginProviderUnavailableError, ValidatedScopePathResolver
from agentflow_core.plugins.registry import PluginProviderNotFoundError, plugin_registry
from agentflow_core.scoping.scope_tenant_authorization import require_scope_tenant_mapping


def _admitted_identity(metadata: dict[str, Any], *, owner: str) -> AdmittedRuntimeIdentity:
    config = metadata["config"]
    identity = AdmittedRuntimeIdentity.from_payload(config.get("admitted_runtime_identity"))
    if (
        identity.tenant_id != resolved_tenant_name()
        or identity.principal_id != owner
        or identity.root_call_id != config["root_call_id"]
        or identity.admitting_call_id != config["parent_call_id"]
    ):
        raise PermissionError("Native binding does not match its actual admitted runtime identity")
    return identity


@dataclass(frozen=True)
class _DelegationTargetAccess:
    conversation_id: str
    identity: AdmittedRuntimeIdentity


@asynccontextmanager
async def _authorized_target_scope(
    target: DelegatedExecutionTarget,
    *,
    claim: BatchJobOwnership | None = None,
    cancellation_authority: Literal["owner", "tenant_admin"] | None = None,
    session: AsyncSession | None = None,
) -> AsyncIterator[_DelegationTargetAccess]:
    """Authorize one stored scope, release the read session, then bind only this operation.

    The scope resolver below is remote I/O, so callers in this package pass no session and
    the owned read session is released before it runs. A passed ``session`` serves the read
    and stays the caller's, held across that I/O.
    """
    principal = get_auth_principal()
    tenant_id = get_tenant_id()
    if principal is None or tenant_id is None or (claim is not None and claim.job_id != target.task_id):
        raise PermissionError("Delegation event binding was not found")
    config = BatchJob.job_metadata["config"]
    async with tenant_session_scope(session) as read_session:
        row = (
            await read_session.execute(
                sa.select(
                    BatchJob.created_by_user_id,
                    config["conversation_id"].astext.label("conversation_id"),
                    config["root_call_id"].astext.label("root_call_id"),
                    config["parent_call_id"].astext.label("parent_call_id"),
                    config["admitted_runtime_identity"].label("admitted_runtime_identity"),
                ).where(
                    BatchJob.id == target.task_id,
                    *(
                        (BatchJob.created_by_user_id == principal.user_id,)
                        if cancellation_authority != "tenant_admin"
                        else ()
                    ),
                    BatchJob.operation == "sub_agent_async",
                    config["event_wait"]["binding_id"].astext == target.binding_id,
                )
            )
        ).one_or_none()
    if row is None:
        raise PermissionError("Delegation event binding was not found")
    identity = AdmittedRuntimeIdentity.from_payload(row.admitted_runtime_identity)
    if (
        identity.tenant_id != tenant_id
        or identity.principal_id != row.created_by_user_id
        or identity.root_call_id != row.root_call_id
        or identity.admitting_call_id != row.parent_call_id
        or not isinstance(row.conversation_id, str)
        or not row.conversation_id
        or row.conversation_id != row.conversation_id.strip()
    ):
        raise PermissionError("Native binding does not match its persisted admission identity")
    current_partition = current_runtime_scope_partition()
    if (
        current_partition is not None or principal.is_runtime_session or claim is not None
    ) and current_partition != identity.scope_partition_key:
        raise PermissionError("Native binding is outside the authenticated runtime partition")
    current_path = verified_scope_path(principal)
    if (principal.is_runtime_session or current_path) and current_path != identity.scope_path:
        raise PermissionError("Native binding is outside the authenticated scope-path ceiling")
    if cancellation_authority is None and identity.scope_path:
        if identity.principal_id != principal.user_id:
            raise PermissionError("Native event delivery requires its actual authenticated owner")
        provider = identity.scope_path[0].provider
        if provider != config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER:
            raise PermissionError("Native binding scope authority is not configured")
        try:
            resolver = plugin_registry.get_scope_resolver(provider)
        except PluginProviderNotFoundError as exc:
            raise PermissionError("Native binding scope authority is unavailable") from exc
        if not isinstance(resolver, ValidatedScopePathResolver):
            raise PermissionError("Native binding requires validated scope authority")
        plugin_principal = to_plugin_auth_principal(principal)
        try:
            validated = await resolver.resolve_validated_scope_path(
                principal=plugin_principal, path=identity.scope_path
            )
            if tuple(segment.ref for segment in validated.segments) != identity.scope_path:
                raise PermissionError("Native binding scope is revoked or changed")
            await require_scope_tenant_mapping(principal=plugin_principal, path=identity.scope_path)
        except PluginProviderUnavailableError as exc:
            if claim is not None:
                raise DelegationResumeUnavailable(claim.job_id) from exc
            raise
        except (TypeError, ValueError) as exc:
            raise PermissionError("Native binding scope is revoked or invalid") from exc
    with bound_scope_partition(identity.scope_partition_key):
        yield _DelegationTargetAccess(row.conversation_id, identity)


def _active_child_target(job_config: Any, executing_agent_id: Any) -> sa.Exists:
    dispatcher = aliased(Agent)
    target = aliased(Agent)
    assignment = aliased(AgentSubagents)
    return (
        sa.select(target.id)
        .select_from(dispatcher)
        .join(assignment, assignment.parent_id == dispatcher.id)
        .join(target, target.id == assignment.child_id)
        .where(
            dispatcher.id == job_config["agent_id"].astext,
            dispatcher.archived_at.is_(None),
            assignment.archived_at.is_(None),
            target.archived_at.is_(None),
            target.name == job_config["tool_name"].astext,
            target.id == executing_agent_id,
        )
        .exists()
    )


@asynccontextmanager
async def _locked_current_delegation(
    runtime: ToolRuntimeContext, *, session: AsyncSession | None = None
) -> AsyncIterator[tuple[AsyncSession, BatchJob, dict[str, Any], ConversationPart]]:
    """Lock the authenticated processing invocation and its actual current tool request.

    The block's writes commit when it exits cleanly and roll back when it raises. A caller
    that passes ``session`` joins its open transaction and owns that commit.
    """
    user_id = runtime.identity.user_id
    tenant_id = runtime.identity.tenant_id
    agent_id = runtime.identity.agent_id
    conversation_id = runtime.conversation.conversation_id
    child_call_id = runtime.execution.parent_call_id
    claim = current_job_claim()
    if (
        not user_id
        or not tenant_id
        or not agent_id
        or not conversation_id
        or not child_call_id
        or not runtime.execution.root_call_id
        or user_id != get_user_id()
        or tenant_id != get_tenant_id()
        or agent_id != get_agent_id()
        or conversation_id != get_conversation_id()
        or claim is None
        or claim.job_id != runtime.execution.background_task_id
        or claim.job_id != sub_agent_async_job_id(conversation_id, child_call_id)
    ):
        raise PermissionError("Event binding requires the current authenticated background delegation")
    check_current_root_turn()
    if runtime.cancellation_token is not None and runtime.cancellation_token.is_set():
        raise DelegationEventConflict("Delegation cancellation was requested")

    async with tenant_write_scope(session) as write_session:
        # Match execution persistence and subtree Stop's conversation-before-job
        # order. The grant and partition are checked under that same lock.
        conversation = await write_session.scalar(
            sa.select(Conversation.id)
            .where(
                Conversation.id == conversation_id,
                Conversation.scope_partition_key.is_not_distinct_from(current_runtime_scope_partition()),
                sa.or_(
                    Conversation.owner_user_id == user_id,
                    ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="editor"),
                ),
            )
            .with_for_update()
        )
        if conversation is None:
            raise PermissionError("Delegation event binding was not found")
        job_config = BatchJob.job_metadata["config"]
        dispatched_request = aliased(ConversationPart)
        active_target = _active_child_target(job_config, agent_id)
        request_matches_job = (
            sa.select(dispatched_request.id)
            .where(
                dispatched_request.id == build_execution_part_id(conversation_id, child_call_id),
                dispatched_request.conversation_id == conversation_id,
                dispatched_request.call_id == child_call_id,
                dispatched_request.parent_call_id == job_config["parent_call_id"].astext,
                dispatched_request.root_call_id == runtime.execution.root_call_id,
                dispatched_request.tool_name == job_config["tool_name"].astext,
                dispatched_request.part_type == "sub_agent_request",
                dispatched_request.status == "running",
                dispatched_request.replaced_at.is_(None),
            )
            .exists()
        )
        job = await write_session.scalar(
            sa.select(BatchJob)
            .where(
                BatchJob.id == claim.job_id,
                BatchJob.created_by_user_id == user_id,
                BatchJob.status == "processing",
                BatchJob.claim_token == claim.token,
                BatchJob.claim_generation == claim.generation,
                BatchJob.claim_owner_id == claim.owner_id,
                BatchJob.lease_expires_at > sa.func.clock_timestamp(),
                active_target,
                request_matches_job,
            )
            .with_for_update()
        )
        if job is None:
            raise PermissionError("Event binding requires its live background processing claim")
        metadata = validate_async_job_access(
            {"id": job.id, "created_by_user_id": job.created_by_user_id, "metadata": job.job_metadata},
            user_id,
            required_operation="sub_agent_async",
            expected_conversation_id=conversation_id,
            required_config_fields=("tool_call_id", "parent_call_id", "root_call_id", "agent_id", "tool_name"),
        )
        admitted = _admitted_identity(metadata, owner=user_id)
        if admitted.scope_partition_key != current_runtime_scope_partition():
            raise PermissionError("Native binding does not match its admitted partition")
        config = metadata["config"]
        if config["tool_call_id"] != child_call_id or config["root_call_id"] != runtime.execution.root_call_id:
            raise PermissionError("Tool runtime does not match delegation ancestry")
        await require_background_source_not_stopped(
            write_session, conversation_id=conversation_id, root_call_id=config["root_call_id"], user_id=user_id
        )
        creator_part_id = build_execution_part_id(conversation_id, runtime.execution.call_id)
        creator = await write_session.scalar(
            sa.select(ConversationPart).where(
                ConversationPart.id == creator_part_id,
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.call_id == runtime.execution.call_id,
                ConversationPart.parent_call_id == child_call_id,
                ConversationPart.root_call_id == config["root_call_id"],
                ConversationPart.part_type == "tool_request",
                ConversationPart.status == "running",
                ConversationPart.replaced_at.is_(None),
            )
        )
        if creator is None:
            raise PermissionError("Event binding requires its persisted creating tool call")
        yield write_session, job, metadata, creator


async def _lock_owned_target(
    session: AsyncSession,
    target: DelegatedExecutionTarget,
    *,
    access: _DelegationTargetAccess,
    claim: BatchJobOwnership | None = None,
    cancellation_authority: Literal["owner", "tenant_admin"] | None = None,
) -> tuple[BatchJob, dict[str, Any], dict[str, Any]]:
    """Resolve an opaque target using actual tenant, actor and conversation grants.

    Delivery and server-owned recovery use the same conversation-before-job
    lock order as reservation. The optional claim is an additional recovery
    fence; its coordinates never replace the caller's access checks.
    """
    user_id, tenant_id = get_user_id(), get_tenant_id()
    if not user_id or not tenant_id or (claim is not None and claim.job_id != target.task_id):
        raise PermissionError("Delegation event binding was not found")
    config = BatchJob.job_metadata["config"]
    owned = (
        BatchJob.id == target.task_id,
        *((BatchJob.created_by_user_id == user_id,) if cancellation_authority != "tenant_admin" else ()),
        BatchJob.operation == "sub_agent_async",
        config["event_wait"]["binding_id"].astext == target.binding_id,
        BatchJob.created_by_user_id == access.identity.principal_id,
        config["admitted_runtime_identity"] == access.identity.model_dump(mode="json"),
        config["root_call_id"].astext == access.identity.root_call_id,
        config["parent_call_id"].astext == access.identity.admitting_call_id,
    )
    conversation_id = access.conversation_id
    conversation = await session.scalar(
        sa.select(Conversation.id)
        .where(
            Conversation.id == conversation_id,
            Conversation.scope_partition_key.is_not_distinct_from(current_runtime_scope_partition()),
            sa.or_(
                sa.literal(cancellation_authority == "tenant_admin"),
                Conversation.owner_user_id == user_id,
                ConversationGrantStore.conversation_grant_exists(user_id=user_id, required_access_level="editor"),
            ),
        )
        .with_for_update()
    )
    if conversation is None:
        raise PermissionError("Delegation event binding was not found")
    query = sa.select(BatchJob).where(*owned)
    if cancellation_authority is None:
        query = query.where(_active_child_target(config, config["event_wait"]["executing_agent_id"].astext))
    if claim is not None:
        query = query.where(
            BatchJob.status == "processing",
            BatchJob.claim_token == claim.token,
            BatchJob.claim_generation == claim.generation,
            BatchJob.claim_owner_id == claim.owner_id,
            BatchJob.lease_expires_at > sa.func.clock_timestamp(),
        )
    job = await session.scalar(query.with_for_update())
    if job is None:
        raise PermissionError("Delegation event binding was not found")
    metadata = validate_async_job_access(
        {"id": job.id, "created_by_user_id": job.created_by_user_id, "metadata": job.job_metadata},
        job.created_by_user_id if cancellation_authority == "tenant_admin" else user_id,
        required_operation="sub_agent_async",
        expected_conversation_id=conversation_id,
        required_config_fields=("tool_call_id", "parent_call_id", "root_call_id", "agent_id", "tool_name"),
    )
    if sub_agent_async_job_id(conversation_id, metadata["config"]["tool_call_id"]) != job.id:
        raise PermissionError("Delegation identity does not match its background job")
    if cancellation_authority is None:
        await require_background_source_not_stopped(
            session, conversation_id=conversation_id, root_call_id=metadata["config"]["root_call_id"], user_id=user_id
        )
    slot = metadata["config"]["event_wait"]
    if not isinstance(slot, dict):
        raise ValueError("Invalid persisted delegation event binding")
    if slot["state"] not in {"bound", "parked", "delivered", "expired", "cancelled"}:
        raise ValueError("Invalid persisted delegation event state")
    return job, metadata, slot
