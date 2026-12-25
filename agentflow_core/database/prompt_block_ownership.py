"""Guard prompt ownership without loading prompt registrations during database startup."""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.plugins.contracts import PluginProviderUnavailableError, ScopeRef, ScopeWriteRequest
from agentflow_core.plugins.scope_lifecycle import validate_scope_writes_in_session


class PromptBlockOwnershipError(ValueError):
    """A prompt ownership write cannot retain the supplied scope."""


async def validate_prompt_block_owners_in_session(
    session: AsyncSession, owners: Sequence[Mapping[str, Any] | None]
) -> None:
    """Validate the complete ownership batch in its actual writing transaction."""
    try:
        requests = tuple(
            ScopeWriteRequest(scope=ScopeRef.model_validate(owner)) for owner in owners if owner is not None
        )
        await validate_scope_writes_in_session(session, requests)
    except ValueError:
        raise PromptBlockOwnershipError("Scope is unavailable") from None
    except PluginProviderUnavailableError:
        raise PluginProviderUnavailableError("Prompt-block ownership validation is temporarily unavailable.") from None
