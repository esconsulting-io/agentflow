"""Declarative registration for specialized artifact action routes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, Body, Depends, Path
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.endpoints import (
    _artifact_agent_automation as _agent_auto,
    _artifact_podcast_episode as _podcast,
    _artifact_scheduled_task as _sched,
)
from app.middleware.auth0_middleware import Auth0User, get_current_user, security
from framework.artifacts.action_metadata import backend_action_route_metadata_for


@dataclass(frozen=True, slots=True)
class ArtifactActionRoute:
    artifact_type: str
    action_names: tuple[str, ...]
    method: Literal["POST", "DELETE"]
    path: str
    endpoint: Callable
    response_model: type[BaseModel]
    summary: str


def _route_from_metadata(
    *,
    artifact_type: str,
    action_names: tuple[str, ...],
    endpoint: Callable,
    response_model: type[BaseModel],
    summary: str,
) -> ArtifactActionRoute:
    route_metadata = backend_action_route_metadata_for(artifact_type)
    first = route_metadata.get(action_names[0])
    if first is None:
        raise RuntimeError(f"Missing backend action route metadata for {artifact_type}.{action_names[0]}")

    method = first.get("method")
    full_path = first.get("path")
    if method not in {"POST", "DELETE"} or not isinstance(full_path, str) or not full_path.startswith("/artifacts/"):
        raise RuntimeError(f"Invalid backend action route metadata for {artifact_type}.{action_names[0]}")

    for action_name in action_names[1:]:
        metadata = route_metadata.get(action_name)
        if metadata is None:
            raise RuntimeError(f"Missing backend action route metadata for {artifact_type}.{action_name}")
        if metadata.get("method") != method or metadata.get("path") != full_path:
            raise RuntimeError(f"Backend action route metadata mismatch for {artifact_type}.{action_name}")

    return ArtifactActionRoute(
        artifact_type=artifact_type,
        action_names=action_names,
        method=method,
        path=full_path.removeprefix("/artifacts"),
        endpoint=endpoint,
        response_model=response_model,
        summary=summary,
    )


async def upsert_scheduled_task_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _sched.UpsertScheduledTaskFromArtifactRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _sched.ScheduledTaskFromArtifactResponse:
    """Create or update a scheduled task from a draft_scheduled_task artifact."""
    from app.endpoints import artifacts

    return await _sched.upsert_scheduled_task(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def toggle_scheduled_task_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _sched.ToggleScheduledTaskActiveRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _sched.ScheduledTaskFromArtifactResponse:
    """Toggle scheduled task active state from a draft_scheduled_task artifact."""
    from app.endpoints import artifacts

    return await _sched.toggle_scheduled_task(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def delete_scheduled_task_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _sched.ScheduledTaskFromArtifactResponse:
    """Delete a scheduled task from a draft_scheduled_task artifact."""
    from app.endpoints import artifacts

    return await _sched.delete_scheduled_task(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def create_agent_automation_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _agent_auto.CreateAgentAutomationFromArtifactRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _agent_auto.AgentAutomationFromArtifactResponse:
    """Create an Agent Playbook automation from a draft_agent_automation artifact."""
    from app.endpoints import artifacts

    return await _agent_auto.create_agent_automation(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def toggle_agent_automation_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _agent_auto.ToggleAgentAutomationActiveRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _agent_auto.AgentAutomationFromArtifactResponse:
    """Toggle an Agent Playbook automation active state from its artifact."""
    from app.endpoints import artifacts

    return await _agent_auto.toggle_agent_automation(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def delete_agent_automation_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _agent_auto.AgentAutomationFromArtifactResponse:
    """Delete an Agent Playbook automation from its artifact."""
    from app.endpoints import artifacts

    return await _agent_auto.delete_agent_automation(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def regenerate_podcast_episode_audio_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _podcast.RegeneratePodcastEpisodeAudioRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
) -> _podcast.RegeneratePodcastEpisodeAudioResponse:
    """Regenerate a podcast_episode artifact's MP3 from its transcript."""
    from app.endpoints import artifacts

    return await _podcast.regenerate_podcast_episode_audio(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        require_artifact=artifacts._require_artifact,
    )


ARTIFACT_ACTION_ROUTES: tuple[ArtifactActionRoute, ...] = (
    _route_from_metadata(
        artifact_type="draft_scheduled_task",
        action_names=("upsert",),
        endpoint=upsert_scheduled_task_from_artifact,
        response_model=_sched.ScheduledTaskFromArtifactResponse,
        summary="Create or update a scheduled task from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="draft_scheduled_task",
        action_names=("pause", "resume"),
        endpoint=toggle_scheduled_task_from_artifact,
        response_model=_sched.ScheduledTaskFromArtifactResponse,
        summary="Toggle a scheduled task from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="draft_scheduled_task",
        action_names=("delete",),
        endpoint=delete_scheduled_task_from_artifact,
        response_model=_sched.ScheduledTaskFromArtifactResponse,
        summary="Delete a scheduled task from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="draft_agent_automation",
        action_names=("create",),
        endpoint=create_agent_automation_from_artifact,
        response_model=_agent_auto.AgentAutomationFromArtifactResponse,
        summary="Create an Agent Playbook automation from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="draft_agent_automation",
        action_names=("pause", "resume"),
        endpoint=toggle_agent_automation_from_artifact,
        response_model=_agent_auto.AgentAutomationFromArtifactResponse,
        summary="Toggle an Agent Playbook automation from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="draft_agent_automation",
        action_names=("delete",),
        endpoint=delete_agent_automation_from_artifact,
        response_model=_agent_auto.AgentAutomationFromArtifactResponse,
        summary="Delete an Agent Playbook automation from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="podcast_episode",
        action_names=("regenerate",),
        endpoint=regenerate_podcast_episode_audio_from_artifact,
        response_model=_podcast.RegeneratePodcastEpisodeAudioResponse,
        summary="Regenerate podcast episode audio from an artifact transcript.",
    ),
)


def register_artifact_action_routes(router: APIRouter) -> None:
    """Attach all specialized artifact action routes to the artifacts router."""
    for route in ARTIFACT_ACTION_ROUTES:
        router.add_api_route(
            route.path,
            route.endpoint,
            methods=[route.method],
            response_model=route.response_model,
            summary=route.summary,
        )


__all__ = [
    "ARTIFACT_ACTION_ROUTES",
    "ArtifactActionRoute",
    "register_artifact_action_routes",
]
