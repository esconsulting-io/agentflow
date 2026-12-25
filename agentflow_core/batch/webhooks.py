"""Batch job completion webhooks: SSRF-checked, HMAC-signed, retried POSTs of a job's terminal status."""

import asyncio
import hashlib
import hmac
import json

import aiohttp

from agentflow_core.batch.job_store import get_status
from agentflow_core.batch.models import CompletionRequest
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    assert_url_fetch_allowed,
)
from agentflow_core.utils.http_client import create_http_session

logger = get_logger()

WEBHOOK_TIMEOUT_SECONDS = 10.0
_WEBHOOK_REDIRECT_STATUSES = {301, 302, 303, 307, 308}


async def deliver_batch_webhook(
    *,
    job_id: str,
    request: CompletionRequest,
    status: str,
    tenant_id: str | None,
) -> None:
    """POST the job's ``status`` to ``request.webhook_url``; best effort, so failures are logged, never raised.

    The URL must pass the SSRF guard and resolves through the public-network resolver; redirects are refused. With a
    ``webhook_secret`` the body carries an ``X-AgentFlow-Signature: sha256=<hmac>`` header. Up to three attempts.
    """
    if not request.webhook_url:
        return
    try:
        webhook_url = await assert_url_fetch_allowed(request.webhook_url)
    except UnsafeUrlError as exc:
        logger.error(
            "Batch webhook URL rejected",
            data={"job_id": job_id, "tenant_id": tenant_id, "error": str(exc)},
            event="batch_job.webhook_url_rejected",
        )
        return

    job = await get_status(job_id)
    payload = {
        "id": job_id,
        "status": status,
        "progress": {
            "processed": job.get("processed_items") if job else None,
            "total": job.get("total_items") if job else None,
        },
        "error": job.get("error") if job else None,
        "metadata": {"operation": request.operation, "tenant_id": tenant_id},
    }
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "AgentFlow-Batch-Webhook"}
    if request.webhook_secret:
        digest = hmac.new(request.webhook_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-AgentFlow-Signature"] = f"sha256={digest}"

    # Resolver/connector/session are hoisted outside the retry loop so we
    # don't allocate a fresh DNS resolver, TCP connector, and HTTP session
    # per attempt. aiohttp marks user-supplied resolvers as
    # `_resolver_owner = False` and won't close them when the connector
    # closes, so we own that lifecycle explicitly via `try/finally`.
    resolver = PublicNetworkResolver()
    try:
        connector = aiohttp.TCPConnector(resolver=resolver)
        timeout = aiohttp.ClientTimeout(total=WEBHOOK_TIMEOUT_SECONDS)
        async with create_http_session(connector=connector, timeout=timeout) as session:
            for attempt in range(3):
                try:
                    async with session.post(
                        webhook_url,
                        data=body,
                        headers=headers,
                        allow_redirects=False,
                    ) as response:
                        if response.status in _WEBHOOK_REDIRECT_STATUSES:
                            # Redirects to follow-on hosts bypass our SSRF
                            # guard, so we surface them as a non-retryable
                            # configuration error — retrying just hits the
                            # same redirect 302 -> 302 -> 302.
                            logger.error(
                                "Batch webhook redirect rejected",
                                data={"job_id": job_id, "status": response.status},
                                event="batch_job.webhook_redirect_rejected",
                            )
                            return
                        response.raise_for_status()
                        return
                except Exception as exc:  # noqa: BLE001 - webhook delivery is best-effort and retried
                    logger.warning(
                        "Batch webhook delivery failed",
                        data={"job_id": job_id, "attempt": attempt + 1, "error": str(exc)},
                        event="batch_job.webhook_delivery_failed",
                        exc_info=True,
                    )
                    if attempt < 2:
                        await asyncio.sleep(2**attempt)
    finally:
        await resolver.close()
