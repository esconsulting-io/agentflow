# path: agentflow_core/services/example_state.py
from collections import OrderedDict, defaultdict

_client = None
_cache: dict[str, str] = {}  # expect: ASYNC-3/module-global-state
_seen = set()  # expect: ASYNC-3/module-global-state
_by_tenant = defaultdict(list)  # expect: ASYNC-3/module-global-state
_recent: OrderedDict[str, int] = OrderedDict()  # expect: ASYNC-3/module-global-state
_queue = []  # expect: ASYNC-3/module-global-state
_counts = {"hits": 0}  # expect: ASYNC-3/module-global-state


def get_client(factory):
    global _client  # expect: ASYNC-3/module-global-state
    if _client is None:
        _client = factory()
    return _client


def remember(key: str, value: str) -> None:
    _cache[key] = value
    _seen.add(key)
    _by_tenant[key].append(value)


def forget(key: str) -> None:
    del _recent[key]


def push(item) -> None:
    _queue.append(item)


def hit() -> None:
    _counts["hits"] += 1
