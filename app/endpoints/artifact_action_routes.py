"""Declarative registration for specialized artifact action routes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, Body, Depends, Path, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.endpoints import (
    _artifact_automation as _automation,
    _artifact_crm_drafts as _crm_drafts,
    _artifact_meeting_invite as _meeting_invite,
    _artifact_podcast_episode as _podcast,
    _artifact_tool_actions as _tool_actions,
    _podcast_voice_catalog as _voice_catalog,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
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


async def update_automation_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _automation.UpdateAutomationFromArtifactRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _automation.AutomationFromArtifactResponse:
    """Update a workflow-owned automation from its artifact."""
    from app.endpoints import artifacts

    return await _automation.update_automation(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def launch_automation_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _automation.AutomationFromArtifactResponse:
    """Launch a workflow-owned automation from its artifact."""
    from app.endpoints import artifacts

    return await _automation.launch_automation(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def pause_automation_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _automation.AutomationFromArtifactResponse:
    """Pause a workflow-owned automation from its artifact."""
    from app.endpoints import artifacts

    return await _automation.pause_automation(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def resume_automation_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _automation.AutomationFromArtifactResponse:
    """Resume a workflow-owned automation from its artifact."""
    from app.endpoints import artifacts

    return await _automation.resume_automation(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def run_automation_now_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _automation.RunAutomationNowFromArtifactRequest | None = Body(default=None),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _automation.AutomationFromArtifactResponse:
    """Queue an immediate run for a workflow-owned automation from its artifact."""
    from app.endpoints import artifacts

    return await _automation.run_automation_now(
        artifact_id=artifact_id,
        body=body if body is not None else _automation.RunAutomationNowFromArtifactRequest(),
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def delete_automation_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _automation.AutomationFromArtifactResponse:
    """Delete a workflow-owned automation from its artifact."""
    from app.endpoints import artifacts

    return await _automation.delete_automation(
        artifact_id=artifact_id,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def regenerate_podcast_episode_audio_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _podcast.RegeneratePodcastEpisodeAudioRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> _podcast.RegeneratePodcastEpisodeAudioResponse:
    """Regenerate a podcast_episode artifact's MP3 from its transcript."""
    from app.endpoints import artifacts

    return await _podcast.regenerate_podcast_episode_audio(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        require_artifact=artifacts._require_artifact,
    )


async def apply_crm_change_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _crm_drafts.CrmChangeApplyRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _crm_drafts.CrmChangeApplyResponse:
    """Apply the authenticated user's reviewed CRM record draft."""
    from app.endpoints import artifacts

    return await _crm_drafts.apply_crm_change(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def apply_crm_batch_change_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _crm_drafts.CrmBatchChangeApplyRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _crm_drafts.CrmBatchChangeApplyResponse:
    """Apply the authenticated user's reviewed batch CRM update draft."""
    from app.endpoints import artifacts

    return await _crm_drafts.apply_crm_batch_change(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def create_custom_field_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _crm_drafts.CustomFieldCreateRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _crm_drafts.CustomFieldCreateResponse:
    """Create the authenticated user's reviewed CRM custom-field draft."""
    from app.endpoints import artifacts

    return await _crm_drafts.create_custom_field_from_draft(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def schedule_meeting_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _meeting_invite.ScheduleMeetingFromArtifactRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _meeting_invite.ScheduleMeetingFromArtifactResponse:
    """Schedule the authenticated user's exact reviewed meeting draft."""
    from app.endpoints import artifacts

    return await _meeting_invite.schedule_meeting_from_artifact(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def discard_reviewed_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _tool_actions.ArtifactReviewDiscardRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> _tool_actions.ArtifactReviewDiscardResponse:
    """Discard an exact reviewed snapshot before its attached tool executes."""
    from app.endpoints import artifacts

    return await _tool_actions.discard_reviewed_artifact(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        credentials=credentials,
        require_artifact=artifacts._require_artifact,
    )


async def list_podcast_voices_route(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> _voice_catalog.PodcastVoiceCatalogResponse:
    """List the built-in xAI podcast voices."""
    return _voice_catalog.list_podcast_voices()


async def preview_podcast_voice_route(
    voice_id: str = Path(..., description="Built-in xAI voice id"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> Response:
    """Stream a short audio preview for a built-in xAI podcast voice."""
    return await _voice_catalog.preview_podcast_voice(voice_id=voice_id, current_user=current_user)


ARTIFACT_ACTION_ROUTES: tuple[ArtifactActionRoute, ...] = (
    _route_from_metadata(
        artifact_type="crm_batch_change",
        action_names=("apply",),
        endpoint=apply_crm_batch_change_from_artifact,
        response_model=_crm_drafts.CrmBatchChangeApplyResponse,
        summary="Apply a reviewed batch CRM update artifact.",
    ),
    _route_from_metadata(
        artifact_type="crm_change",
        action_names=("apply",),
        endpoint=apply_crm_change_from_artifact,
        response_model=_crm_drafts.CrmChangeApplyResponse,
        summary="Apply a reviewed CRM change artifact.",
    ),
    _route_from_metadata(
        artifact_type="draft_custom_field",
        action_names=("create",),
        endpoint=create_custom_field_from_artifact,
        response_model=_crm_drafts.CustomFieldCreateResponse,
        summary="Create a reviewed CRM custom-field artifact.",
    ),
    _route_from_metadata(
        artifact_type="draft_meeting_invite",
        action_names=("schedule",),
        endpoint=schedule_meeting_from_artifact,
        response_model=_meeting_invite.ScheduleMeetingFromArtifactResponse,
        summary="Schedule a reviewed meeting-invite artifact.",
    ),
    _route_from_metadata(
        artifact_type="crm_batch_change",
        action_names=("discard",),
        endpoint=discard_reviewed_artifact,
        response_model=_tool_actions.ArtifactReviewDiscardResponse,
        summary="Discard a reviewed artifact before its attached tool executes.",
    ),
    _route_from_metadata(
        artifact_type="crm_change",
        action_names=("discard",),
        endpoint=discard_reviewed_artifact,
        response_model=_tool_actions.ArtifactReviewDiscardResponse,
        summary="Discard a reviewed artifact before its attached tool executes.",
    ),
    _route_from_metadata(
        artifact_type="automation",
        action_names=("update",),
        endpoint=update_automation_from_artifact,
        response_model=_automation.AutomationFromArtifactResponse,
        summary="Update an automation from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="automation",
        action_names=("launch",),
        endpoint=launch_automation_from_artifact,
        response_model=_automation.AutomationFromArtifactResponse,
        summary="Launch an automation from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="automation",
        action_names=("pause",),
        endpoint=pause_automation_from_artifact,
        response_model=_automation.AutomationFromArtifactResponse,
        summary="Pause an automation from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="automation",
        action_names=("resume",),
        endpoint=resume_automation_from_artifact,
        response_model=_automation.AutomationFromArtifactResponse,
        summary="Resume an automation from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="automation",
        action_names=("run_now",),
        endpoint=run_automation_now_from_artifact,
        response_model=_automation.AutomationFromArtifactResponse,
        summary="Run an automation now from an artifact.",
    ),
    _route_from_metadata(
        artifact_type="automation",
        action_names=("delete",),
        endpoint=delete_automation_from_artifact,
        response_model=_automation.AutomationFromArtifactResponse,
        summary="Delete an automation from an artifact.",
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
    registered: dict[tuple[str, str], ArtifactActionRoute] = {}
    for route in ARTIFACT_ACTION_ROUTES:
        key = (route.method, route.path)
        existing = registered.get(key)
        if existing is not None:
            if (
                route.endpoint is not existing.endpoint
                or route.response_model is not existing.response_model
                or route.summary != existing.summary
            ):
                raise RuntimeError(f"Conflicting artifact action routes for {route.method} {route.path}")
            continue
        registered[key] = route
        router.add_api_route(
            route.path,
            route.endpoint,
            methods=[route.method],
            response_model=route.response_model,
            summary=route.summary,
        )
    router.add_api_route(
        "/podcast-episode/voices",
        list_podcast_voices_route,
        methods=["GET"],
        response_model=_voice_catalog.PodcastVoiceCatalogResponse,
        summary="List the built-in xAI podcast voices.",
    )
    router.add_api_route(
        "/podcast-episode/voices/{voice_id}/preview",
        preview_podcast_voice_route,
        methods=["GET"],
        response_class=Response,
        summary="Stream a short audio preview for a built-in xAI podcast voice.",
    )


__all__ = [
    "ARTIFACT_ACTION_ROUTES",
    "ArtifactActionRoute",
    "register_artifact_action_routes",
]
