"""Bind Prompt Builder operations to verified scopes and safe scope-write errors."""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.scope_selection import principal_with_verified_scope, resolve_verified_scope_selection
from agentflow_core.context.tool_context import set_auth_principal
from agentflow_core.database.prompt_block_ownership import PromptBlockOwnershipError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import PluginProviderUnavailableError


def prompt_block_scope_unavailable() -> ApiError:
    return ApiError(
        503, ErrorCode.PROMPT_BLOCK_SCOPE_UNAVAILABLE, "Prompt-block ownership validation is temporarily unavailable."
    )


def prompt_block_scope_invalid() -> ApiError:
    return ApiError(422, ErrorCode.PROMPT_BLOCK_SCOPE_INVALID, "Prompt-block ownership scope is unavailable.")


@contextmanager
def prompt_block_scope_write_errors() -> Iterator[None]:
    try:
        yield
    except PluginProviderUnavailableError:
        raise prompt_block_scope_unavailable() from None
    except PromptBlockOwnershipError:
        raise prompt_block_scope_invalid() from None


async def bind_prompt_block_scope(
    request: Request,
    current_user: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    selection = await resolve_verified_scope_selection(request, current_user, scope_label="Prompt blocks")
    if selection is not None:
        provider, path = selection
        current_user = principal_with_verified_scope(current_user, provider_id=provider, scope_path=path)
    set_auth_principal(current_user)
    return current_user
