"""Member-visible integration states and conversation-card dismissal."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field
import sqlalchemy as sa

from app.api_errors import ApiError
from app.authorization import HUMAN_MEMBER, authorize, resource_writer
from app.endpoints.mcp_server_contracts import _MCP_ADMIN_MACHINE_SCOPES
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_database
from framework.error_codes import ErrorCode
from framework.integrations.action_requests import dismiss_integration_action
from framework.integrations.request_status import load_integration_request_snapshots
from framework.integrations.states import IntegrationActionKind, IntegrationState, resolve_integration_states
from framework.mcp.catalog import get_mcp_catalog_manifest
from framework.prompts.block_registry import invalidate_prompt_block_cache
from framework.services.admin_audit_log_service import record_audit_event_in_session

router = APIRouter(tags=["integration-actions"])
CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]


class IntegrationActionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: IntegrationActionKind
    label: str
    href: str | None = None


class IntegrationStateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entry_id: str
    family: Literal["connection", "mcp"]
    display_name: str
    summary: str
    topic: str
    icon: str
    logo_url: str | None
    owner: Literal["user", "workspace"]
    capabilities: list[str]
    capability_labels: dict[str, str]
    provider_id: str | None
    server_id: str | None
    state: IntegrationState
    account_label: str | None
    missing_capabilities: list[str]
    actions: list[IntegrationActionResponse]


class IntegrationRequestStatusResponse(BaseModel):
    id: str
    status: Literal["pending", "connecting", "continuing", "resolved", "dismissed"]
    root_call_id: str | None


class IntegrationStatesResponse(BaseModel):
    entries: list[IntegrationStateResponse]


class IntegrationActionStatesResponse(IntegrationStatesResponse):
    requests: list[IntegrationRequestStatusResponse]


class IntegrationActionStatesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=255, pattern=r"^\S(?:.*\S)?$")
    request_ids: list[
        Annotated[str, Field(pattern=r"^ia_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]
    ] = Field(min_length=1, max_length=500)


class EmptyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IntegrationActionDismissed(BaseModel):
    dismissed: Literal[True] = True


class McpDirectorySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str = Field(pattern=r"^[a-z]+( [a-z]+)?$", max_length=24)


_MEMBER_DETAIL = "Integration actions require a signed-in member."
SignedInMember = Annotated[AuthenticatedPrincipal, authorize(HUMAN_MEMBER, detail=_MEMBER_DETAIL)]


def require_member(principal: AuthenticatedPrincipal) -> None:
    if principal.principal_kind != "human" or principal.token_use == "runtime_session":
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.PERMISSION_DENIED, _MEMBER_DETAIL)


@router.get("/agents/{agent_id}/integrations/states", response_model=IntegrationStatesResponse)
async def integration_states(
    agent_id: Annotated[str, Path(min_length=1, max_length=255)],
    current_user: CurrentUser,
    entry_ids: Annotated[list[str] | None, Query(max_length=100)] = None,
) -> IntegrationStatesResponse:
    require_member(current_user)
    try:
        async with (await get_database()).async_session_factory() as session:
            states = await resolve_integration_states(
                session, principal=current_user, agent_id=agent_id, entry_ids=entry_ids
            )
    except LookupError as exc:
        raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.AGENT_NOT_FOUND, str(exc)) from exc
    except PermissionError as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.PERMISSION_DENIED, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.INTEGRATION_ENTRY_INVALID, str(exc)) from exc
    return IntegrationStatesResponse(
        entries=[IntegrationStateResponse.model_validate(state.to_wire()) for state in states]
    )


@router.post("/agents/{agent_id}/integration-actions/states", response_model=IntegrationActionStatesResponse)
async def integration_action_states(
    agent_id: Annotated[str, Path(min_length=1, max_length=255)],
    body: IntegrationActionStatesRequest,
    current_user: SignedInMember,
) -> IntegrationActionStatesResponse:
    try:
        async with (await get_database()).async_session_factory() as session:
            snapshots = await load_integration_request_snapshots(
                session,
                principal=current_user,
                agent_id=agent_id,
                request_ids=body.request_ids,
                conversation_id=body.conversation_id,
            )
            offered_entries = sorted({entry for item in snapshots for entry in item.entry_ids})
            states = await resolve_integration_states(
                session,
                principal=current_user,
                agent_id=agent_id,
                entry_ids=offered_entries,
                allow_missing_entries=True,
            )
    except LookupError as exc:
        raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.AGENT_NOT_FOUND, str(exc)) from exc
    except PermissionError as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.PERMISSION_DENIED, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.INTEGRATION_ACTION_INVALID, str(exc)) from exc
    entry_states = {state.entry_id: state.state for state in states}
    requests = []
    for item in snapshots:
        request_state = item.status(entry_states)
        requests.append(
            IntegrationRequestStatusResponse(
                id=item.id,
                status=request_state,
                root_call_id=item.root_call_id if request_state == "continuing" else None,
            )
        )
    return IntegrationActionStatesResponse(
        entries=[IntegrationStateResponse.model_validate(state.to_wire()) for state in states], requests=requests
    )


@router.post("/integration-actions/{request_id}/dismiss", response_model=IntegrationActionDismissed)
async def dismiss_action(
    request_id: Annotated[str, Path(pattern=r"^ia_[0-9a-f-]{36}$")],
    current_user: SignedInMember,
    body: Annotated[EmptyBody, Body()] = EmptyBody(),
) -> IntegrationActionDismissed:
    del body
    try:
        async with (await get_database()).async_session_factory() as session:
            found = await dismiss_integration_action(session, request_id=request_id, principal=current_user)
            await session.commit()
    except ValueError as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.INTEGRATION_ACTION_INVALID, str(exc)) from exc
    if not found:
        raise ApiError(
            status.HTTP_404_NOT_FOUND, ErrorCode.INTEGRATION_ACTION_NOT_FOUND, "Integration action not found."
        )
    return IntegrationActionDismissed()


@router.patch("/mcp-servers/{server_id}/directory", response_model=McpDirectorySettings)
async def update_mcp_directory_settings(
    server_id: UUID,
    body: McpDirectorySettings,
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            resource_writer("tools:write", *_MCP_ADMIN_MACHINE_SCOPES),
            detail="Only tenant admins can edit MCP directory metadata.",
        ),
    ],
) -> McpDirectorySettings:
    async with (await get_database()).async_session_factory() as session:
        updated = (
            (
                await session.execute(
                    sa.text(
                        "WITH previous AS (SELECT directory_topic FROM mcp_servers WHERE id=:id FOR UPDATE) "
                        "UPDATE mcp_servers SET directory_topic = :topic FROM previous WHERE id = :id "
                        "RETURNING catalog_id,endpoint_url,previous.directory_topic AS previous_topic"
                    ),
                    {"topic": body.topic, "id": server_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if updated is None:
            raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.MCP_SERVER_NOT_FOUND, "MCP server not found.")
        manifest = get_mcp_catalog_manifest(updated["catalog_id"]) if updated["catalog_id"] is not None else None
        if manifest is not None and manifest.endpoint_url == updated["endpoint_url"]:
            raise ApiError(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                ErrorCode.INTEGRATION_TOPIC_CURATED,
                "Catalog integration topics are curated.",
            )

        await record_audit_event_in_session(
            session,
            tenant_name=current_user.tenant_name,
            actor_user_id=current_user.user_id,
            actor_principal_kind=current_user.principal_kind,
            action="mcp_server.directory_updated",
            resource_type="mcp_server",
            resource_id=str(server_id),
            before={"directory_topic": updated["previous_topic"]},
            after={"directory_topic": body.topic},
        )
        await session.commit()
    invalidate_prompt_block_cache("integration_directory", tenant_id=current_user.tenant_name)
    return body
