"""Declarative registration for specialized artifact action routes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import APIRouter, Body, Depends, Path, Response
from pydantic import BaseModel

from agentflow_core.app.authorization import RESOURCE_ACCESS, AuthorizationPolicy, authorize
from agentflow_core.app.endpoints import (
    _artifact_podcast_episode as _podcast,
    _podcast_voice_catalog as _voice_catalog,
)
from agentflow_core.app.endpoints.artifact_action_helpers import require_artifact
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.artifacts.defaults import ArtifactBackendActionMethod
from agentflow_core.first_party.podcast_audio import REGENERATE_AUDIO_ROUTE
from agentflow_core.identity.principal import AuthenticatedPrincipal


@dataclass(frozen=True, slots=True)
class ArtifactActionRoute:
    artifact_type: str
    action_names: tuple[str, ...]
    method: ArtifactBackendActionMethod
    path: str
    endpoint: Callable
    response_model: type[BaseModel]
    summary: str
    # The registry policy the route declares (rulebook SEC-2); delegated when the action checks artifact access.
    policy: AuthorizationPolicy


async def regenerate_podcast_episode_audio_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: _podcast.RegeneratePodcastEpisodeAudioRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> _podcast.RegeneratePodcastEpisodeAudioResponse:
    """Regenerate a podcast_episode artifact's MP3 from its transcript."""

    return await _podcast.regenerate_podcast_episode_audio(
        artifact_id=artifact_id,
        body=body,
        current_user=current_user,
        require_artifact=require_artifact,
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
    ArtifactActionRoute(
        artifact_type="podcast_episode",
        action_names=("regenerate",),
        method=REGENERATE_AUDIO_ROUTE.method,
        path=REGENERATE_AUDIO_ROUTE.path.removeprefix("/artifacts"),
        endpoint=regenerate_podcast_episode_audio_from_artifact,
        response_model=_podcast.RegeneratePodcastEpisodeAudioResponse,
        summary="Regenerate podcast episode audio from an artifact transcript.",
        policy=RESOURCE_ACCESS,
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
                or route.policy is not existing.policy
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
            dependencies=[authorize(route.policy)],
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
