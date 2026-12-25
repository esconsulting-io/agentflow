# path: agentflow_core/services/example_state.py
from contextvars import ContextVar

SUPPORTED = {"a", "b"}  # never mutated: a constant
DEFAULTS: dict[str, int] = {"limit": 10}
ORDER = ["first", "second"]

_ALIASES: dict[str, str] = {}
for _name in ORDER:  # filled while the module imports, read-only afterwards
    _ALIASES[_name.upper()] = _name

_current_tenant: ContextVar[str | None] = ContextVar("current_tenant", default=None)


class Registry:
    """State with an owner and a lifetime: created in the app lifespan and passed in."""

    def __init__(self) -> None:
        self._items: dict[str, str] = {}

    def add(self, key: str, value: str) -> None:
        self._items[key] = value


def build(keys: list[str]) -> dict[str, int]:
    SUPPORTED = set()  # a local of the same name shadows the module constant
    SUPPORTED.add("c")
    result = {}
    for key in keys:
        result[key] = DEFAULTS["limit"]
    return result


def lookup(name: str) -> str:
    return _ALIASES.get(name, name)
