"""Authenticated registration and acknowledgment for transient artifact view control."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from app.api_errors import ApiError
from app.authorization import CALLER_OWNED, RESOURCE_ACCESS, authorize
from app.conversation_access import require_conversation_access
from app.endpoints.execution_principal import bind_selected_scope_partition
from app.middleware.auth import get_current_user
from framework.artifacts.artifact_view_service import acknowledge_view, refresh_viewer, register_viewer
from framework.artifacts.view_models import ViewCredential, ViewReceipt, ViewRegistration
from framework.error_codes import ErrorCode
from framework.identity.principal import AuthenticatedPrincipal
from framework.runtime_resources.view_controls import validate_view_registration

router = APIRouter(prefix="/artifact-views", tags=["artifacts"], dependencies=[Depends(bind_selected_scope_partition)])


@router.post("", response_model=ViewCredential, dependencies=[authorize(RESOURCE_ACCESS)])
async def register_artifact_viewer(
    body: ViewRegistration,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> ViewCredential:
    await require_conversation_access(body.conversation_id, current_user.user_id, required_access_level="editor")
    try:
        validate_view_registration(body)
    except ValueError as exc:
        raise ApiError(422, ErrorCode.ARTIFACT_VIEW_STATE_INVALID, "Invalid artifact viewer state.") from exc
    return await register_viewer(current_user.tenant_name, current_user.user_id, body)


@router.post("/{command_id}/respond", response_model=dict[str, bool], dependencies=[authorize(CALLER_OWNED)])
async def respond_to_view_command(
    command_id: UUID,
    body: ViewReceipt,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> dict[str, bool]:
    try:
        accepted = await acknowledge_view(current_user.tenant_name, current_user.user_id, command_id, body)
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.ARTIFACT_VIEW_DENIED, str(exc)) from exc
    if not accepted:
        raise ApiError(409, ErrorCode.ARTIFACT_VIEW_REQUEST_CLOSED, "View request expired or already answered.")
    return {"accepted": True}


class ViewRefresh(ViewCredential):
    registration: ViewRegistration


@router.patch("", response_model=dict[str, bool], dependencies=[authorize(RESOURCE_ACCESS)])
async def refresh_artifact_viewer(
    body: ViewRefresh,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> dict[str, bool]:
    await require_conversation_access(
        body.registration.conversation_id, current_user.user_id, required_access_level="editor"
    )
    try:
        validate_view_registration(body.registration)
    except ValueError as exc:
        raise ApiError(422, ErrorCode.ARTIFACT_VIEW_STATE_INVALID, "Invalid artifact viewer state.") from exc
    try:
        refreshed = await refresh_viewer(current_user.tenant_name, current_user.user_id, body, body.registration)
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.ARTIFACT_VIEW_DENIED, str(exc)) from exc
    if not refreshed:
        raise ApiError(409, ErrorCode.ARTIFACT_VIEW_EXPIRED, "Artifact viewer expired.")
    return {"refreshed": True}
