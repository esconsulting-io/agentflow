"""Shared helpers for filesystem content layout and exact agent-name lists."""

from __future__ import annotations

import re

_NUMERIC_PREFIX = re.compile(r"^(\d+)-(.+)$")


def split_order_prefix(folder_name: str) -> tuple[str, int | None]:
    """Split a ``N-<name>`` folder into ``(canonical_name, order)``.

    Folders without a numeric prefix return ``(folder_name, None)``. Prompt
    discovery uses ``order`` to pin the render sequence of blocks; skills
    ignore it but still strip the prefix so folders can be renamed for
    display order without breaking the canonical name the registry keys on.
    """
    match = _NUMERIC_PREFIX.match(folder_name)
    if not match:
        return folder_name, None
    return match.group(2), int(match.group(1))


def validate_agent_names(
    agent: str | list[str] | None,
    *,
    field_name: str = "agents",
    allow_single: bool = False,
) -> list[str]:
    """Validate an exact agent-name list.

    ``None`` means "not scoped." Callers with an intentionally singular
    decorator API, such as ``@tool(agent="MainAgent")``, may opt into accepting
    one exact string via ``allow_single``.
    """
    if agent is None:
        return []
    if isinstance(agent, str):
        if not allow_single:
            raise TypeError(f"{field_name} must be list[str] | None; got str")
        _validate_agent_name(agent, field_name=f"{field_name}")
        return [agent]
    if isinstance(agent, list):
        validated: list[str] = []
        seen: set[str] = set()
        for index, item in enumerate(agent):
            if not isinstance(item, str):
                raise TypeError(
                    f"{field_name} list entries must be strings; item {index} has type {type(item).__name__}"
                )
            _validate_agent_name(item, field_name=f"{field_name}[{index}]")
            if item in seen:
                raise ValueError(f"{field_name} contains duplicate agent name {item!r}")
            seen.add(item)
            validated.append(item)
        return validated
    raise TypeError(f"{field_name} must be str | list[str] | None, got {type(agent).__name__}")


def _validate_agent_name(agent_name: str, *, field_name: str) -> None:
    if not agent_name:
        raise ValueError(f"{field_name} cannot be blank")
    if agent_name != agent_name.strip():
        raise ValueError(f"{field_name} cannot contain leading or trailing whitespace")


__all__ = ["split_order_prefix", "validate_agent_names"]
