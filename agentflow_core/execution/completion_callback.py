"""Durable batch completion notifications use the existing signed outbox transport."""

from typing import Any
from urllib.parse import urlparse

from sqlalchemy import event
from sqlalchemy.orm import Session

from agentflow_core import outbox_service
from agentflow_core.config.settings import settings
from agentflow_core.execution.run_callback_delivery import RUN_CALLBACK_HANDLER
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.utils.json_types import JsonObject


def validate_callback_url(url: str) -> None:
    parsed = urlparse(url)
    if not parsed.hostname:
        raise ValueError("'callback_url' must be an absolute URL with a host")
    allowed = {"https", "http"} if settings.AGENTFLOW_ALLOW_INSECURE_CALLBACK_URL else {"https"}
    if parsed.scheme not in allowed:
        raise ValueError(f"'callback_url' scheme must be one of: {', '.join(sorted(allowed))}")
    if parsed.username or parsed.password:
        raise ValueError("'callback_url' must not embed credentials")


async def enqueue_batch_completion(session: Any, job_id: str, metadata: Any, status: str) -> None:
    decoded = parse_metadata_dict(metadata)
    if decoded is None:
        return
    config = decoded.get("config")
    callback = config.get("completion_callback") if config is not None else None
    if callback is None:
        return
    payload: JsonObject = {
        "callback_url": callback["url"],
        "callback_secret_enc": callback["secret_enc"],
        "body": {
            "operation": decoded["operation"],
            "run_id": job_id,
            "message_id": callback["request_id"],
            "run_status": status,
        },
    }
    outbox_id = await outbox_service.enqueue_outbox_in_session(session, RUN_CALLBACK_HANDLER, payload)
    transaction = session.sync_session.get_transaction()

    def wake_after_commit(committed: Session) -> None:
        # A savepoint release is not a commit. The durable worker covers missed wakes.
        if committed.get_transaction() is transaction and not committed.in_nested_transaction():
            outbox_service.schedule_outbox_apply(outbox_id, RUN_CALLBACK_HANDLER, payload)

    event.listen(session.sync_session, "after_commit", wake_after_commit, once=True)
