"""Resolve provider-owned visibility for explicit tenant-admin conversation browsing."""

from collections.abc import Sequence

from fastapi import Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.scope_payload import scope_path_payload
from agentflow_core.app.endpoints.scope_selection import resolve_verified_scope_selection
from agentflow_core.app.scope_headers import selected_scope_headers_present
from agentflow_core.config.settings import settings
from agentflow_core.conversation_visibility import ConversationReadVisibility
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.contracts import (
    ConversationScopePolicy,
    ScopeDirectoryError,
    ScopeOption,
    ScopePath,
)
from agentflow_core.plugins.registry import PluginProviderNotFoundError, plugin_registry
from agentflow_core.utils.validation import is_exact_str


async def resolve_conversation_read_visibility(
    request: Request,
    current_user: AuthenticatedPrincipal,
    *,
    policy_only: bool = False,
) -> ConversationReadVisibility | None:
    if not selected_scope_headers_present(request):
        return None
    # Counts and artifacts historically ignore selections. Check the configured
    # resolver before parsing headers so a caller cannot choose the fallback.
    try:
        resolver = plugin_registry.get_scope_resolver(settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER.strip())
    except PluginProviderNotFoundError as exc:
        raise ApiError(503, ErrorCode.SCOPE_RESOLVER_UNAVAILABLE, "Conversation scope policy unavailable.") from exc
    if policy_only and not isinstance(resolver, ConversationScopePolicy):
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
    try:
        if isinstance(resolver, ConversationScopePolicy):
            rule = resolver.conversation_read_scope(path=path)
        else:
            rule = {"product": "tenant", "tenant": "tenant", "account": "exact", "hq": frozenset({"account"})}.get(
                leaf.scope_type
            )
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.SELECTED_SCOPE_DENIED, "Conversation scope denied.") from exc
    except Exception as exc:
        raise ApiError(503, ErrorCode.SCOPE_RESOLVER_UNAVAILABLE, "Conversation scope policy unavailable.") from exc
    if type(rule) is str and rule == "tenant" and len(path.segments) == 1:
        return ConversationReadVisibility(current_user.tenant_name, None)
    if type(rule) is str and rule == "exact":
        paths = (path,)
    elif type(rule) is frozenset and rule and all(type(kind) is str and is_exact_str(kind) for kind in rule):
        try:
            if provider != settings.AGENTFLOW_SCOPE_DIRECTORY_PROVIDER:
                raise ValueError("Selected scope directory is not configured")
            directory = plugin_registry.get_scope_directory_provider(provider)
            # Forward only server-resolved metadata; its vocabulary belongs to
            # the provider (for example, the root needed by its child directory).
            principal = to_plugin_auth_principal(current_user, extra_metadata=path.segments[-1].metadata)
            options = await directory.list_scope_options(principal=principal, parent=leaf)
            if isinstance(resolver, ConversationScopePolicy) and (
                not isinstance(options, Sequence) or isinstance(options, (str, bytes))
            ):
                raise ValueError("Invalid directory answer")
            children = tuple(options)
            if any(
                (isinstance(resolver, ConversationScopePolicy) and not isinstance(child, ScopeOption))
                or child.parent_ref != leaf
                or child.ref.provider != provider
                or child.ref.scope_type not in rule
                or child.disabled
                for child in children
            ):
                raise ValueError("Scope directory returned an unauthorized child")
            paths = (path, *(ScopePath(segments=(*path.segments, child)) for child in children))
        except (ValueError, TypeError, PermissionError) as exc:
            raise ApiError(
                403, ErrorCode.SELECTED_SCOPE_DENIED, "Conversation scope is invalid or no longer authorized."
            ) from exc
        except Exception as exc:
            raise ApiError(
                503, ErrorCode.SCOPE_DIRECTORY_UNAVAILABLE, "Conversation scope directory is temporarily unavailable."
            ) from exc
    else:
        raise ApiError(403, ErrorCode.CONVERSATION_SCOPE_UNSUPPORTED, "Conversation scope type is not supported.")
    keys = tuple(sorted({canonical_scope_partition(current_user.tenant_name, scope_path_payload(p)) for p in paths}))
    return ConversationReadVisibility(current_user.tenant_name, keys)
