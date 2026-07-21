"""
Tenant-scoped in-memory registry for KnowledgeBase instances.

This module manages the process-wide cache of loaded knowledge bases,
keyed by tenant. It is separate from KnowledgeBase to keep the KB class
focused on configuration, ingestion, and search.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase
    from framework.knowledge.search_models import Document

logger = get_logger()


def _tenant_key() -> str:
    """Get the current tenant key for registry scoping."""
    from framework.database.connection import get_current_tenant

    return get_current_tenant() or "_default"


# Tenant-scoped storage
_knowledge_bases: dict[str, dict[str, KnowledgeBase]] = {}
_name_to_id: dict[str, dict[str, str]] = {}


_INITIALIZE_TIMEOUT_SEC = 30.0


async def _initialize_for_registry(knowledge_base: KnowledgeBase, *, load_source: bool) -> None:
    """Initialize a KB before publishing it through the registry."""
    if not hasattr(knowledge_base, "initialize"):
        return
    try:
        async with asyncio.timeout(_INITIALIZE_TIMEOUT_SEC):
            await knowledge_base.initialize(load_source=load_source)
    except TimeoutError:
        logger.error(
            f"KB initialize() timed out after {_INITIALIZE_TIMEOUT_SEC}s "
            f"(kb_id={knowledge_base.id}, name={knowledge_base.name}). "
            "KB not added to registry."
        )
        raise


def _store(knowledge_base: KnowledgeBase) -> None:
    tenant = _tenant_key()
    _knowledge_bases.setdefault(tenant, {})[knowledge_base.id] = knowledge_base
    _name_to_id.setdefault(tenant, {})[knowledge_base.name] = knowledge_base.id


def _emit_cache_metric(event: str, lookup: str) -> None:
    """Emit a hit/miss metric for a KB registry lookup.

    Mirrors ``PromptBlockRegistry._emit_cache_metric`` so KB lookups have the
    same observability shape as prompt-block lookups. ``event`` is one of
    ``"hit"`` / ``"miss"``. ``lookup`` is ``"id"`` or ``"name"`` — the index
    the caller hit. Routes through ``safe_increment`` so a telemetry outage
    never breaks KB lookup.

    Cardinality is deliberately kept to (event × lookup) = 4 series total.
    Tenant id is intentionally not tagged: a multi-tenant deployment would
    explode the tag space, and the tenant-scoped registry already isolates
    per-tenant lookup behavior in the underlying dicts.
    """
    from framework.observability.metrics import safe_increment

    safe_increment(
        "kb_registry_cache",
        tags=[f"event:{event}", f"lookup:{lookup}"],
    )


async def register(knowledge_base: KnowledgeBase, auto_initialize: bool = True) -> None:
    """Register a knowledge base in the tenant-scoped registry.

    No cross-register lock: the post-init dict writes are ``setdefault`` on
    tenant-scoped sub-dicts which are atomic under CPython's GIL, and two
    concurrent ``initialize()`` calls on distinct KB instances have no
    shared state to race on. The timeout only wraps ``initialize()`` itself
    — a slow-but-progressing download on one KB can't exhaust other KBs'
    registration budgets.

    Initialize BEFORE inserting into the registry so any init failure
    (timeout or exception) leaves the registry empty for this KB instead
    of half-initialized. Lookups must only ever return KBs that finished
    ``initialize()`` successfully.
    """
    if auto_initialize:
        await _initialize_for_registry(knowledge_base, load_source=True)

    _store(knowledge_base)


async def register_runtime(knowledge_base: KnowledgeBase) -> None:
    """Register a KB with only its connection and search runtime initialized."""
    await _initialize_for_registry(knowledge_base, load_source=False)
    _store(knowledge_base)


async def replace(stale: KnowledgeBase, fresh: KnowledgeBase, auto_initialize: bool = True) -> None:
    """Atomically publish ``fresh`` in place of ``stale`` after initialization.

    The stale instance remains registered if ``fresh.initialize()`` fails, so a
    transient refresh problem cannot evict a still-serving KB from the hot path.
    """
    if auto_initialize:
        await _initialize_for_registry(fresh, load_source=True)

    _publish_replacement(stale, fresh)


async def replace_runtime(stale: KnowledgeBase, fresh: KnowledgeBase) -> None:
    """Publish a refreshed KB after connection-only runtime initialization."""
    await _initialize_for_registry(fresh, load_source=False)
    _publish_replacement(stale, fresh)


def _publish_replacement(stale: KnowledgeBase, fresh: KnowledgeBase) -> None:
    """Replace a registered instance after its caller-owned initialization."""

    tenant = _tenant_key()
    tenant_kbs = _knowledge_bases.setdefault(tenant, {})
    tenant_names = _name_to_id.setdefault(tenant, {})

    tenant_kbs[fresh.id] = fresh
    tenant_names[fresh.name] = fresh.id

    if stale.id != fresh.id and tenant_kbs.get(stale.id) is stale:
        tenant_kbs.pop(stale.id, None)
    if stale.name != fresh.name and tenant_names.get(stale.name) == stale.id:
        tenant_names.pop(stale.name, None)


def unregister(kb_id: str, kb_name: str) -> KnowledgeBase | None:
    """Remove a knowledge base from the tenant-scoped registry."""
    tenant = _tenant_key()
    knowledge_base = _knowledge_bases.get(tenant, {}).pop(kb_id, None)
    _name_to_id.get(tenant, {}).pop(kb_name, None)
    return knowledge_base


def unregister_if_current(knowledge_base: KnowledgeBase) -> KnowledgeBase | None:
    """Remove ``knowledge_base`` only if it is still the registered instance."""
    tenant = _tenant_key()
    tenant_kbs = _knowledge_bases.get(tenant, {})
    if tenant_kbs.get(knowledge_base.id) is not knowledge_base:
        return None
    tenant_kbs.pop(knowledge_base.id, None)
    tenant_names = _name_to_id.get(tenant, {})
    if tenant_names.get(knowledge_base.name) == knowledge_base.id:
        tenant_names.pop(knowledge_base.name, None)
    return knowledge_base


async def evict(kb_id: str, kb_name: str) -> None:
    """Remove and close a registered knowledge base."""
    knowledge_base = unregister(kb_id, kb_name)
    if knowledge_base is None:
        return
    try:
        await knowledge_base.close()
    except Exception as e:  # noqa: BLE001 — cache eviction must survive cleanup failures
        logger.warning(f"Failed to close evicted KB {kb_id} ({kb_name}): {e}")


def get_all() -> list[KnowledgeBase]:
    """Get all knowledge bases for the current tenant."""
    tenant = _tenant_key()
    return list(_knowledge_bases.get(tenant, {}).values())


def _lookup_by_id(tenant: str, id: str) -> KnowledgeBase | None:
    """Inner id lookup — no metric emission."""
    return _knowledge_bases.get(tenant, {}).get(id)


def _lookup_by_name(tenant: str, name: str) -> KnowledgeBase | None:
    """Inner name lookup — no metric emission."""
    kb_id = _name_to_id.get(tenant, {}).get(name)
    if kb_id is None:
        return None
    return _knowledge_bases.get(tenant, {}).get(kb_id)


def get_by_name(name: str) -> KnowledgeBase | None:
    """Get a specific knowledge base by name for the current tenant."""
    kb = _lookup_by_name(_tenant_key(), name)
    _emit_cache_metric("hit" if kb is not None else "miss", "name")
    return kb


def get_by_id(id: str) -> KnowledgeBase | None:
    """Get a specific knowledge base by ID for the current tenant."""
    kb = _lookup_by_id(_tenant_key(), id)
    _emit_cache_metric("hit" if kb is not None else "miss", "id")
    return kb


def get(id_or_name: str) -> KnowledgeBase | None:
    """Get a knowledge base by ID or name (tries ID first).

    Emits a single metric tagged ``lookup:composite`` per call — the
    id+name fallback is an internal detail of this helper, so emitting
    from both underlying lookups would double-count every call made
    with a name argument and inflate the miss rate on the dashboard.
    """
    tenant = _tenant_key()
    kb = _lookup_by_id(tenant, id_or_name) or _lookup_by_name(tenant, id_or_name)
    _emit_cache_metric("hit" if kb is not None else "miss", "composite")
    return kb


def clear(global_clear: bool = False) -> None:
    """Clear registered knowledge bases. By default clears current tenant only."""
    if global_clear:
        _knowledge_bases.clear()
        _name_to_id.clear()
    else:
        tenant = _tenant_key()
        _knowledge_bases.pop(tenant, None)
        _name_to_id.pop(tenant, None)


def count() -> int:
    """Get the number of registered knowledge bases for the current tenant."""
    tenant = _tenant_key()
    return len(_knowledge_bases.get(tenant, {}))


def is_registered(name: str) -> bool:
    """Check if a knowledge base is registered for the current tenant."""
    tenant = _tenant_key()
    return name in _name_to_id.get(tenant, {})


async def search_all(
    query: str, exclude_kbs: list[str] | None = None, **search_kwargs: Any
) -> dict[str, list[Document]]:
    """Search all registered knowledge bases for the current tenant."""
    exclude_kbs = exclude_kbs or []
    results: dict[str, list[Document]] = {}

    search_tasks = []
    kb_names = []

    tenant = _tenant_key()
    tenant_kbs = _knowledge_bases.get(tenant, {})
    for _id, kb in tenant_kbs.items():
        if kb.name not in exclude_kbs:
            search_tasks.append(kb.search(query, **search_kwargs))
            kb_names.append(kb.name)

    if search_tasks:
        search_results = await asyncio.gather(*search_tasks, return_exceptions=True)
        for name, result in zip(kb_names, search_results, strict=False):
            if isinstance(result, Exception):
                logger.warning(f"Search failed for KB '{name}': {result}")
                results[name] = []
            else:
                results[name] = result

    return results


def list_knowledge_bases(search_params: dict[str, str] | None = None) -> list[KnowledgeBase]:
    """List all knowledge bases with optional filtering."""
    all_kbs = get_all()

    if not search_params:
        return all_kbs

    filtered = all_kbs

    if "name" in search_params:
        name_filter = search_params["name"].lower()
        filtered = [kb for kb in filtered if name_filter in kb.name.lower()]

    if "description" in search_params:
        desc_filter = search_params["description"].lower()
        filtered = [kb for kb in filtered if desc_filter in kb.description.lower()]

    if "tags" in search_params:
        tag_filters = [tag.strip().lower() for tag in search_params["tags"].split(",")]
        filtered = [
            kb
            for kb in filtered
            if kb.tags and any(any(tag_filter in kb_tag.lower() for kb_tag in kb.tags) for tag_filter in tag_filters)
        ]

    if "group" in search_params:
        group_filter = search_params["group"]
        filtered = [kb for kb in filtered if kb.group == group_filter]

    return filtered
