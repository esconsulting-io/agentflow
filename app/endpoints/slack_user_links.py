"""Current-user Slack identity linking API."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.database.migration_models import SlackUserLink
from framework.services.admin_audit_log_service import record_audit_event
from framework.slack.user_links import (
    SlackUserLinkConfigurationError,
    SlackUserLinkConflictError,
    SlackUserLinkError,
    SlackUserLinkNotFoundError,
    SlackUserLinkRedirectUriError,
    SlackUserLinkStateError,
    SlackUserLinkVerificationError,
    get_slack_user_link_service,
)
from framework.utils.validation import is_unpadded_str

router = APIRouter(prefix="/slack/user-link", tags=["slack-user-link"])


async def _require_human_principal(
    current_principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> AuthenticatedPrincipal:
    if current_principal.principal_kind != "human":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Slack user linking requires an authenticated human principal.",
        )
    return current_principal


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SlackUserLinkItem(_StrictModel):
    slack_team_id: str
    slack_user_id: str
    linked_at: datetime
    updated_at: datetime


class SlackCurrentUserLinksResponse(_StrictModel):
    links: list[SlackUserLinkItem]


class SlackUserLinkStartRequest(_StrictModel):
    slack_team_id: str = Field(min_length=1, max_length=64)
    redirect_uri: str = Field(min_length=1, max_length=2048)

    @field_validator("slack_team_id", "redirect_uri")
    @classmethod
    def _require_exact_text(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("value must not include leading or trailing whitespace")
        return value


class SlackUserLinkStartResponse(_StrictModel):
    authorization_url: str
    expires_at: datetime


class SlackUserLinkCompleteRequest(_StrictModel):
    code: str = Field(min_length=1, max_length=2048)
    state: str = Field(min_length=1, max_length=512)
    redirect_uri: str = Field(min_length=1, max_length=2048)

    @field_validator("code", "state", "redirect_uri")
    @classmethod
    def _require_exact_text(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("value must not include leading or trailing whitespace")
        return value


class SlackUserUnlinkResponse(_StrictModel):
    slack_team_id: str
    unlinked: bool


def _link_item(link: SlackUserLink) -> SlackUserLinkItem:
    row = cast(Any, link)
    return SlackUserLinkItem(
        slack_team_id=row.slack_team_id,
        slack_user_id=row.slack_user_id,
        linked_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("", response_model=SlackCurrentUserLinksResponse)
async def get_current_slack_user_links(
    current_principal: Annotated[AuthenticatedPrincipal, Depends(_require_human_principal)],
) -> SlackCurrentUserLinksResponse:
    links = await get_slack_user_link_service().list_current(
        tenant_id=current_principal.tenant_name,
        principal_id=current_principal.user_id,
    )
    return SlackCurrentUserLinksResponse(links=[_link_item(link) for link in links])


@router.post("/oauth/start", response_model=SlackUserLinkStartResponse)
async def start_slack_user_link(
    request: SlackUserLinkStartRequest,
    current_principal: Annotated[AuthenticatedPrincipal, Depends(_require_human_principal)],
) -> SlackUserLinkStartResponse:
    try:
        result = await get_slack_user_link_service().start(
            tenant_id=current_principal.tenant_name,
            principal_id=current_principal.user_id,
            slack_team_id=request.slack_team_id,
            redirect_uri=request.redirect_uri,
        )
    except SlackUserLinkRedirectUriError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except SlackUserLinkConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except (SlackUserLinkError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return SlackUserLinkStartResponse(authorization_url=result.authorization_url, expires_at=result.expires_at)


@router.post("/oauth/complete", response_model=SlackUserLinkItem)
async def complete_slack_user_link(
    request: SlackUserLinkCompleteRequest,
    current_principal: Annotated[AuthenticatedPrincipal, Depends(_require_human_principal)],
) -> SlackUserLinkItem:
    try:
        link = await get_slack_user_link_service().complete(
            tenant_id=current_principal.tenant_name,
            principal_id=current_principal.user_id,
            code=request.code,
            state=request.state,
            redirect_uri=request.redirect_uri,
        )
    except (SlackUserLinkRedirectUriError, SlackUserLinkStateError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except SlackUserLinkConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SlackUserLinkConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except SlackUserLinkVerificationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    except SlackUserLinkError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    item = _link_item(link)
    await record_audit_event(
        tenant_name=current_principal.tenant_name,
        actor_user_id=current_principal.user_id,
        actor_principal_kind=current_principal.principal_kind,
        action="slack_user_link.established",
        resource_type="slack_user_link",
        resource_id=str(cast(Any, link).id),
        before=None,
        after={"slack_team_id": item.slack_team_id, "slack_user_id": item.slack_user_id, "is_active": True},
    )
    return item


@router.delete("/{slack_team_id}", response_model=SlackUserUnlinkResponse)
async def unlink_current_slack_user(
    slack_team_id: Annotated[str, Path(min_length=1, max_length=64)],
    current_principal: Annotated[AuthenticatedPrincipal, Depends(_require_human_principal)],
) -> SlackUserUnlinkResponse:
    try:
        link = await get_slack_user_link_service().unlink_current(
            tenant_id=current_principal.tenant_name,
            principal_id=current_principal.user_id,
            slack_team_id=slack_team_id,
        )
    except SlackUserLinkNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    row = cast(Any, link)
    await record_audit_event(
        tenant_name=current_principal.tenant_name,
        actor_user_id=current_principal.user_id,
        actor_principal_kind=current_principal.principal_kind,
        action="slack_user_link.removed",
        resource_type="slack_user_link",
        resource_id=str(row.id),
        before={"slack_team_id": row.slack_team_id, "slack_user_id": row.slack_user_id, "is_active": True},
        after={"slack_team_id": row.slack_team_id, "slack_user_id": row.slack_user_id, "is_active": False},
    )
    return SlackUserUnlinkResponse(slack_team_id=row.slack_team_id, unlinked=True)


__all__ = ["router"]
