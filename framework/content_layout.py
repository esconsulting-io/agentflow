"""
Shared helpers for the filesystem content layout used by prompts and skills.
Keeps the ``N-<name>`` folder-prefix parser and the ``agents`` input
normalizer in one place so every content discovery path agrees on the same
rules.
"""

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


def normalize_agents(agent: str | list[str] | None) -> list[str]:
    """Normalize ``agent=`` / ``agents:`` input to a clean list of names.

    Accepts ``None``, an empty string, a single agent name, or a list of
    names. Whitespace is stripped; empty strings are dropped; duplicates
    collapse to the first occurrence. Any other type, including non-string
    list elements, raises ``TypeError`` so YAML-frontmatter typos fail loudly
    at parse time rather than producing a silently-empty list.

    Prompt registrations (``@prompt_block``, ``static_block``) reject the
    single-string form at their API boundary; this helper still accepts it
    for ``@tool`` / ``@artifact`` callsites that pre-date the list-only
    convention.

    Single normalization used by ``@prompt_block``, ``@artifact``,
    ``static_block``, ``@tool``, and YAML-frontmatter discovery — one
    function prevents subtle divergence in what each registration accepts.
    """
    if agent is None or agent == "":
        return []
    if isinstance(agent, str):
        name = agent.strip()
        return [name] if name else []
    if isinstance(agent, list):
        names: list[str] = []
        for index, item in enumerate(agent):
            if not isinstance(item, str):
                raise TypeError(f"agent list entries must be strings; item {index} has type {type(item).__name__}")
            name = item.strip()
            if name:
                names.append(name)
        return list(dict.fromkeys(names))
    raise TypeError(f"agent must be str | list[str] | None, got {type(agent).__name__}")


__all__ = ["normalize_agents", "split_order_prefix"]
