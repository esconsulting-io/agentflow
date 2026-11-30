"""Public artifact authoring contracts."""

from framework.artifacts import (
    ArtifactBackendActionRoute,
    ProgressPhrase,
    StateAction,
    ToolAction,
    artifact,
)
from framework.artifacts.action_specs import EventAction
from framework.artifacts.catalog import Artifact, get_artifact as _get_artifact, list_artifacts as _list_artifacts
from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.message_attachments import MessageAttachmentContent


async def get_artifact(
    id_or_name: str, *, include_unavailable: bool = False, include_archived: bool = False
) -> Artifact | None:
    """Read an artifact type within the current tenant and catalog-owner authority."""
    from framework.database.connection import get_database

    return await _get_artifact(
        await get_database(), id_or_name, include_unavailable=include_unavailable, include_archived=include_archived
    )


async def list_artifacts(
    *,
    agent_id: str | None = None,
    scope: list[str] | None = None,
    include_unavailable: bool = False,
    include_archived: bool = False,
    include_body: bool = True,
    names: list[str] | None = None,
) -> list[Artifact]:
    """Read the current tenant's artifact catalog, intersecting agent and invocation scope."""
    from framework.database.connection import get_database

    return await _list_artifacts(
        db=await get_database(),
        agent_id=agent_id,
        scope=scope,
        include_unavailable=include_unavailable,
        include_archived=include_archived,
        include_body=include_body,
        names=names,
    )


def get_registered_artifact_teaching_body(artifact_type: str) -> str:
    """Read the composed code-owned teaching text when building offline fixtures."""
    default = get_artifact_default(artifact_type)
    if default is None or not default.body.strip():
        raise ValueError(f"Missing teaching body for artifact type {artifact_type!r}")
    return default.body


__all__ = [
    "Artifact",
    "ArtifactBackendActionRoute",
    "EventAction",
    "MessageAttachmentContent",
    "ProgressPhrase",
    "StateAction",
    "ToolAction",
    "artifact",
    "get_artifact",
    "get_registered_artifact_teaching_body",
    "list_artifacts",
]
