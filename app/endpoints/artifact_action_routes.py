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


@dataclass(frozen=True, slots=True)
class ArtifactActionRoute:
    method: Literal["POST", "DELETE"]
    path: str
    endpoint: Callable
    response_model: type[BaseModel]
    summary: str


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
        write_action_context=artifacts._write_action_context_if_transitioned,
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
        write_action_context=artifacts._write_action_context_if_transitioned,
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
        write_action_context=artifacts._write_action_context_if_transitioned,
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
        write_action_context=artifacts._write_action_context_if_transitioned,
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
        write_action_context=artifacts._write_action_context_if_transitioned,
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
        write_action_context=artifacts._write_action_context_if_transitioned,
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
    ArtifactActionRoute(
        method="POST",
        path="/{artifact_id}/scheduled-task",
        endpoint=upsert_scheduled_task_from_artifact,
        response_model=_sched.ScheduledTaskFromArtifactResponse,
        summary="Create or update a scheduled task from an artifact.",
    ),
    ArtifactActionRoute(
        method="POST",
        path="/{artifact_id}/scheduled-task/active",
        endpoint=toggle_scheduled_task_from_artifact,
        response_model=_sched.ScheduledTaskFromArtifactResponse,
        summary="Toggle a scheduled task from an artifact.",
    ),
    ArtifactActionRoute(
        method="DELETE",
        path="/{artifact_id}/scheduled-task",
        endpoint=delete_scheduled_task_from_artifact,
        response_model=_sched.ScheduledTaskFromArtifactResponse,
        summary="Delete a scheduled task from an artifact.",
    ),
    ArtifactActionRoute(
        method="POST",
        path="/{artifact_id}/agent-automation",
        endpoint=create_agent_automation_from_artifact,
        response_model=_agent_auto.AgentAutomationFromArtifactResponse,
        summary="Create an Agent Playbook automation from an artifact.",
    ),
    ArtifactActionRoute(
        method="POST",
        path="/{artifact_id}/agent-automation/active",
        endpoint=toggle_agent_automation_from_artifact,
        response_model=_agent_auto.AgentAutomationFromArtifactResponse,
        summary="Toggle an Agent Playbook automation from an artifact.",
    ),
    ArtifactActionRoute(
        method="DELETE",
        path="/{artifact_id}/agent-automation",
        endpoint=delete_agent_automation_from_artifact,
        response_model=_agent_auto.AgentAutomationFromArtifactResponse,
        summary="Delete an Agent Playbook automation from an artifact.",
    ),
    ArtifactActionRoute(
        method="POST",
        path="/{artifact_id}/podcast-episode/regenerate",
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
