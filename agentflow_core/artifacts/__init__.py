"""Artifact types: the ``@artifact`` authoring API and the tenant artifact-type catalog."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agentflow_core.artifacts.action_specs import (
        ContentEditAction as ContentEditAction,
        EventAction as EventAction,
        StateAction as StateAction,
        ToolAction as ToolAction,
    )
    from agentflow_core.artifacts.catalog import (
        Artifact as Artifact,
        derive_status as derive_status,
        get_artifact as get_artifact,
        list_artifacts as list_artifacts,
    )
    from agentflow_core.artifacts.defaults import (
        ArtifactBackendActionRoute as ArtifactBackendActionRoute,
        ArtifactViewDefinition as ArtifactViewDefinition,
        EditableContentView as EditableContentView,
        ProgressPhrase as ProgressPhrase,
        is_llm_authored_artifact_type as is_llm_authored_artifact_type,
    )
    from agentflow_core.artifacts.preview import (
        compute_artifact_preview as compute_artifact_preview,
        validate_preview as validate_preview,
    )
    from agentflow_core.artifacts.specs import (
        ArtifactStateValidationError as ArtifactStateValidationError,
        artifact as artifact,
        get_artifact_tool_action_config as get_artifact_tool_action_config,
        get_content_schema as get_content_schema,
        get_event_action_triggers_follow_up as get_event_action_triggers_follow_up,
        get_event_actions as get_event_actions,
        get_event_schema as get_event_schema,
        get_state_schema as get_state_schema,
        normalize_artifact_content as normalize_artifact_content,
        normalize_artifact_state as normalize_artifact_state,
    )

# PEP 562 lazy facade: importing a submodule (e.g. ``framework.artifacts.json_contract``) must not load
# the catalog/defaults/specs stack, which reaches content discovery and the extension loader.
_EXPORT_MODULES: dict[str, str] = {
    **dict.fromkeys(
        [
            "ContentEditAction",
            "EventAction",
            "StateAction",
            "ToolAction",
        ],
        "agentflow_core.artifacts.action_specs",
    ),
    **dict.fromkeys(
        [
            "Artifact",
            "derive_status",
            "get_artifact",
            "list_artifacts",
        ],
        "agentflow_core.artifacts.catalog",
    ),
    **dict.fromkeys(
        [
            "ArtifactBackendActionRoute",
            "ArtifactViewDefinition",
            "EditableContentView",
            "ProgressPhrase",
            "is_llm_authored_artifact_type",
        ],
        "agentflow_core.artifacts.defaults",
    ),
    **dict.fromkeys(
        [
            "compute_artifact_preview",
            "validate_preview",
        ],
        "agentflow_core.artifacts.preview",
    ),
    **dict.fromkeys(
        [
            "ArtifactStateValidationError",
            "artifact",
            "get_artifact_tool_action_config",
            "get_content_schema",
            "get_event_action_triggers_follow_up",
            "get_event_actions",
            "get_event_schema",
            "get_state_schema",
            "normalize_artifact_content",
            "normalize_artifact_state",
        ],
        "agentflow_core.artifacts.specs",
    ),
}

__all__ = [
    "ContentEditAction",
    "EventAction",
    "StateAction",
    "ToolAction",
    "Artifact",
    "derive_status",
    "get_artifact",
    "list_artifacts",
    "ArtifactBackendActionRoute",
    "ArtifactViewDefinition",
    "EditableContentView",
    "ProgressPhrase",
    "is_llm_authored_artifact_type",
    "compute_artifact_preview",
    "validate_preview",
    "ArtifactStateValidationError",
    "artifact",
    "get_artifact_tool_action_config",
    "get_content_schema",
    "get_event_action_triggers_follow_up",
    "get_event_actions",
    "get_event_schema",
    "get_state_schema",
    "normalize_artifact_content",
    "normalize_artifact_state",
]


def __getattr__(name: str) -> Any:
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
