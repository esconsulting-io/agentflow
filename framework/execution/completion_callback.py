"""Durable batch completion notifications use the existing signed outbox transport."""

from typing import Any
from urllib.parse import urlparse

from config import settings
from framework.services import outbox_service
from framework.services.run_callback_delivery import RUN_CALLBACK_HANDLER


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
    from framework.batch.job_store import (  # noqa: PLC0415  # LAYER-1: job_store imports this module at load time
        parse_metadata_dict,
    )

    decoded = parse_metadata_dict(metadata)
    if decoded is None:
        return
    config = decoded.get("config")
    callback = config.get("completion_callback") if config is not None else None
    if callback is None:
        return
    await outbox_service.enqueue_outbox_in_session(
        session,
        RUN_CALLBACK_HANDLER,
        {
            "callback_url": callback["url"],
            "callback_secret_enc": callback["secret_enc"],
            "body": {
                "operation": decoded["operation"],
                "run_id": job_id,
                "message_id": callback["request_id"],
                "run_status": status,
            },
        },
    )
