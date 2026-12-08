import asyncio


async def producer(queue: asyncio.Queue, work) -> None:
    try:
        await work()
    except BaseException as exc:
        await queue.put(exc)


async def collect(failures: list, index: int, work) -> None:
    try:
        await work()
    except BaseException as exc:
        failures.append((index, exc))


async def stored(work) -> BaseException | None:
    input_error = None
    try:
        await work()
    except (asyncio.CancelledError, RuntimeError) as exc:
        input_error = exc
    return input_error


async def cleanup_while_unwinding(work, release) -> None:
    try:
        await work()
    except BaseException:
        try:
            await release()
        except (asyncio.CancelledError, Exception):
            pass
        raise
