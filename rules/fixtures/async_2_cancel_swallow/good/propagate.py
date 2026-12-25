# path: agentflow_core/streaming/example_middleware.py
import asyncio


async def persist(write, logger) -> None:
    try:
        await write()
    except asyncio.CancelledError:
        logger.warning("Persist cancelled")
        raise
    except ValueError as e:
        logger.warning(f"Failed to persist: {e}")


async def forward(source, queue) -> None:
    # The exception is handed to the consumer, which re-raises it on its side of the task boundary.
    try:
        async for item in source:
            await queue.put(item)
    except asyncio.CancelledError as exc:
        await queue.put(exc)


async def deferred(step) -> None:
    pending: asyncio.CancelledError | None = None
    try:
        await step()
    except asyncio.CancelledError as exc:
        pending = exc
    if pending is not None:
        raise pending


async def mixed_is_another_rule(step, logger) -> None:
    # ASYNC-2/cancelled-with-others owns tuples, BaseException and bare except.
    try:
        await step()
    except (asyncio.CancelledError, ValueError):
        logger.warning("failed")


async def release(claim, finish, logger) -> None:
    try:
        await claim()
    except (asyncio.CancelledError, Exception):
        try:
            await finish()
        except (asyncio.CancelledError, Exception):  # the outer handler re-raises the original failure
            logger.warning("release interrupted")
        raise


def sync_callback(future) -> None:
    try:
        future.result()
    except asyncio.CancelledError:
        return
