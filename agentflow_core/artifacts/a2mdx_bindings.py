"""Linear scanning for A2MDX bindings, preserving literal characters in data keys."""

from collections.abc import Callable, Iterator
import re
from typing import Any

_WHOLE_BINDING = re.compile(r"\{\{([^}]++)\}\}")
# Returned by ``lookup_data_path`` for a path that names no data key.
MISSING = object()


def lookup_data_path(data: dict[str, Any], path: str) -> Any:
    """The value at a ``/key`` data path, or ``MISSING``. ``/`` names no key."""
    if not path.startswith("/") or len(path) == 1:
        return MISSING
    return data.get(path[1:], MISSING)


def match_binding(value: str) -> re.Match[str] | None:
    return _WHOLE_BINDING.fullmatch(value)


def iter_bindings(value: str) -> Iterator[re.Match[str]]:
    cursor = 0
    while (start := value.find("{{", cursor)) >= 0:
        end = value.find("}", start + 2)
        if end < 0:
            return
        if end > start + 2 and value.startswith("}}", end):
            match = _WHOLE_BINDING.match(value, start)
            assert match is not None
            yield match
            cursor = match.end()
        else:
            # Every opening before this unmatched closing brace would fail at
            # the same brace. Skip them together instead of rescanning the tail.
            cursor = end + 1


def replace_bindings(replace: Callable[[re.Match[str]], str], value: str) -> str:
    parts: list[str] = []
    cursor = 0
    for match in iter_bindings(value):
        parts.extend((value[cursor : match.start()], replace(match)))
        cursor = match.end()
    parts.append(value[cursor:])
    return "".join(parts)
