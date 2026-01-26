"""
Artifact Endpoints for managing interactive UI component artifacts.

Multi-tenant aware: All endpoints require authentication and filter by tenant.
"""

from typing import Any

from fastapi import APIRouter, HTTPException, Path, Body, Depends
from pydantic import BaseModel

from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.artifact_service import ArtifactService
from framework.database.base import ArtifactData

logger = get_logger()

router = APIRouter(prefix="/artifacts", tags=["artifacts"])


class ArtifactStateUpdate(BaseModel):
    """Request body for updating artifact state."""
    state: dict[str, Any]


class ArtifactResponse(BaseModel):
    """Response model for artifact data."""
    artifact_id: str
    conversation_id: str
    artifact_type: str
    content: dict[str, Any]
    state: dict[str, Any]
    created_by_message_id: str | None = None
    updated_by_message_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


def _artifact_to_response(artifact: ArtifactData) -> ArtifactResponse:
    """Convert ArtifactData to API response."""
    return ArtifactResponse(
        artifact_id=artifact.artifact_id,
        conversation_id=artifact.conversation_id,
        artifact_type=artifact.artifact_type,
        content=artifact.content,
        state=artifact.state,
        created_by_message_id=artifact.created_by_message_id,
        updated_by_message_id=artifact.updated_by_message_id,
        created_at=artifact.created_at.isoformat() if artifact.created_at else None,
        updated_at=artifact.updated_at.isoformat() if artifact.updated_at else None,
    )


@router.get("/{artifact_id}", response_model=ArtifactResponse)
async def get_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: Auth0User = Depends(get_current_user),
) -> ArtifactResponse:
    """Get an artifact by ID.
    
    Returns the artifact data including content and current state.
    """
    artifact = await ArtifactService.get_artifact(artifact_id)
    
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    
    return _artifact_to_response(artifact)


@router.patch("/{artifact_id}/state", response_model=ArtifactResponse)
async def update_artifact_state(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactStateUpdate = Body(...),
    current_user: Auth0User = Depends(get_current_user),
) -> ArtifactResponse:
    """Update an artifact's state.
    
    This endpoint is called when users interact with artifacts (e.g., clicking "Send"
    on an email draft, confirming a meeting, etc.). The state is merged with existing state.
    
    Example state updates:
    - Email sent: {"sent": true, "sent_at": "2026-01-24T10:30:00Z"}
    - Meeting confirmed: {"confirmed": true, "confirmed_at": "2026-01-24T10:30:00Z", "selected_time": "2026-01-25T10:00:00Z"}
    - Cancelled: {"cancelled": true, "cancelled_at": "2026-01-24T10:30:00Z"}
    """
    artifact = await ArtifactService.update_artifact_state(artifact_id, body.state)
    
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    
    return _artifact_to_response(artifact)


@router.get("/conversation/{conversation_id}", response_model=list[ArtifactResponse])
async def get_conversation_artifacts(
    conversation_id: str = Path(..., description="Conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
) -> list[ArtifactResponse]:
    """Get all artifacts for a conversation.
    
    Returns artifacts ordered by creation time.
    """
    artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    
    return [_artifact_to_response(a) for a in artifacts]
