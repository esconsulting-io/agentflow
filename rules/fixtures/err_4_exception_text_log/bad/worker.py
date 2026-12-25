# path: agentflow_core/workers/example.py
from agentflow_core.logging import get_logger

logger = get_logger(__name__)


async def f_string(cache, key):
    try:
        return await cache.get(key)
    except ConnectionError as e:
        logger.warning(f"Cache read failed for {key}: {e}")  # expect: ERR-4/exception-text-log


async def concatenated(client):
    try:
        return await client.send()
    except OSError as exc:
        logger.error("Send failed: " + str(exc), exc_info=True)  # expect: ERR-4/exception-text-log


async def text_attribute(client):
    try:
        return await client.send()
    except ProviderError as exc:
        self_logger = logger
        self_logger.info(f"Provider said {exc.response.text}")  # expect: ERR-4/exception-text-log


async def bare_name(job):
    try:
        await job.run()
    except Exception as exc:  # noqa: BLE001
        logger.exception(exc)  # expect: ERR-4/exception-text-log


async def through_a_local(job):
    try:
        await job.run()
    except RuntimeError as exc:
        reason = f"{type(exc).__name__}: {exc!r}"
        logger.debug(f"Job failed ({reason})")  # expect: ERR-4/exception-text-log


async def pydantic_errors(model, payload):
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        logger.warning(f"Invalid payload: {exc.errors()}", event="payload.invalid")  # expect: ERR-4/exception-text-log


class ProviderError(Exception):
    response = None


class ValidationError(Exception):
    def errors(self) -> list[dict]:
        return []
