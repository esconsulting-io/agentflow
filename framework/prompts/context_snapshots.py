"""Helpers for passing prebuilt prompt-context snapshots to agents."""

from typing import Any


def build_context_snapshot_map(agent: Any, fallback_id: str, snapshot: Any) -> dict[str, Any]:
    """Return snapshot entries keyed the same way PromptMixin reads them."""
    keys: list[str] = []
    for candidate in (getattr(agent, "_db_agent_id", None), getattr(agent, "name", None), fallback_id):
        if isinstance(candidate, str) and candidate.strip() and candidate not in keys:
            keys.append(candidate)
    return {key: dict(snapshot) if isinstance(snapshot, dict) else snapshot for key in keys}
