# path: agentflow_core/services/example_singletons.py
import asyncio
import threading

_lock = threading.Lock()
_async_lock = asyncio.Lock()
_executor = None
_engine = None
_started = False


def get_executor(factory):
    global _executor  # allow[ASYNC-3/module-global-state:process-singleton]: one pool per process; reset=shutdown
    with _lock:
        if _executor is None:
            _executor = factory()
        return _executor


async def get_engine(factory):
    # allow[ASYNC-3/module-global-state:process-singleton]: created under a lock; reset=shutdown
    global _engine
    async with _async_lock:
        if _engine is None:
            _engine = await factory()
    return _engine


async def shutdown():
    # allow[ASYNC-3/module-global-state:process-singleton]: the reset hook itself; reset=shutdown
    global _executor, _engine, _started
    executor, _executor = _executor, None
    _engine = None
    _started = False
    if executor is not None:
        executor.shutdown()
