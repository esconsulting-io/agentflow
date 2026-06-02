"""Generated, dev-facing manifests for code-owned artifact types."""

from __future__ import annotations

from typing import Any

from framework.artifacts.action_metadata import resolve_artifact_action_surface
from framework.artifacts.defaults import _DEFAULTS, load_artifact_defaults
from framework.artifacts.specs import (
    get_content_schema,
    get_state_schema,
)
from framework.artifacts.summarizers import _SUMMARIZERS


def artifact_manifest(type_name: str) -> dict[str, Any] | None:
    """Return the generated manifest for one registered artifact type."""
    if type_name not in _DEFAULTS:
        load_artifact_defaults()
    default = _DEFAULTS.get(type_name)
    if default is None:
        return None

    action_surface = resolve_artifact_action_surface(type_name, default.actions, backend_mode="replace")
    state_actions = tuple(default.actions or ())
    event_actions = action_surface.event_actions
    backend_actions = action_surface.backend_actions

    state_schema = get_state_schema(type_name)
    content_schema = get_content_schema(type_name)
    return {
        "type": default.name,
        "display": default.label,
        "description": default.description,
        "icon": default.icon,
        "actions": list(action_surface.action_names),
        "action_metadata": action_surface.action_metadata,
        "state": state_schema.model_json_schema() if state_schema is not None else {},
        "content": content_schema.model_json_schema() if content_schema is not None else {},
        "preview": default.summarizer_name in _SUMMARIZERS,
        "routes": {
            "state": bool(state_actions),
            "event": bool(event_actions),
            "backend": {
                action_name: action_surface.backend_action_routes[action_name]
                for action_name in backend_actions
                if action_name in action_surface.backend_action_routes
            },
        },
    }


def artifact_manifests() -> list[dict[str, Any]]:
    """Return manifests for every discovered base/framework/extension artifact."""
    load_artifact_defaults()
    return [manifest for type_name in sorted(_DEFAULTS) if (manifest := artifact_manifest(type_name)) is not None]


__all__ = ["artifact_manifest", "artifact_manifests"]
