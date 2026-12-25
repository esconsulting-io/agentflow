"""Teams messages use existing durable jobs and processing leases."""

from collections.abc import Awaitable
from typing import Any, Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from agentflow_core.batch.job_store import (
    FAIL_ON_STALE_RECOVERY_POLICY,
    create_job_in_session,
    defer_processing_job,
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
)
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import BatchJob, TeamsThread
from agentflow_core.job_admission import JobMetadata
from agentflow_core.security.redaction import redact_text
from agentflow_core.teams.client import TeamsConnector
from agentflow_core.teams.conversations import resolve_teams_conversation, teams_origin_id
from agentflow_core.teams.events import TeamsChannelMessage, normalize_teams_channel_message
from agentflow_core.teams.identity import teams_bot_identity, teams_member_identity
from agentflow_core.teams.service import get_bot, resolve_linked_user
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.startup_slot import StartupSlot


class TeamsTurnRunner(Protocol):
    """Runs one agent turn for a Teams message and returns the reply text."""

    def __call__(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        email: str | None,
        charged_principal_id: str,
        agent_id: str,
        conversation_id: str,
        message_id: str,
        message: TeamsChannelMessage,
    ) -> Awaitable[str]: ...


teams_turn_runner_slot: StartupSlot[TeamsTurnRunner] = StartupSlot(
    missing="No Teams turn runner is registered; app startup registers it"
)


def register_teams_turn_runner(runner: TeamsTurnRunner) -> None:
    """Install the app-owned runner that drives the authenticated chat entry point."""
    teams_turn_runner_slot.set(runner)


def _registered_turn_runner() -> TeamsTurnRunner:
    return teams_turn_runner_slot.get()


class TeamsTurnJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_id: UUID
    activity: dict[str, Any]
    thread_id: str | None = None
    stale_recovery_policy: Literal["fail"] = FAIL_ON_STALE_RECOVERY_POLICY


async def queue_teams_turn(*, tenant_id: str, request: TeamsTurnJob) -> str | None:
    job_id = str(
        uuid5(
            NAMESPACE_URL,
            f"teams:{tenant_id}:{request.bot_id}:{request.activity['conversation']['id']}:{request.activity['id']}",
        )
    )
    async with tenant_context(tenant_id):
        bot = await get_bot(request.bot_id)
        message = normalize_teams_channel_message(
            request.activity,
            tenant_id=bot.microsoft_tenant_id,
            bot_account_id=f"28:{bot.client_id}",
        )
        if message is None:
            raise ValueError("The Teams job has an invalid channel message")
        request.thread_id = teams_origin_id(message)
        db = await get_database()
        # Boundary: it enters the job's tenant itself, so there is no caller session to join.
        async with write_scope(db, None) as session:
            if message.mentions_bot:
                await session.execute(
                    insert(TeamsThread)
                    .values(id=request.thread_id, bot_id=request.bot_id)
                    .on_conflict_do_nothing(index_elements=["id"])
                )
            elif not bot.thread_replies_enabled or await session.get(TeamsThread, request.thread_id) is None:
                return None
            await create_job_in_session(
                session,
                job_id=job_id,
                user_id=None,
                items=[],
                metadata=JobMetadata(operation="teams_turn", config=request.model_dump(mode="json")),
            )
    return job_id


async def process_teams_turn_job(*, job_id: str, tenant_id: str, request_payload: dict[str, Any]) -> None:
    async with tenant_context(tenant_id):
        ownership = await mark_processing(job_id)
        if ownership is None:
            return
        try:
            request = TeamsTurnJob.model_validate(request_payload)
        except ValueError as exc:
            await mark_failed(ownership, redact_text(str(exc), max_chars=512))
            raise
        if request.thread_id is None:
            await mark_failed(ownership, "Teams job is missing its thread identity")
            return
        if not await _claim_thread(request.thread_id, job_id):
            await defer_processing_job(ownership, "Waiting for the earlier Teams turn", delay_seconds=2)
            return
        try:
            await run_with_processing_lease(_run(request=request, tenant_id=tenant_id, job_id=job_id), ownership)
            await mark_completed(ownership)
        except Exception as exc:
            await mark_failed(ownership, redact_text(str(exc), max_chars=512))
            raise
        finally:
            db = await get_database()
            # Boundary: the worker releases the thread claim in its own transaction after the turn.
            async with write_scope(db, None) as session:
                await session.execute(
                    sa.update(TeamsThread)
                    .where(
                        TeamsThread.id == request.thread_id,
                        TeamsThread.active_job_id == job_id,
                    )
                    .values(active_job_id=None)
                )


async def _claim_thread(thread_id: str, job_id: str) -> bool:
    db = await get_database()
    # Boundary: the claim commits before the long-running turn and its Teams calls.
    async with write_scope(db, None) as session:
        current_created_at = sa.select(BatchJob.created_at).where(BatchJob.id == job_id).scalar_subquery()
        earlier = sa.exists(
            sa.select(BatchJob.id).where(
                BatchJob.operation == "teams_turn",
                BatchJob.job_metadata["config"]["thread_id"].astext == thread_id,
                BatchJob.status.in_(["queued", "processing"]),
                sa.or_(
                    BatchJob.created_at < current_created_at,
                    sa.and_(BatchJob.created_at == current_created_at, BatchJob.id < job_id),
                ),
            )
        )
        active = sa.exists(
            sa.select(BatchJob.id)
            .where(
                BatchJob.id == TeamsThread.active_job_id,
                BatchJob.status == "processing",
            )
            .correlate(TeamsThread)
        )
        claimed = await session.scalar(
            sa.update(TeamsThread)
            .where(
                TeamsThread.id == thread_id,
                ~earlier,
                sa.or_(TeamsThread.active_job_id.is_(None), TeamsThread.active_job_id == job_id, ~active),
            )
            .values(active_job_id=job_id)
            .returning(TeamsThread.id)
        )
    return claimed is not None


async def _run(*, request: TeamsTurnJob, tenant_id: str, job_id: str) -> None:
    run_teams_turn = _registered_turn_runner()
    bot = await get_bot(request.bot_id)
    activity = request.activity
    message = normalize_teams_channel_message(
        activity,
        tenant_id=bot.microsoft_tenant_id,
        bot_account_id=f"28:{bot.client_id}",
    )
    if message is None or teams_origin_id(message) != request.thread_id:
        raise ValueError("Teams job thread identity does not match its activity")
    connector = TeamsConnector(bot, activity["serviceUrl"])
    member = await connector.member(activity["conversation"]["id"], activity["from"]["id"])
    if member.get("aadObjectId") != str(message.sender_id):
        raise ValueError("Teams member identity does not match the activity sender")
    email = member.get("email") or member.get("userPrincipalName")
    principal_id = None
    if isinstance(email, str) and email:
        principal_id = await resolve_linked_user(
            bot_id=bot.id, microsoft_user_id=message.sender_id, verified_email=email
        )
    if principal_id is None:
        if member.get("tenantId") != str(bot.microsoft_tenant_id) or member.get("userRole") not in (
            "user",
            "member",
            "owner",
            "admin",
        ):
            if message.mentions_bot:
                await connector.send(
                    activity["conversation"]["id"],
                    message.root_message_id,
                    "Unlinked access is available to verified members of this Microsoft tenant.",
                )
            return
        principal_id = teams_member_identity(bot.microsoft_tenant_id, message.sender_id).user_id
        # A Teams profile does not authorize any personal integration.
        email = None
    conversation = await resolve_teams_conversation(
        message,
        owner_user_id=principal_id,
        agent_id=bot.agent_id,
        thread_replies_enabled=bot.thread_replies_enabled,
    )
    if conversation is None:
        return
    if conversation.agent_id is None:
        raise ValueError("The Teams conversation has no assigned agent")
    text = await run_teams_turn(
        tenant_id=tenant_id,
        principal_id=principal_id,
        email=email,
        charged_principal_id=teams_bot_identity(tenant_id, bot.id).user_id,
        agent_id=conversation.agent_id,
        conversation_id=conversation.id,
        message_id=f"teams_{job_id}",
        message=message,
    )
    # Connector activity bodies have a byte limit; 6,000 Unicode characters fit below it.
    for offset in range(0, len(text), 6000):
        await connector.send(activity["conversation"]["id"], message.root_message_id, text[offset : offset + 6000])
