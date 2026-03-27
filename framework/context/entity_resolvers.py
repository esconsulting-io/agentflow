"""
Entity Resolver Registry — @entity_resolver decorator.

Provides pluggable resolution of @ mention context refs. Each resolver
handles a ``system`` key (e.g. "crm", "slack") and returns a list of
entity context dicts suitable for injection into the user turn via
``add_prompt_context``.

Usage:
    from framework.context.entity_resolvers import entity_resolver

    @entity_resolver("crm")
    async def resolve_crm_entities(refs: list[dict]) -> list[dict]:
        ...
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

EntityResolverFn = Callable[[list[dict[str, Any]]], Coroutine[Any, Any, list[dict[str, Any]]]]

_resolvers: dict[str, EntityResolverFn] = {}


def register_entity_resolver(system: str, resolver: EntityResolverFn) -> None:
    _resolvers[system] = resolver
    logger.debug("Registered entity resolver for system '%s'", system)


def entity_resolver(system: str) -> Callable[[EntityResolverFn], EntityResolverFn]:
    """Decorator to register an entity resolver for a system.

    Usage:
        @entity_resolver("crm")
        async def resolve_crm_entities(refs: list[dict]) -> list[dict]:
            ...
    """

    def decorator(fn: EntityResolverFn) -> EntityResolverFn:
        register_entity_resolver(system, fn)
        return fn

    return decorator


async def resolve_entities(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group refs by system and run matching resolvers in parallel.

    Unknown systems are logged and skipped. Resolver failures are non-fatal.
    """
    if not refs:
        return []

    by_system: dict[str, list[dict[str, Any]]] = {}
    for ref in refs:
        system = ref.get("system", "")
        if system:
            by_system.setdefault(system, []).append(ref)

    tasks: list[tuple[str, Coroutine]] = []
    for system, system_refs in by_system.items():
        resolver = _resolvers.get(system)
        if resolver:
            tasks.append((system, resolver(system_refs)))
        else:
            logger.warning("No entity resolver registered for system '%s'", system)

    if not tasks:
        return []

    results = await asyncio.gather(
        *(t[1] for t in tasks), return_exceptions=True
    )

    entities: list[dict[str, Any]] = []
    for (system, _), result in zip(tasks, results):
        if isinstance(result, Exception):
            logger.warning(
                "%s entity resolver failed (non-fatal): %s", system, result
            )
        elif isinstance(result, list):
            entities.extend(result)

    return entities
