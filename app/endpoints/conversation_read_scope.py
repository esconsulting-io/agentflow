"""Resolve hierarchical visibility for explicit tenant-admin conversation browsing.

Personal chat reads retain their existing grant checks and exact runtime
partition. Tenant-admin HQ reads additionally include authorized child accounts.
"""

from fastapi import Request

from app.api_errors import ApiError
from app.endpoints.scope_payload import scope_path_payload
from app.endpoints.scope_selection import resolve_verified_scope_selection
from app.scope_headers import selected_scope_headers_present
from config.settings import settings
from framework.conversation_visibility import ConversationReadVisibility
from framework.database.connection import get_current_tenant
from framework.error_codes import ErrorCode
from framework.execution.runtime_scope_keys import canonical_scope_partition
from framework.identity.principal import AuthenticatedPrincipal
from framework.plugins.contracts import PluginProviderUnavailableError, ScopeDirectoryError, ScopePath
from framework.plugins.principal_adapter import to_plugin_auth_principal
from framework.plugins.registry import PluginProviderNotFoundError, plugin_registry


async def resolve_conversation_read_visibility(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> ConversationReadVisibility | None:
    if not selected_scope_headers_present(request):
        return None
    if current_user.is_runtime_session:
        raise ApiError(
            403,
            ErrorCode.RUNTIME_SCOPE_OVERRIDE_DENIED,
            "Runtime session scope cannot be overridden by request headers.",
        )
    if get_current_tenant() != current_user.tenant_name:
        raise ApiError(
            403, ErrorCode.CONVERSATION_TENANT_MISMATCH, "Conversation scope does not match the authenticated tenant."
        )
    try:
        selection = await resolve_verified_scope_selection(request, current_user, scope_label="Conversation")
    except ScopeDirectoryError as exc:
        raise ApiError(
            503, ErrorCode.SCOPE_RESOLVER_UNAVAILABLE, "Conversation scope resolution is temporarily unavailable."
        ) from exc
    if selection is None:
        raise RuntimeError("scope selection headers were present")
    provider, path = selection
    leaf = path.leaf
    if len(path.segments) == 1 and leaf.scope_type in {"product", "tenant"}:
        return ConversationReadVisibility(current_user.tenant_name, None)
    if leaf.scope_type == "account":
        paths = (path,)
    elif leaf.scope_type == "hq":
        try:
            if provider != settings.AGENTFLOW_SCOPE_DIRECTORY_PROVIDER:
                raise ValueError("Selected scope directory is not configured")
            directory = plugin_registry.get_scope_directory_provider(provider)
            # Forward only server-resolved metadata; its vocabulary belongs to
            # the provider (for example, the root needed by its child directory).
            principal = to_plugin_auth_principal(current_user, extra_metadata=path.segments[-1].metadata)
            children = await directory.list_scope_options(principal=principal, parent=leaf)
            if any(
                child.parent_ref != leaf
                or child.ref.provider != provider
                or child.ref.scope_type != "account"
                or child.disabled
                for child in children
            ):
                raise ValueError("Scope directory returned an unauthorized child")
            paths = (path, *(ScopePath(segments=(*path.segments, child)) for child in children))
        except (PluginProviderNotFoundError, PluginProviderUnavailableError, ScopeDirectoryError) as exc:
            raise ApiError(
                503, ErrorCode.SCOPE_DIRECTORY_UNAVAILABLE, "Conversation scope directory is temporarily unavailable."
            ) from exc
        except (TypeError, ValueError) as exc:
            raise ApiError(
                403, ErrorCode.SELECTED_SCOPE_DENIED, "Conversation scope is invalid or no longer authorized."
            ) from exc
    else:
        raise ApiError(403, ErrorCode.CONVERSATION_SCOPE_UNSUPPORTED, "Conversation scope type is not supported.")
    keys = tuple(sorted({canonical_scope_partition(current_user.tenant_name, scope_path_payload(p)) for p in paths}))
    return ConversationReadVisibility(current_user.tenant_name, keys)
