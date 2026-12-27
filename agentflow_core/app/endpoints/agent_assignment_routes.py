"""The agent assignment routes every catalog type shares (``API-STANDARD.md`` §3).

``agent_assignment_router(spec)`` builds, for one resource type:

- ``GET /agents/{agent_id}/<segment>``: the resources assigned to the agent;
- ``PUT /agents/{agent_id}/<segment>/{<type>_id}``: assign (idempotent), returning the resource summary; a type
  with per-assignment configuration declares an ``assign_body`` model, and the optional body sets that configuration;
- ``DELETE /agents/{agent_id}/<segment>/{<type>_id}``: unassign (idempotent, 204 even when not assigned).

Every route authorizes before it loads the agent, then hands the loaded agent to the type's callables. The write
routes declare the type's ``write_policy`` (an ``app.authorization.authorize`` dependency) as their gate, and change
only an agent the caller may configure: its creator or a tenant admin (``load_configurable_agent``).

This module does not use postponed annotations: FastAPI resolves the route parameter annotations built inside
``agent_assignment_router`` from the function's globals, so they must stay concrete objects.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any, Generic, TypeVar

from fastapi import APIRouter, Body, Depends, Path, Query, Request, Response, status
from pydantic import AfterValidator, BaseModel

from agentflow_core.agent_catalog.access import agent_is_accessible
from agentflow_core.agent_request_options import validate_exact_non_empty_string
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.catalog.agent_catalog_service import agent_metadata_read_session
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.base import AgentRef
from agentflow_core.database.connection import get_database
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.authorization import (
    AGENT_CONFIGURATION_DENIED_MESSAGE,
    principal_can_change_owned_resource,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.agent_models import AgentConfig

SummaryT = TypeVar("SummaryT", bound=BaseModel)
IdT = TypeVar("IdT")

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]


def _validate_agent_id(value: str) -> str:
    validate_exact_non_empty_string(value, "agent_id", required=True)
    return value


# ``agents.id`` is a string key (UUIDs for agents created through the API), so agent ids are exact strings.
AgentId = Annotated[str, AfterValidator(_validate_agent_id)]
AgentIdPath = Annotated[AgentId, Path(description="The agent id")]


def validate_unique_agent_ids(agent_ids: list[str]) -> list[str]:
    if len(set(agent_ids)) != len(agent_ids):
        raise ValueError("agent_ids must not repeat an agent")
    return agent_ids


AgentIds = Annotated[list[AgentId], AfterValidator(validate_unique_agent_ids)]
IncludeUnavailable = Annotated[bool, Query(description="Include assigned resources that are unavailable")]
# An agent's assignments are bounded by the tenant's catalog of that type; the cap bounds the response.
ASSIGNMENT_LIST_LIMIT = 200
AssignmentLimit = Annotated[
    int, Query(ge=1, le=ASSIGNMENT_LIST_LIMIT, description="Most assigned resources to return, in listing order")
]


async def allow_assignment_read(_current_user: AuthenticatedPrincipal, _include_unavailable: bool) -> None:
    """Assigned resources are readable to every caller that may see the agent, unavailable ones included."""


@dataclass(frozen=True, slots=True)
class AgentAssignmentSpec(Generic[SummaryT, IdT]):
    """One resource type's assignment behavior.

    ``segment`` is the path segment (``"skills"``), ``id_param`` the resource path parameter (``"skill_id"``), and
    ``id_type`` the path parameter's type (``UUID`` for row ids, an exact slug type for code-defined resources).
    ``authorize_read`` receives whether unavailable resources were requested. ``write_policy`` is the
    ``authorize(<policy>, ...)`` dependency gating the PUT and DELETE routes before the agent's own configuration
    rule applies. The type callables receive the
    already-authorized, loaded agent; ``list_assigned`` also receives the read session the agent was loaded in, so a
    listing is one consistent read on one connection.

    Without ``assign_body``, ``assign`` is called as ``assign(agent, resource_id, principal)``. With it, the PUT route
    accepts an optional body of that model and calls ``assign(agent, resource_id, principal, body)``, where ``body``
    is ``None`` when the request has none.

    With ``request_scoped``, ``list_assigned``, ``assign`` and ``unassign`` also receive the HTTP request as the
    ``request`` keyword, for types whose authority depends on the request (knowledge bases resolve the selected owner
    scope from request headers).
    """

    segment: str
    id_param: str
    id_type: Any
    response_model: type[SummaryT]
    authorize_read: Callable[[AuthenticatedPrincipal, bool], Awaitable[None]]
    write_policy: Any
    list_assigned: Callable[..., Awaitable[list[SummaryT]]]
    assign: Callable[..., Awaitable[SummaryT]]
    unassign: Callable[..., Awaitable[None]]
    assign_body: type[BaseModel] | None = None
    request_scoped: bool = False


async def load_visible_agent_config(
    agent_id: str, principal: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> AgentConfig:
    """The active agent ``principal`` may see, or ``agent_not_found`` / ``agent_admin_required``."""
    db = await get_database()
    config = await AgentDefinitionStore(db).get_agent(agent_id, session=session)
    if config is None or not config.is_active:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.AGENT_NOT_FOUND,
            f"Agent '{agent_id}' not found.",
            {"agent_id": agent_id},
        )
    if not agent_is_accessible(config.name, principal):
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            ErrorCode.AGENT_ADMIN_REQUIRED,
            "Tenant admin permission required for this agent.",
        )
    return config


def can_configure_agent(principal: AuthenticatedPrincipal, config: AgentConfig) -> bool:
    """Whether ``principal`` may change the agent's configuration: a tenant admin, or the user who created it."""
    return principal_can_change_owned_resource(principal, config.created_by_user_id)


def require_agent_configuration_access(principal: AuthenticatedPrincipal, config: AgentConfig) -> None:
    if not can_configure_agent(principal, config):
        raise ApiError(
            status.HTTP_403_FORBIDDEN, ErrorCode.AGENT_CONFIGURATION_FORBIDDEN, AGENT_CONFIGURATION_DENIED_MESSAGE
        )


async def load_configurable_agent_config(
    agent_id: str, principal: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> AgentConfig:
    """Load a visible agent and require permission to change its configuration."""
    config = await load_visible_agent_config(agent_id, principal, session=session)
    require_agent_configuration_access(principal, config)
    return config


async def load_assignment_agent(
    agent_id: str, principal: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> AgentRef:
    """The active agent ``principal`` may see, or ``agent_not_found`` / ``agent_admin_required``."""
    config = await load_visible_agent_config(agent_id, principal, session=session)
    return AgentRef(id=agent_id, name=config.name)


async def load_configurable_agent(
    agent_id: str, principal: AuthenticatedPrincipal, *, session: DbSession | None = None
) -> AgentRef:
    """Return a reference to a visible agent the principal may configure."""
    config = await load_configurable_agent_config(agent_id, principal, session=session)
    return AgentRef(id=agent_id, name=config.name)


async def require_assignment_change(write_policy: Any, agent_id: str, principal: AuthenticatedPrincipal) -> None:
    """The checks a PUT or DELETE route gated by ``write_policy`` makes before changing ``agent_id``'s assignments."""
    await write_policy.dependency(principal)
    await load_configurable_agent(agent_id, principal)


async def read_assigned(
    spec: AgentAssignmentSpec[SummaryT, Any],
    request: Request,
    agent_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    include_unavailable: bool,
    session: DbSession | None = None,
) -> list[SummaryT]:
    """The resources of ``spec``'s type assigned to the agent and visible to ``current_user``, in listing order.

    Joins ``session`` when given, so a caller reading several types pays one checkout.
    """
    await spec.authorize_read(current_user, include_unavailable)
    async with agent_metadata_read_session(await get_database(), agent_id=agent_id, session=session) as session:
        agent = await load_assignment_agent(agent_id, current_user, session=session)
        request_kwargs = {"request": request} if spec.request_scoped else {}
        return await spec.list_assigned(agent, current_user, include_unavailable, session, **request_kwargs)


def agent_assignment_router(spec: AgentAssignmentSpec[Any, Any]) -> APIRouter:
    router = APIRouter()
    collection_path = f"/agents/{{agent_id}}/{spec.segment}"
    item_path = f"{collection_path}/{{{spec.id_param}}}"
    route_name = spec.segment.replace("-", "_")
    resource_id_param = Path(alias=spec.id_param, description=f"The {spec.id_param.removesuffix('_id')} id")
    # Runtime-built annotations: FastAPI reads them, the type checker cannot (hence the ignores below).
    ResourceId = Annotated[spec.id_type, resource_id_param]

    def request_kwargs(request: Request) -> dict[str, Request]:
        return {"request": request} if spec.request_scoped else {}

    @router.get(
        collection_path,
        name=f"list_agent_{route_name}",
        summary=f"List the agent's {spec.segment}",
        response_model=list[spec.response_model],
        response_model_exclude_unset=True,
        responses=api_error_responses(403, 404),
    )
    async def list_assigned(
        request: Request,
        agent_id: AgentIdPath,
        current_user: CurrentUser,
        include_unavailable: IncludeUnavailable = False,
        limit: AssignmentLimit = ASSIGNMENT_LIST_LIMIT,
    ) -> Any:
        assigned = await read_assigned(spec, request, agent_id, current_user, include_unavailable=include_unavailable)
        # Each type filters its assignments by the caller's visibility first, so the cap applies to that result.
        return assigned[:limit]

    put_route = router.put(
        item_path,
        name=f"assign_agent_{route_name}",
        summary=f"Assign one of the {spec.segment} to the agent",
        response_model=spec.response_model,
        response_model_exclude_unset=True,
        responses=api_error_responses(403, 404, 409, *((422,) if spec.assign_body is not None else ())),
        dependencies=[spec.write_policy],
    )
    if spec.assign_body is None:

        @put_route
        async def assign(
            request: Request,
            agent_id: AgentIdPath,
            resource_id: ResourceId,  # pyright: ignore[reportInvalidTypeForm]
            current_user: CurrentUser,
        ) -> Any:
            agent = await load_configurable_agent(agent_id, current_user)
            return await spec.assign(agent, resource_id, current_user, **request_kwargs(request))

    else:
        AssignBody = Annotated[spec.assign_body | None, Body(description="Assignment configuration to set")]

        @put_route
        async def assign_with_body(
            request: Request,
            agent_id: AgentIdPath,
            resource_id: ResourceId,  # pyright: ignore[reportInvalidTypeForm]
            current_user: CurrentUser,
            body: AssignBody = None,  # pyright: ignore[reportInvalidTypeForm]
        ) -> Any:
            """Assign the resource to this agent. Omit the request body to preserve existing assignment settings."""
            agent = await load_configurable_agent(agent_id, current_user)
            return await spec.assign(agent, resource_id, current_user, body, **request_kwargs(request))

    @router.delete(
        item_path,
        name=f"unassign_agent_{route_name}",
        summary=f"Unassign one of the {spec.segment} from the agent",
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
        responses=api_error_responses(403, 404, 409),
        dependencies=[spec.write_policy],
    )
    async def unassign(
        request: Request,
        agent_id: AgentIdPath,
        resource_id: ResourceId,  # pyright: ignore[reportInvalidTypeForm]
        current_user: CurrentUser,
    ) -> Response:
        agent = await load_configurable_agent(agent_id, current_user)
        await spec.unassign(agent, resource_id, current_user, **request_kwargs(request))
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
