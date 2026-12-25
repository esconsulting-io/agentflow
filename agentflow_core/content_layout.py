"""Shared helpers for filesystem content layout and exact agent-name lists."""

from __future__ import annotations

from pathlib import Path
import re

from agentflow_core.utils.validation import validate_unique_string_list

_NUMERIC_PREFIX = re.compile(r"^(\d+)-(.+)$")


def is_bytecode_only_directory(directory: Path) -> bool:
    """Recognize an uninstall/move residue, never an empty or malformed definition."""
    entries = tuple(directory.iterdir())
    return bool(entries) and all(
        entry.name == "__pycache__"
        and entry.is_dir()
        and all(child.is_file() and child.suffix == ".pyc" for child in entry.iterdir())
        for entry in entries
    )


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
    agents: object,
    *,
    field_name: str = "agents",
    allow_single: bool = False,
) -> list[str]:
    """Validate an exact agent-name list.

    ``None`` means "not scoped." Callers with an intentionally singular API may
    opt into accepting one exact string via ``allow_single``.
    """
    if agents is None:
        return []
    accepted = "str | list[str] | None" if allow_single else "list[str] | None"
    if isinstance(agents, str) and allow_single:
        agents = [agents]
    if not isinstance(agents, list):
        raise ValueError(f"{field_name} must be {accepted}; got {type(agents).__name__}")
    return validate_unique_string_list(
        agents, list_label=field_name, item_label=f"{field_name} entry", error=ValueError
    )


__all__ = ["is_bytecode_only_directory", "split_order_prefix", "validate_agent_names"]
