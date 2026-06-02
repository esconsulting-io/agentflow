"""Frontend-facing artifact action metadata helpers."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.specs import get_event_action_triggers_follow_up, get_event_actions

ArtifactActionRoute = Literal["state", "event", "backend"]
BackendActionMode = Literal["append", "replace"]
BackendRouteMetadata = dict[str, dict[str, Any]]

_BACKEND_ACTION_ROUTE_METADATA: dict[str, BackendRouteMetadata] = {
    "draft_scheduled_task": {
        "upsert": {"method": "POST", "path": "/artifacts/{artifact_id}/scheduled-task"},
        "pause": {
            "method": "POST",
            "path": "/artifacts/{artifact_id}/scheduled-task/active",
            "payload": {"active": False},
        },
        "resume": {
            "method": "POST",
            "path": "/artifacts/{artifact_id}/scheduled-task/active",
            "payload": {"active": True},
        },
        "delete": {"method": "DELETE", "path": "/artifacts/{artifact_id}/scheduled-task"},
    },
    "draft_agent_automation": {
        "create": {"method": "POST", "path": "/artifacts/{artifact_id}/agent-automation"},
        "pause": {
            "method": "POST",
            "path": "/artifacts/{artifact_id}/agent-automation/active",
            "payload": {"active": False},
        },
        "resume": {
            "method": "POST",
            "path": "/artifacts/{artifact_id}/agent-automation/active",
            "payload": {"active": True},
        },
        "delete": {"method": "DELETE", "path": "/artifacts/{artifact_id}/agent-automation"},
    },
    "podcast_episode": {
        "regenerate": {"method": "POST", "path": "/artifacts/{artifact_id}/podcast-episode/regenerate"},
    },
}


@dataclass(frozen=True, slots=True)
class ArtifactActionSurface:
    """Resolved action surface for an artifact type."""

    actions: dict[str, str | None]
    action_names: tuple[str, ...]
    action_metadata: dict[str, dict[str, Any]]
    state_actions: dict[str, str | None]
    event_actions: tuple[str, ...]
    backend_actions: tuple[str, ...]
    backend_action_routes: BackendRouteMetadata


def resolve_artifact_action_surface(
    type_name: str,
    state_actions: Mapping[str, str | None] | None = None,
    *,
    backend_mode: BackendActionMode = "append",
) -> ArtifactActionSurface:
    """Return the full code + DB action surface for an artifact type.

    ``artifacts.actions`` stores only state-transition actions. Event actions and
    specialized backend actions are registered in code, so catalog endpoints must
    merge both sources before returning data to settings/sidebar consumers.
    """
    default = get_artifact_default(type_name)
    if state_actions is not None:
        resolved_state_actions = dict(state_actions)
    else:
        resolved_state_actions = dict(default.actions) if default else {}

    event_actions = tuple(sorted(get_event_actions(type_name)))
    backend_actions = tuple(default.backend_actions) if default else ()
    backend_action_routes = backend_action_route_metadata_for(type_name)

    include_state_and_events = backend_mode == "append" or not backend_actions
    action_names: list[str] = []
    action_metadata: dict[str, dict[str, Any]] = {}
    actions: dict[str, str | None] = {}

    if include_state_and_events:
        for action_name, timestamp_key in resolved_state_actions.items():
            _append_once(action_names, action_name)
            actions[action_name] = timestamp_key
            action_metadata[action_name] = {"route": "state", "triggers_follow_up": False}

        for action_name in event_actions:
            _append_once(action_names, action_name)
            actions.setdefault(action_name, None)
            action_metadata[action_name] = {
                "route": "event",
                "triggers_follow_up": get_event_action_triggers_follow_up(type_name, action_name),
            }

    for action_name in backend_actions:
        _append_once(action_names, action_name)
        actions[action_name] = None
        route_metadata = backend_action_routes.get(action_name)
        if route_metadata is None:
            raise ValueError(f"Missing backend action route metadata for {type_name}.{action_name}")
        metadata: dict[str, Any] = {"route": "backend", "triggers_follow_up": False}
        metadata.update(route_metadata)
        action_metadata[action_name] = metadata

    return ArtifactActionSurface(
        actions=actions,
        action_names=tuple(action_names),
        action_metadata=action_metadata,
        state_actions=resolved_state_actions,
        event_actions=event_actions,
        backend_actions=backend_actions,
        backend_action_routes=backend_action_routes,
    )


def _append_once(items: list[str], item: str) -> None:
    if item not in items:
        items.append(item)


def backend_action_route_metadata_for(type_name: str) -> BackendRouteMetadata:
    """Return client-facing backend action route metadata for a registered artifact type."""
    return deepcopy(_BACKEND_ACTION_ROUTE_METADATA.get(type_name, {}))


__all__ = [
    "ArtifactActionRoute",
    "ArtifactActionSurface",
    "BackendActionMode",
    "BackendRouteMetadata",
    "backend_action_route_metadata_for",
    "resolve_artifact_action_surface",
]
