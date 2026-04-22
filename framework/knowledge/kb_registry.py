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
    if auto_initialize and hasattr(knowledge_base, "initialize"):
        try:
            async with asyncio.timeout(_INITIALIZE_TIMEOUT_SEC):
                await knowledge_base.initialize()
        except TimeoutError:
            logger.error(
                f"KB initialize() timed out after {_INITIALIZE_TIMEOUT_SEC}s "
                f"(kb_id={knowledge_base.id}, name={knowledge_base.name}). "
                "KB not added to registry."
            )
            raise

    tenant = _tenant_key()
    _knowledge_bases.setdefault(tenant, {})[knowledge_base.id] = knowledge_base
    _name_to_id.setdefault(tenant, {})[knowledge_base.name] = knowledge_base.id


def unregister(kb_id: str, kb_name: str) -> None:
    """Remove a knowledge base from the tenant-scoped registry."""
    tenant = _tenant_key()
    _knowledge_bases.get(tenant, {}).pop(kb_id, None)
    _name_to_id.get(tenant, {}).pop(kb_name, None)


def get_all() -> list[KnowledgeBase]:
    """Get all knowledge bases for the current tenant."""
    tenant = _tenant_key()
    return list(_knowledge_bases.get(tenant, {}).values())


def get_by_name(name: str) -> KnowledgeBase | None:
    """Get a specific knowledge base by name for the current tenant."""
    tenant = _tenant_key()
    kb_id = _name_to_id.get(tenant, {}).get(name)
    if kb_id is None:
        return None
    return _knowledge_bases.get(tenant, {}).get(kb_id)


def get_by_id(id: str) -> KnowledgeBase | None:
    """Get a specific knowledge base by ID for the current tenant."""
    tenant = _tenant_key()
    return _knowledge_bases.get(tenant, {}).get(id)


def get(id_or_name: str) -> KnowledgeBase | None:
    """Get a knowledge base by ID or name (tries ID first)."""
    kb = get_by_id(id_or_name)
    if kb is not None:
        return kb
    return get_by_name(id_or_name)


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
