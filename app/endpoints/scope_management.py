"""Admin-only operations on a configured, explicitly writable scope directory."""

from inspect import getattr_static
from typing import Annotated, Any, TypeVar, get_args
from uuid import uuid4

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from app.api_errors import ApiError
from app.endpoints.admin_scopes import (
    ScopeAdmin,
    _configured_provider_id,
    _get_directory_provider,
    _get_resolver_provider,
    _get_tenant_mapping_provider,
    _plugin_principal,
)
from framework.database.admin_audit_store import record_audit_event
from framework.database.connection import get_current_tenant, tenant_context
from framework.error_codes import ErrorCode
from framework.execution.runtime_partition import verified_scope_path
from framework.identity.principal import AuthenticatedPrincipal
from framework.observability.enhanced_logger import get_logger
from framework.plugins.contracts import AuthPrincipal, ScopePath, ScopeRef, TenantMapping, ValidatedScopePathResolver
from framework.plugins.registry import is_builtin_provider
from framework.plugins.scope_levels import ScopeLevel, management_levels
from framework.plugins.scope_management import (
    ManagedScope,
    ScopeCreate,
    ScopeGrantChange,
    ScopeGrantList,
    ScopeGrantQuery,
    ScopeGrantTarget,
    ScopeManagement,
    ScopeManagementConflict,
    ScopeManagementDenied,
    ScopeOperation,
    ScopeRename,
)

router = APIRouter(prefix="/admin/scopes/management", tags=["admin-scopes"])
Admin = Annotated[AuthenticatedPrincipal, ScopeAdmin]
logger = get_logger()


class ScopeManagementSupport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_id: str
    operations: list[ScopeOperation]
    by_level: dict[str, list[ScopeOperation]]


def _support(provider_id: str) -> tuple[ScopeManagement, dict[str, ScopeLevel], ScopeManagementSupport]:
    directory = _get_directory_provider(provider_id)
    declaration = getattr_static(directory, "scope_management", None)
    management = declaration if isinstance(declaration, ScopeManagement) else ScopeManagement()
    operations: list[ScopeOperation] = [op for op in get_args(ScopeOperation) if callable(getattr(management, op))]
    levels = {level.id: level for level in management_levels(provider_id, directory)} if operations else {}
    by_level: dict[str, list[ScopeOperation]] = {
        level.id: [
            op for op in operations if (level.can_create if op in ("create", "rename") else level.can_grant) is True
        ]
        for level in levels.values()
    }
    return management, levels, ScopeManagementSupport(provider_id=provider_id, operations=operations, by_level=by_level)


@router.get("")
async def get_scope_management(provider_id: str, principal: Admin) -> ScopeManagementSupport:
    """List declared directory operations and those enabled by the rules at each level."""
    return _support(provider_id)[2]


def _invalid_path() -> ApiError:
    return ApiError(400, ErrorCode.SCOPE_PATH_INVALID, "Supply the complete canonical scope path.")


def _require_session_prefix(principal: AuthenticatedPrincipal, path: tuple[ScopeRef, ...]) -> None:
    if not principal.is_runtime_session:
        return
    try:
        prefix = verified_scope_path(principal)
    except (KeyError, TypeError, ValueError):
        prefix = ()
    if not prefix or path[: len(prefix)] != prefix:
        raise ApiError(
            403,
            ErrorCode.SCOPE_SESSION_HIERARCHY_FORBIDDEN,
            "Scope management is limited to this session's scope and its descendants.",
        )


async def _verify_path(
    provider_id: str, path: tuple[ScopeRef, ...], principal: AuthPrincipal, op: ScopeOperation
) -> None:
    if not path:
        # Only a new root has no existing tenant mapping. The directory creates it in the verified tenant.
        return
    resolver = _get_resolver_provider(provider_id)
    mapper = (
        None
        if is_builtin_provider(_configured_provider_id("tenant_mapping"))
        else _get_tenant_mapping_provider(provider_id)
    )
    try:
        if isinstance(resolver, ValidatedScopePathResolver):
            resolved = await resolver.resolve_validated_scope_path(principal=principal, path=path)
        else:
            resolved = await resolver.resolve_scope_path(principal=principal, scope=path[-1])
        if not isinstance(resolved, ScopePath) or tuple(s.ref for s in resolved.segments) != path:
            raise ValueError
        for index, segment in enumerate(resolved.segments):
            if segment.disabled and op not in ("list_grants", "revoke"):
                raise ValueError
            if segment.parent_ref != (path[index - 1] if index else None):
                raise ValueError
        mapping = (
            await mapper.resolve_tenant_mapping(principal=principal, scope=path[0]) if mapper is not None else None
        )
    except ValueError as exc:
        raise _invalid_path() from exc
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.SCOPE_MANAGEMENT_DENIED, "Scope access denied.") from exc
    except Exception as exc:  # noqa: BLE001 - untrusted provider failure
        raise ApiError(503, ErrorCode.SCOPE_PROVIDER_UNAVAILABLE, "Scope verification unavailable.") from exc
    if mapper is not None and (
        not isinstance(mapping, TenantMapping)
        or mapping.provider != provider_id
        or mapping.scope != path[0]
        or mapping.tenant_name != principal.tenant_name
    ):
        raise ApiError(403, ErrorCode.SCOPE_TENANT_MISMATCH, "Scope does not belong to this tenant.")


_Command = ScopeCreate | ScopeRename | ScopeGrantTarget
_Result = TypeVar("_Result", ManagedScope, ScopeGrantChange, ScopeGrantList)


def _matches(request: _Command, result: ManagedScope | ScopeGrantChange | ScopeGrantList, op: ScopeOperation) -> bool:
    if isinstance(request, ScopeCreate):
        leaf = result.path[-1]
        return (
            isinstance(result, ManagedScope)
            and result.name == request.name
            and result.path[:-1] == request.parent_path
            and leaf.provider == request.provider_id
            and leaf.scope_type == request.level
        )
    if result.path != request.path:
        return False
    if isinstance(request, ScopeRename):
        return isinstance(result, ManagedScope) and result.name == request.name and result.revision > request.revision
    if isinstance(result, ManagedScope) or result.subject != request.subject:
        return False
    if isinstance(result, ScopeGrantChange):
        return result.direct == (op == "grant")
    sources = result.inherited_from
    return (
        isinstance(request, ScopeGrantQuery)
        and len(sources) <= request.limit
        and len(set(sources)) == len(sources)
        and all(source in request.path[:-1] for source in sources)
    )


async def _execute(
    op: ScopeOperation, request: _Command, principal: AuthenticatedPrincipal, expected: type[_Result]
) -> _Result:
    if get_current_tenant() != principal.tenant_name:
        raise ApiError(
            403, ErrorCode.TENANT_CONTEXT_MISMATCH, "Scope administration requires the authenticated tenant."
        )
    if isinstance(request, ScopeCreate):
        provider_id, level, path = request.provider_id, request.level, request.parent_path
    else:
        path = request.path
        provider_id, level = path[-1].provider, path[-1].scope_type
    _require_session_prefix(principal, path)
    management, levels, support = _support(provider_id)
    if op not in support.by_level.get(level, []):
        raise ApiError(403, ErrorCode.SCOPE_OPERATION_UNSUPPORTED, "Operation unavailable at this level.")
    parent = None
    for ref in path:
        if ref.provider != provider_id or ref.scope_type not in levels or levels[ref.scope_type].parent != parent:
            raise _invalid_path()
        parent = ref.scope_type
    if isinstance(request, ScopeCreate) and levels[level].parent != parent:
        raise _invalid_path()

    actor = _plugin_principal(principal)
    await _verify_path(provider_id, path, actor, op)
    callback = getattr(management, op)
    operation_id = str(uuid4()) if op != "list_grants" else None
    target_id = path[-1].scope_id if path else provider_id

    async def audit(phase: str, resource_id: str, **details: Any) -> None:
        try:
            async with tenant_context(principal.tenant_name):
                await record_audit_event(
                    tenant_name=principal.tenant_name,
                    actor_user_id=principal.user_id,
                    actor_principal_kind=principal.principal_kind,
                    action=f"scope.{op}.{phase}",
                    resource_type="scope",
                    resource_id=resource_id,
                    before=None,
                    after={"operation_id": operation_id, **details},
                )
        except Exception as exc:  # noqa: BLE001 - owner writes cannot roll back with the audit store
            if phase == "intent":
                raise ApiError(
                    503,
                    ErrorCode.SCOPE_WRITE_NOT_STARTED,
                    "Scope write was not started because its audit record could not be saved.",
                ) from exc
            raise _unconfirmed(op, "audit", operation_id) from exc

    if operation_id is not None:
        await audit("intent", target_id, status="started", target=request.model_dump(mode="json"))
    try:
        raw = await callback(actor, request)
        if type(raw) is not expected:
            raise ValueError
        result = expected.model_validate(raw.model_dump(warnings="error"))
        if result.tenant_name != principal.tenant_name or not _matches(request, result, op):
            raise ValueError
    except ScopeManagementConflict as exc:
        if operation_id is not None:
            await audit("outcome", target_id, status="conflict", changed=False, error_type=type(exc).__name__)
        raise ApiError(409, ErrorCode.SCOPE_MANAGEMENT_CONFLICT, "Duplicate scope or stale revision.") from exc
    except ScopeManagementDenied as exc:
        if operation_id is not None:
            await audit("outcome", target_id, status="refused", changed=False, error_type=type(exc).__name__)
        raise ApiError(403, ErrorCode.SCOPE_MANAGEMENT_DENIED, "Scope management was refused.") from exc
    except Exception as exc:  # noqa: BLE001 - a provider may have committed before failing
        if operation_id is None:
            raise ApiError(502, ErrorCode.SCOPE_PROVIDER_UNAVAILABLE, "Grant lookup failed.") from exc
        await audit("outcome", target_id, status="unconfirmed", error_type=type(exc).__name__)
        raise _unconfirmed(op, "provider", operation_id) from exc

    if operation_id is not None:
        await audit(
            "outcome",
            result.path[-1].scope_id,
            status="completed",
            changed=result.changed if isinstance(result, ScopeGrantChange) else True,
            result=result.model_dump(mode="json"),
        )
    return result


def _unconfirmed(operation: ScopeOperation, stage: str, operation_id: str | None) -> ApiError:
    logger.error(
        "Scope write confirmation failed",
        event="scope.write_unconfirmed",
        data={"operation": operation, "stage": stage, "operation_id": operation_id},
    )
    return ApiError(
        502,
        ErrorCode.SCOPE_WRITE_UNCONFIRMED,
        "Check current state before retrying.",
        {"stage": stage, "operation_id": operation_id},
        retryable=False,
    )


@router.post("/create")
async def create_scope(request: ScopeCreate, principal: Admin) -> ManagedScope:
    """Create a scope under the complete parent path. Use an empty path for a new root."""
    return await _execute("create", request, principal, ManagedScope)


@router.post("/rename")
async def rename_scope(request: ScopeRename, principal: Admin) -> ManagedScope:
    """Rename a scope at the supplied revision. A stale revision returns 409."""
    return await _execute("rename", request, principal, ManagedScope)


@router.post("/grants/list")
async def list_scope_grants(request: ScopeGrantQuery, principal: Admin) -> ScopeGrantList:
    """Read direct access and provider-confirmed inherited sources for one subject and scope."""
    return await _execute("list_grants", request, principal, ScopeGrantList)


@router.post("/grants/grant")
async def grant_scope_access(request: ScopeGrantTarget, principal: Admin) -> ScopeGrantChange:
    """Grant direct access to a subject. An existing assignment returns changed=false."""
    return await _execute("grant", request, principal, ScopeGrantChange)


@router.post("/grants/revoke")
async def revoke_scope_access(request: ScopeGrantTarget, principal: Admin) -> ScopeGrantChange:
    """Remove a direct assignment if present. Inherited access may remain."""
    return await _execute("revoke", request, principal, ScopeGrantChange)
