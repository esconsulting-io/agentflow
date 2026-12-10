"""Queue Slack turns on the existing leased batch worker."""

from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from framework.batch.job_store import (
    FAIL_ON_STALE_RECOVERY_POLICY,
    JobMetadata,
    create_job,
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
)
from framework.database.connection import tenant_context
from framework.execution.runtime_scope_snapshot import capture_current_runtime_scope_snapshot
from framework.security.redaction import redact_text
from framework.services.slack_integration_service import get_slack_integration_service
from framework.slack.actions import SlackMessageAction, normalize_registered_action
from framework.slack.commands import SlackCommand
from framework.slack.events import normalize_slack_event
from framework.slack.interactive import normalize_regenerate_action


class SlackTurnJob(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: uuid.UUID
    kind: Literal["event", "interactivity", "command"]
    payload: dict[str, Any]
    linked_principal_id: str | None = None
    stale_recovery_policy: Literal["fail"] = FAIL_ON_STALE_RECOVERY_POLICY


async def queue_slack_turn(
    *, tenant_id: str, request: SlackTurnJob, delivery_id: str, session: AsyncSession | None = None
) -> str:
    job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"slack:{tenant_id}:{request.bot_id}:{request.kind}:{delivery_id}"))
    for field in ("token", "response_url", "response_urls"):
        request.payload.pop(field, None)
    async with tenant_context(tenant_id):
        request.linked_principal_id = await _linked_principal_id(tenant_id, request, session=session)
        await create_job(
            job_id=job_id,
            user_id=request.linked_principal_id,
            items=[],
            metadata=JobMetadata(
                operation="slack_turn",
                config=request.model_dump(mode="json"),
                runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
            ),
            session=session,
        )
    return job_id


async def process_slack_turn_job(*, job_id: str, tenant_id: str, request_payload: dict[str, Any]) -> None:
    from framework.slack.http_dispatcher import (  # noqa: PLC0415  # LAYER-1: cycle via framework.slack.http_dispatcher
        get_slack_http_dispatcher,
    )

    async with tenant_context(tenant_id):
        ownership = await mark_processing(job_id)
        if ownership is None:
            return
        try:
            request = SlackTurnJob.model_validate(request_payload)
            if await _linked_principal_id(tenant_id, request) != request.linked_principal_id:
                raise ValueError("Slack user link changed after this request was accepted.")
            dispatcher = get_slack_http_dispatcher(request.bot_id)
            if request.kind == "event":
                operation = dispatcher.dispatch_event_callback(request.payload, tenant_id)
            elif request.kind == "interactivity":
                operation = dispatcher.dispatch_interactivity(request.payload, tenant_id)
            else:
                operation = dispatcher.dispatch_command(request.payload, tenant_id)
            await run_with_processing_lease(operation, ownership)
            await mark_completed(ownership)
        except Exception as exc:
            await mark_failed(ownership, redact_text(str(exc), max_chars=512))
            raise


async def _linked_principal_id(
    tenant_id: str, request: SlackTurnJob, *, session: AsyncSession | None = None
) -> str | None:

    if request.kind == "command":
        command = SlackCommand.model_validate(request.payload)
        team_id, user_id = command.team_id, command.user_id
    elif request.kind == "event":
        turn = normalize_slack_event(request.payload)
        if turn is None:
            raise ValueError("Slack job does not contain a supported event.")
        team_id, user_id = turn.team_id, turn.user_id
    else:
        action = normalize_regenerate_action(request.payload) or normalize_registered_action(request.payload)
        if action is None:
            raise ValueError("Slack job does not contain a supported action.")
        if isinstance(action, SlackMessageAction):
            team_id, user_id = action.team_id, action.user_id
        else:
            team_id, user_id = action.target.team_id, action.clicked_by_user_id
    if user_id is None:
        return None
    link = await get_slack_integration_service(request.bot_id).find_user_link_by_slack_user(
        tenant_id=tenant_id,
        slack_team_id=team_id,
        slack_user_id=user_id,
        session=session,
    )
    return str(link.principal_id) if link is not None else None
