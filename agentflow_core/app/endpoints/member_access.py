"""Pre-exchange member discovery. Only runtime exchange authorizes entry."""

from contextlib import contextmanager
from itertools import islice
import math
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict

from agentflow_core.app.api_errors import ApiErrorBody, api_error_response
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.app.middleware.auth.headers import TENANT_HEADER, read_identity_header
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import tenant_context, validate_tenant_name
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.authorization import principal_is_signed_in_member
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins import (
    AuthPrincipal,
    ScopeDirectoryLoadingError,
    ScopeOption,
    ScopeRef,
    TenantAccess,
    TenantDirectoryProvider,
)
from agentflow_core.plugins.registry import plugin_registry
from agentflow_core.plugins.scope_levels import ScopeLevelResponse, member_levels

logger = get_logger()
LIMIT = 500
_ERRORS = {
    400: ErrorCode.IDENTITY_HEADER_CONFLICT,
    401: ErrorCode.DISCOVERY_SIGNED_OUT,
    403: ErrorCode.DISCOVERY_NO_ACCESS,
    422: ErrorCode.REQUEST_INVALID,
    501: ErrorCode.DISCOVERY_NOT_SUPPORTED,
    503: ErrorCode.DISCOVERY_UNAVAILABLE,
}


class InvalidResponse(ValueError):
    """A provider returned a value outside its discovery contract."""


class DiscoveryFailure(Exception):
    def __init__(self, status: int, stage: str = "invalid_response"):
        self.status = status
        self.stage = stage


@contextmanager
def _provider_call(stage: str):
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - isolate extension failures without disclosing their messages
        raise DiscoveryFailure(503, stage) from exc


def _report_unavailable(failure: DiscoveryFailure) -> int | None:
    cause = failure.__cause__
    logger.warning(
        "Member discovery unavailable",
        event="member_access.unavailable",
        data={
            "stage": failure.stage,
            "exception_type": type(cause).__name__,
        },
    )
    if isinstance(cause, ScopeDirectoryLoadingError) and math.isfinite(cause.retry_after_seconds):
        return math.ceil(cause.retry_after_seconds)
    return None


class DiscoveryRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def invoke(request: Request):
            try:
                return await handler(request)
            except DiscoveryFailure:
                raise
            except RequestValidationError as exc:
                raise DiscoveryFailure(422) from exc
            except Exception as exc:  # noqa: BLE001 - provider details must stay server-side
                raise DiscoveryFailure(503) from exc

        async def handle(request: Request):
            try:
                response = await invoke(request)
            except DiscoveryFailure as exc:
                code = _ERRORS[exc.status]
                response = api_error_response(
                    request,
                    status_code=exc.status,
                    code=code,
                    message="Invalid discovery request." if exc.status == 422 else code.description,
                    retryable=exc.status == 503,
                    retry_after_seconds=_report_unavailable(exc) if exc.status == 503 else None,
                )
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


router = APIRouter(
    tags=["access"],
    route_class=DiscoveryRoute,
    responses={code: {"description": reason.description, "model": ApiErrorBody} for code, reason in _ERRORS.items()},
)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(security)]


class TenantChoice(BaseModel, extra="forbid"):
    tenant: str
    role: Literal["admin", "member"]


class MemberTenants(BaseModel, extra="forbid"):
    items: list[TenantChoice]
    next_cursor: int | None


class MemberScopeOption(BaseModel, extra="forbid"):
    ref: ScopeRef
    parent_ref: ScopeRef | None
    display_name: str
    description: str | None
    disabled: bool


class MemberScopes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    levels: list[ScopeLevelResponse]
    items: list[MemberScopeOption]
    truncated: bool


def _directory(credentials: HTTPAuthorizationCredentials | None):
    with _provider_call("tenant_directory"):
        directory = plugin_registry.get_admin_auth_provider(settings.AGENTFLOW_ADMIN_AUTH_PROVIDER)
    if credentials is None and (not settings.DEV_AUTH_BYPASS or isinstance(directory, TenantDirectoryProvider)):
        raise DiscoveryFailure(401)
    return directory


async def _memberships(directory: TenantDirectoryProvider, token: str) -> dict[str, TenantAccess]:
    with _provider_call("tenant_directory"):
        rows = await directory.list_tenant_access(token=token)
    if rows is None:
        raise DiscoveryFailure(401)
    if type(rows) is not tuple:
        raise InvalidResponse
    result = {}
    identities = set()
    for row in rows:
        if type(row) is not TenantAccess or type(row.principal) is not AuthPrincipal:
            raise InvalidResponse
        access = TenantAccess.model_validate(row.model_dump(), strict=True)
        principal = access.principal
        name = principal.tenant_name
        identities.add((principal.issuer, principal.subject))
        if not name or validate_tenant_name(name) != name or name in result or len(identities) > 1:
            raise InvalidResponse
        result[name] = access
    return result


@router.get("/tenants")
async def list_member_tenants(
    credentials: Credentials,
    cursor: Annotated[int, Query(ge=0, le=2147483647)] = 0,
    limit: Annotated[int, Query(ge=1, le=LIMIT)] = LIMIT,
) -> MemberTenants:
    """List the signed-in person's tenants and roles before tenant selection.

    Only the bearer determines membership. Pass next_cursor as cursor until it is null.
    A supported directory returns an empty page for no access. Unsupported installations return 501.
    """
    directory = _directory(credentials)
    if not isinstance(directory, TenantDirectoryProvider):
        raise DiscoveryFailure(501)
    if credentials is None:
        raise DiscoveryFailure(401)
    memberships = await _memberships(directory, credentials.credentials)
    end = cursor + limit
    return MemberTenants(
        items=[
            TenantChoice(tenant=name, role=memberships[name].role) for name in islice(sorted(memberships), cursor, end)
        ],
        next_cursor=end if end < len(memberships) else None,
    )


def _tenant_selection(request: Request) -> str | None:
    if any(len(request.headers.getlist(key)) > 1 for key in (TENANT_HEADER.name, TENANT_HEADER.alias)):
        raise DiscoveryFailure(422)
    try:
        selection = read_identity_header(request, TENANT_HEADER)
    except HTTPException as exc:
        raise DiscoveryFailure(400) from exc
    return selection.value if selection is not None else None


async def _selected_principal(
    request: Request, credentials: HTTPAuthorizationCredentials | None, directory: object
) -> AuthPrincipal:
    tenant = _tenant_selection(request)
    if isinstance(directory, TenantDirectoryProvider):
        if credentials is None:
            raise DiscoveryFailure(401)
        if tenant is None:
            raise DiscoveryFailure(422)
        memberships = await _memberships(directory, credentials.credentials)
        if tenant not in memberships:
            raise DiscoveryFailure(403)
        return memberships[tenant].principal

    # Authenticate the sign-in's own tenant. Neither admin mapping nor the development
    # principal may treat a discovery selection as a tenant override.
    headers = [
        (key, value)
        for key, value in request.scope["headers"]
        if key.lower() not in (TENANT_HEADER.name.encode(), TENANT_HEADER.alias.encode())
    ]
    sign_in = Request({**request.scope, "headers": headers})
    try:
        verified = await get_current_principal(sign_in, credentials)
    except HTTPException as exc:
        raise DiscoveryFailure(exc.status_code if exc.status_code in (401, 403) else 503, "tenant_directory") from exc
    except Exception as exc:  # noqa: BLE001 - keep verification errors private
        raise DiscoveryFailure(503, "tenant_directory") from exc
    if (
        not principal_is_signed_in_member(verified)
        or verified.delegated_actor is not None
        or verified.is_internal_proxy
        or (tenant is not None and tenant != verified.tenant_name)
    ):
        raise DiscoveryFailure(403)
    return to_plugin_auth_principal(verified)


@router.get("/scopes")
async def list_member_scopes(
    request: Request,
    credentials: Credentials,
    _tenant: Annotated[str | None, Header(alias=TENANT_HEADER.name)] = None,
    _alias: Annotated[str | None, Header(alias=TENANT_HEADER.alias)] = None,
    parent_type: Annotated[str | None, Query()] = None,
    parent_id: Annotated[str | None, Query()] = None,
) -> MemberScopes:
    """List visible roots or direct children for an authorized tenant.

    With a tenant directory, send x-agentflow-tenant or snc-tenant. Otherwise a direct human sign-in
    determines the tenant and any selection must match it. Supply parent_type and parent_id
    together for children. A truncated result contains only the first 500 options. Runtime exchange
    independently authorizes entry into the selected scope.
    """
    auth = _directory(credentials)
    provider = settings.AGENTFLOW_SCOPE_DIRECTORY_PROVIDER
    with _provider_call("scope_directory"):
        directory = plugin_registry.get_scope_directory_provider(provider)
        levels = member_levels(provider, directory)
    if not levels:
        raise DiscoveryFailure(501)
    parents = {level.id: level.parent_level_id for level in levels}
    parent = None
    if parent_type is not None or parent_id is not None:
        if parent_type is None or parent_type not in parents or parent_id is None:
            raise DiscoveryFailure(422)
        try:
            parent = ScopeRef(provider=provider, scope_type=parent_type, scope_id=parent_id)
        except ValueError as exc:
            raise DiscoveryFailure(422) from exc
    principal = await _selected_principal(request, credentials, auth)
    if principal.tenant_name is None:
        raise InvalidResponse
    with _provider_call("scope_directory"):
        async with tenant_context(principal.tenant_name):
            rows = await directory.list_scope_options(principal=principal, parent=parent)
    if type(rows) not in (list, tuple):
        raise InvalidResponse
    seen = set()
    items = []
    for row in rows:
        if type(row) is not ScopeOption or type(row.ref) is not ScopeRef:
            raise InvalidResponse
        item = ScopeOption.model_validate(row.model_dump(exclude={"metadata"}), strict=True)
        ref = item.ref
        if (
            ref.provider != provider
            or ref.scope_type not in parents
            or parents[ref.scope_type] != parent_type
            or item.parent_ref != parent
            or ref in seen
        ):
            raise InvalidResponse
        seen.add(ref)
        if len(items) < LIMIT:
            items.append(
                MemberScopeOption(
                    ref=ref,
                    parent_ref=item.parent_ref,
                    display_name=item.display_name,
                    description=item.description,
                    disabled=item.disabled,
                )
            )
    return MemberScopes(levels=levels, items=items, truncated=len(rows) > LIMIT)
