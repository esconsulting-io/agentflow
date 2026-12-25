"""Invoke optional scope guards in the caller's reference-writing transaction."""

from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.plugins.contracts import ScopeWriteRequest, TransactionalScopeWriteValidator
from agentflow_core.plugins.registry import PluginProviderNotFoundError, plugin_registry


class ScopeWriteValidationError(ValueError):
    """A provider rejected a formal scope reference write, rather than unrelated input."""


async def validate_scope_writes_in_session(session: AsyncSession, requests: Sequence[ScopeWriteRequest]) -> None:
    """Validate a complete write batch without acquiring or committing a session.

    Caller-owned multi-write transactions can guard their full reference set
    before the first write. Providers own deterministic lock ordering and reuse
    of locks within that transaction. No guard is required for other providers.
    """
    batches: dict[str, list[ScopeWriteRequest]] = defaultdict(list)
    for request in requests:
        batches[request.scope.provider].append(request)
    for provider in sorted(batches):
        try:
            resolver = plugin_registry.get_scope_resolver(provider)
        except PluginProviderNotFoundError:
            continue
        if isinstance(resolver, TransactionalScopeWriteValidator):
            try:
                await resolver.validate_scope_writes_in_session(session=session, requests=tuple(batches[provider]))
            except ValueError as exc:
                raise ScopeWriteValidationError(str(exc)) from exc
