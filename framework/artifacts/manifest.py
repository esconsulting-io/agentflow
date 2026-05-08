"""Generated, dev-facing manifests for code-owned artifact types."""

from __future__ import annotations

from typing import Any

from framework.artifacts.defaults import _DEFAULTS, load_artifact_defaults
from framework.artifacts.specs import (
    get_content_schema,
    get_event_action_triggers_follow_up,
    get_event_actions,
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

    state_actions = tuple(default.actions or ())
    event_actions = tuple(sorted(get_event_actions(type_name)))
    backend_actions = tuple(default.backend_actions)
    if backend_actions:
        actions = list(backend_actions)
        action_metadata = {
            action_name: {"route": "backend", "triggers_follow_up": False} for action_name in backend_actions
        }
    else:
        actions = [*state_actions, *event_actions]
        action_metadata = {
            action_name: {"route": "state", "triggers_follow_up": False} for action_name in state_actions
        }
        action_metadata.update(
            {
                action_name: {
                    "route": "event",
                    "triggers_follow_up": get_event_action_triggers_follow_up(type_name, action_name),
                }
                for action_name in event_actions
            }
        )

    state_schema = get_state_schema(type_name)
    content_schema = get_content_schema(type_name)
    return {
        "type": default.name,
        "display": default.label,
        "description": default.description,
        "icon": default.icon,
        "actions": actions,
        "action_metadata": action_metadata,
        "state": state_schema.model_json_schema() if state_schema is not None else {},
        "content": content_schema.model_json_schema() if content_schema is not None else {},
        "preview": default.summarizer_name in _SUMMARIZERS,
        "routes": {
            "state": bool(state_actions),
            "event": bool(event_actions),
            "backend": list(backend_actions),
        },
    }


def artifact_manifests() -> list[dict[str, Any]]:
    """Return manifests for every discovered framework/customer artifact."""
    load_artifact_defaults()
    return [manifest for type_name in sorted(_DEFAULTS) if (manifest := artifact_manifest(type_name)) is not None]


__all__ = ["artifact_manifest", "artifact_manifests"]
