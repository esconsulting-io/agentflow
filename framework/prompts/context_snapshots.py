"""Helpers for passing prebuilt prompt-context snapshots to agents.

Snapshots are built for the root agent only. A sub-agent must not be given one:
``_prepare_request_context`` consumes a snapshot as the *complete* set of its
registry blocks, so publishing the preloadable subset would silently drop the
real-time and per-user blocks the sub-agent still needs. Publishing a complete
one would mean a full per-sub-agent build during preparation, for sub-agents
the turn may never invoke. Sub-agents get a warm registry instead — see
``_warm_sub_agent_prompt_blocks``.
"""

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


def build_context_snapshot_map(agent: Any, fallback_id: str, snapshot: Any) -> dict[str, Any]:
    """Return the prebuilt prompt-context snapshot keyed every way the mixin reads it."""
    return {key: _copy_snapshot(snapshot) for key in _context_snapshot_keys(agent, fallback_id)}
