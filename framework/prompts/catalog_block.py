"""Shared scaffold for ``available_<r>s`` catalog prompt blocks.

The three blocks (``available_skills``, ``available_artifacts``,
``available_knowledge_bases``) all do the same thing: bind agent_id, fetch
the agent's resource catalog from the DB intersected with a per-call scope,
guard against DB failure, and render an XML block. The differing parts —
the contextvar getter, the ``list_<r>s`` query function, and the per-item
XML — are passed in as callables.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import hashlib
from typing import Any

from framework.context.tool_context import get_agent_id
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.prompts.block_registry import PromptBlockEmpty, SkipPromptBlockCache

logger = get_logger()


def make_scope_key(
    scope_getter: Callable[[], list[str] | None],
    extra_scope_getter: Callable[[], object] | None = None,
) -> Callable[[], str]:
    """Return a ``scope_key`` callable for ``@prompt_block(scope_key=...)``.

    Hashes the current scope contextvar value so the block's cache key
    separates calls that pass different per-request allowlists. Returns
    ``""`` when scope is unset (meaning "all agent-assigned resources"),
    which keeps the unscoped cache entry shared across callers. An optional
    second getter adds another request-scoped dimension, such as the exact
    callable tool set required by a capability catalog.

    The hash is 16 hex chars (64-bit) — per-tenant collision risk is
    effectively zero; adding the extra bytes over 32-bit costs nothing on
    a cache key that already includes tenant/user/agent/block.
    """

    def _key() -> str:
        agent_token = get_agent_id() or "_"
        scope = scope_getter()
        if extra_scope_getter is None and scope is None:
            return f"agent:{agent_token}:scope:all"
        scope_token = _scope_token(scope)
        if extra_scope_getter is not None:
            scope_token = f"{scope_token}:{_scope_token(extra_scope_getter())}"
        return f"agent:{agent_token}:scope:{scope_token}"

    return _key


def _scope_token(scope: object) -> str:
    if scope is None:
        token = "all"
    elif isinstance(scope, (frozenset, set, list, tuple)):
        token = "|".join(sorted(str(item) for item in scope))
    else:
        token = str(scope)
    return hashlib.blake2b(token.encode("utf-8"), digest_size=8).hexdigest()


async def render_catalog_block(
    *,
    resource_label: str,
    list_func: Callable[..., Any],
    scope_getter: Callable[[], list[str] | None],
    render_xml: Callable[[Sequence[Any]], str],
) -> str:
    """Fetch the catalog for the bound agent + scope, render via ``render_xml``.

    Raises :class:`PromptBlockEmpty` when no agent is bound, the DB lookup
    fails, or the resulting catalog is empty. ``render_xml`` only sees a
    non-empty catalog.
    """
    agent_id = get_agent_id()
    if not agent_id:
        raise PromptBlockEmpty()
    try:
        db = await get_database()
        catalog = await list_func(db=db, agent_id=agent_id, scope=scope_getter())
    except Exception as e:  # noqa: BLE001 — block must render even if the DB is partial/unavailable
        safe_increment("prompt_block.catalog_fetch_failed", tags=[f"resource:{resource_label}"])
        logger.debug(f"DB {resource_label} fetch skipped for agent_id={agent_id}: {e}")
        raise SkipPromptBlockCache("", reason=f"{resource_label} catalog fetch failed") from e
    if not catalog:
        raise PromptBlockEmpty()
    return render_xml(catalog)
