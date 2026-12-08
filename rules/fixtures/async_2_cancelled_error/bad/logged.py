import asyncio
import logging

logger = logging.getLogger(__name__)


async def persist(work) -> None:
    try:
        await work()
    except (asyncio.CancelledError, ValueError) as e:  # expect: ASYNC-2/cancelled-with-others
        logger.warning(f"failed: {e}")


async def cleanup_without_reraise(work, release) -> None:
    try:
        await work()
    except Exception:
        try:
            await release()
        except BaseException:  # expect: ASYNC-2/cancelled-with-others
            pass
