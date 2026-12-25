"""Generated, dev-facing manifests for code-owned artifact types."""

from __future__ import annotations

from typing import Any

from agentflow_core.artifacts.action_metadata import resolve_artifact_action_surface
from agentflow_core.artifacts.defaults import get_artifact_default, load_artifact_defaults
from agentflow_core.artifacts.specs import get_content_schema, get_state_schema
from agentflow_core.artifacts.summarizers import is_registered


def artifact_manifest(name: str) -> dict[str, Any] | None:
    """Return the generated manifest for one registered artifact type."""
    default = get_artifact_default(name)
    if default is None:
        return None

    action_surface = resolve_artifact_action_surface(name, default.actions, backend_mode="replace")

    state_schema = get_state_schema(name)
    content_schema = get_content_schema(name)
    return {
        "type": default.name,
        "display": default.label,
        "description": default.description,
        "icon": default.icon,
        "actions": list(action_surface.action_names),
        "action_metadata": action_surface.action_metadata,
        "state": state_schema.model_json_schema() if state_schema is not None else {},
        "content": content_schema.model_json_schema() if content_schema is not None else {},
        "preview": default.summarizer_name is not None and is_registered(default.summarizer_name),
        "routes": {
            "state": bool(default.actions),
            "event": bool(action_surface.event_actions),
            "backend": {
                action_name: action_surface.backend_action_routes[action_name]
                for action_name in action_surface.backend_actions
                if action_name in action_surface.backend_action_routes
            },
        },
    }


def artifact_manifests() -> list[dict[str, Any]]:
    """Return manifests for every discovered base/framework/extension artifact."""
    names = sorted(default.name for default in load_artifact_defaults())
    return [manifest for name in names if (manifest := artifact_manifest(name)) is not None]


__all__ = ["artifact_manifest", "artifact_manifests"]
