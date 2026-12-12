"""Shared scaffold for ``available_<r>s`` catalog prompt blocks.

The three blocks (``available_skills``, ``available_artifacts``,
``available_knowledge_bases``) all do the same thing: bind agent_id, fetch
the agent's resource catalog from the DB intersected with a per-call scope,
guard against DB failure, and render an XML block. The differing parts —
the contextvar getter, the ``list_<r>s`` query function, and the per-item
XML — are passed in as callables.

Also hosts the tool-availability gate shared by tool-gated prompt blocks:
``tools_available`` and ``make_tool_scope_key`` both read the bound-tool
contextvar, so a block's cache key and its render guard can never disagree.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import hashlib
from typing import Any

from framework.context.tool_context import get_agent_id, get_auth_principal, get_tools
from framework.database.connection import get_database
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.prompts.block_registry import PromptBlockEmpty, SkipPromptBlockCache
from framework.security.redaction import exception_log_data
from framework.utils.prompt_read_budget import prompt_database_read

logger = get_logger()


def tools_available(*tool_names: str) -> bool:
    """Whether every ``tool_name`` is callable for this turn.

    Single source of truth for tool-gated prompt blocks: reads the
    bound-tool contextvar directly. Until an entry point resolves the agent's
    actual catalog, it cannot advertise tool-dependent capabilities.
    """
    available = get_tools()
    return available is not None and all(name in available for name in tool_names)


def make_tool_scope_key(*tool_names: str) -> Callable[[], str]:
    """Return a ``scope_key`` callable keyed by ``tools_available(*tool_names)``.

    Pairs with a ``tools_available`` render guard on the same names so cached
    content can never leak across availability states.
    """
    label = ",".join(tool_names)

    def _key() -> str:
        return f"{label}:available" if tools_available(*tool_names) else f"{label}:unavailable"

    return _key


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
        from framework.agents.access import (  # noqa: PLC0415  # LAYER-1: cycle via framework.agents.access
            can_access_admin_agents,
            principal_can_author_agent_resources,
        )

        agent_token = get_agent_id() or "_"
        scope = scope_getter()
        principal = get_auth_principal()
        policy_token = (
            f"{_runtime_policy_token()}:admin:{can_access_admin_agents(principal)}"
            f":author:{principal_can_author_agent_resources(principal)}"
        )
        if extra_scope_getter is None and scope is None:
            return f"agent:{agent_token}:scope:all:policy:{policy_token}"
        scope_token = _scope_token(scope)
        if extra_scope_getter is not None:
            scope_token = f"{scope_token}:{_scope_token(extra_scope_getter())}"
        return f"agent:{agent_token}:scope:{scope_token}:policy:{policy_token}"

    return _key


def _scope_token(scope: object) -> str:
    if scope is None:
        token = "all"
    elif isinstance(scope, (frozenset, set, list, tuple)):
        token = "|".join(sorted(str(item) for item in scope))
    else:
        token = str(scope)
    return hashlib.blake2b(token.encode("utf-8"), digest_size=8).hexdigest()


def _runtime_policy_token() -> str:
    principal = get_auth_principal()
    if principal is None:
        return "none"
    claims = principal.token_claims
    identity = claims.get("policy_snapshot_digest") or claims.get("policy_snapshot_id")
    return _scope_token(identity) if identity else "none"


def filter_runtime_resource_catalog(catalog: Sequence[Any], *, resource_type: str) -> list[Any]:
    """Remove signed-policy denials before catalog content enters the model prompt."""

    principal = get_auth_principal()
    return [
        resource
        for resource in catalog
        if runtime_resource_is_enabled(
            principal,
            resource_type=resource_type,
            resource_id=str(getattr(resource, "id", "")) or None,
            resource_name=str(getattr(resource, "name", "")),
        )
    ]


async def render_catalog_block(
    *,
    resource_label: str,
    list_func: Callable[..., Any],
    scope_getter: Callable[[], list[str] | None],
    render_xml: Callable[[Sequence[Any]], str],
    runtime_resource_type: str | None = None,
) -> str:
    """Fetch the catalog for the bound agent + scope, render via ``render_xml``.

    Raises :class:`PromptBlockEmpty` when no agent is bound, the DB lookup
    fails, or the resulting catalog is empty. ``render_xml`` only sees a
    non-empty catalog.
    """
    agent_id = get_agent_id()
    if not agent_id:
        raise PromptBlockEmpty()
    scope = scope_getter()
    if scope == []:
        raise PromptBlockEmpty()
    try:
        db = await get_database()
        async with prompt_database_read(db):
            catalog = await list_func(db=db, agent_id=agent_id, scope=scope)
    except Exception as e:  # noqa: BLE001 — block must render even if the DB is partial/unavailable
        safe_increment("prompt_block.catalog_fetch_failed", tags=[f"resource:{resource_label}"])
        logger.warning(
            "Prompt catalog fetch failed; rendering without it",
            event="prompt_block.catalog_fetch_failed",
            data={"resource": resource_label, "agent_id": agent_id, **exception_log_data(e)},
        )
        raise SkipPromptBlockCache("", reason=f"{resource_label} catalog fetch failed") from e
    if runtime_resource_type is not None:
        catalog = filter_runtime_resource_catalog(catalog, resource_type=runtime_resource_type)
    if not catalog:
        raise PromptBlockEmpty()
    return render_xml(catalog)
