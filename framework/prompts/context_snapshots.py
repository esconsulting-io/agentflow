"""Helpers for passing prebuilt prompt-context snapshots to agents."""

from collections.abc import Iterable
from typing import Any


def _context_snapshot_keys(agent: Any, fallback_id: str | None = None) -> list[str]:
    """Return snapshot entries keyed the same way PromptMixin reads them."""
    keys: list[str] = []
    for candidate in (getattr(agent, "_db_agent_id", None), getattr(agent, "name", None), fallback_id):
        if isinstance(candidate, str) and candidate.strip() and candidate not in keys:
            keys.append(candidate)
    return keys


def _copy_snapshot(snapshot: Any) -> Any:
    return dict(snapshot) if isinstance(snapshot, dict) else snapshot


def build_context_snapshot_map(
    agent: Any,
    fallback_id: str,
    snapshot: Any,
    *,
    registered_agent_snapshots: Iterable[tuple[Any, str | None, Any]] | None = None,
) -> dict[str, Any]:
    """Return prebuilt prompt-context snapshots keyed for root and registered child agents."""
    snapshot_map = {key: _copy_snapshot(snapshot) for key in _context_snapshot_keys(agent, fallback_id)}
    for child_agent, child_fallback_id, child_snapshot in registered_agent_snapshots or ():
        for key in _context_snapshot_keys(child_agent, child_fallback_id):
            snapshot_map[key] = _copy_snapshot(child_snapshot)
    return snapshot_map
