# path: agentflow_core/workers/example.py
from agentflow_core.domain_errors import DomainOperationError
from agentflow_core.logging import get_logger
from agentflow_core.security.redaction import redact_text

logger = get_logger(__name__)


async def authored_message_with_data(cache, key):
    try:
        return await cache.get(key)
    except ConnectionError as exc:
        logger.warning(
            "Cache read failed",
            event="cache.read_failed",
            data={"key": key, "error_type": type(exc).__name__, "error": redact_text(str(exc), max_chars=500)},
        )


async def fixed_message_with_exc_info(client):
    try:
        return await client.send()
    except OSError:
        logger.error("Send failed", event="client.send_failed", exc_info=True)


async def redacted_interpolation(client):
    try:
        return await client.send()
    except OSError as exc:
        logger.warning(f"Send failed: {redact_text(str(exc))}", event="client.send_failed")


async def local_redactor_wrapper(client):
    try:
        return await client.send()
    except OSError as exc:
        logger.warning(f"Send failed: {_redact_provider_diagnostic(exc)}", event="client.send_failed")


async def structured_fields_only(client):
    try:
        return await client.send()
    except ProviderError as exc:
        status = sqlstate(exc)
        logger.warning(
            f"Provider failed with {exc.status_code} ({type(exc).__name__}, {status})", event="client.provider_failed"
        )


async def domain_error_message_is_authored(service):
    try:
        return await service.run()
    except DomainOperationError as exc:
        logger.info(f"Operation refused: {exc}", event="service.refused")


async def exception_text_outside_the_message(job):
    try:
        await job.run()
    except RuntimeError as exc:
        logger.error("Job failed", event="job.failed", data={"error": redact_text(str(exc))}, exc_info=exc)


def _redact_provider_diagnostic(error: BaseException) -> str:
    return redact_text(str(error))


def sqlstate(error: BaseException) -> str:
    return getattr(error, "sqlstate", "")


class ProviderError(Exception):
    status_code = 502
