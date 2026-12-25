# path: agentflow_core/services/example_singletons.py
import asyncio
import threading

_lock = threading.Lock()
_client = None
_pool = None
_cache = None
_engine = None
_session = None


def get_client(factory):
    global _client  # allow[ASYNC-3/module-global-state:process-singleton]: one per process  # expect: ASYNC-3/process-singleton-contract
    if _client is None:
        _client = factory()
    return _client


def get_pool(factory):
    # allow[ASYNC-3/module-global-state:process-singleton]: one per process; reset=close_everything  # expect: ASYNC-3/process-singleton-contract
    global _pool
    if _pool is None:
        _pool = factory()
    return _pool


def get_cache(factory):
    # allow[ASYNC-3/module-global-state:process-singleton]: one per process; reset=forget_cache  # expect: ASYNC-3/process-singleton-contract
    global _cache
    if _cache is None:
        _cache = factory()
    return _cache


def forget_cache():
    global _cache  # allow[ASYNC-3/module-global-state:process-singleton]: the reset hook; reset=forget_cache  # expect: ASYNC-3/process-singleton-contract
    _cache = {}


async def get_engine(factory):
    # allow[ASYNC-3/module-global-state:process-singleton]: one per process; reset=dispose_engine  # expect: ASYNC-3/process-singleton-contract
    global _engine
    if _engine is None:
        _engine = await factory()
    return _engine


async def dispose_engine():
    global _engine  # allow[ASYNC-3/module-global-state:process-singleton]: the reset hook; reset=dispose_engine
    engine, _engine = _engine, None
    if engine is not None:
        await engine.dispose()


# allow[ASYNC-3/module-global-state:process-singleton]: not a global statement; reset=dispose_engine  # expect: ASYNC-3/process-singleton-contract
SESSIONS = {}
