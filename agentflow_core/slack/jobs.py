"""Queue Slack turns on the existing leased batch worker."""

from typing import Any

from agentflow_core.batch.job_store import (
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
)
from agentflow_core.database.connection import tenant_context
from agentflow_core.security.redaction import redact_text
from agentflow_core.slack.http_dispatcher import get_slack_http_dispatcher
from agentflow_core.slack.turn_job import SlackTurnJob, _linked_principal_id


async def process_slack_turn_job(*, job_id: str, tenant_id: str, request_payload: dict[str, Any]) -> None:

    async with tenant_context(tenant_id):
        ownership = await mark_processing(job_id)
        if ownership is None:
            return
        try:
            request = SlackTurnJob.model_validate(request_payload)
            if await _linked_principal_id(tenant_id, request) != request.linked_principal_id:
                raise ValueError("Slack user link changed after this request was accepted.")
            dispatcher = get_slack_http_dispatcher(request.bot_id)
            if request.kind == "peer":
                operation = dispatcher.dispatch_peer_reply(request.payload, tenant_id)
            elif request.kind == "event":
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
