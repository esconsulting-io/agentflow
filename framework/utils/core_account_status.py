"""Shared helpers for Core account availability checks."""

from __future__ import annotations

from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.utils.shared_cache import SharedCache

_CORE_NO_ACCOUNT_CACHE_TTL_SEC = 600
_CORE_NO_ACCOUNT_CACHE_MAX_ENTRIES = 10_000
_CORE_NO_ACCOUNT_CACHE_METRIC = "core_account.unprovisioned_cache"

logger = get_logger()

_core_no_account_cache = SharedCache(
    cache_name="core_no_account",
    ttl_sec=_CORE_NO_ACCOUNT_CACHE_TTL_SEC,
    max_local_entries=_CORE_NO_ACCOUNT_CACHE_MAX_ENTRIES,
)


def _core_account_cache_key() -> str | None:
    from framework.context.tool_context import get_tenant_id, get_user_id

    user_id = get_user_id()
    if not isinstance(user_id, str) or not user_id:
        return None
    tenant_id = get_tenant_id()
    if isinstance(tenant_id, str) and tenant_id:
        return f"{tenant_id}:{user_id}"
    return user_id


def _cache_scope_tag(cache_key: str) -> str:
    return "scope:tenant_user" if ":" in cache_key else "scope:user"


def _emit_cache_event(event: str, cache_key: str) -> None:
    safe_increment(_CORE_NO_ACCOUNT_CACHE_METRIC, tags=[f"event:{event}", _cache_scope_tag(cache_key)])


async def is_core_account_unprovisioned() -> bool:
    """Return True when Core recently returned NO_ACCOUNT_FOUND for this user."""

    cache_key = _core_account_cache_key()
    if cache_key is None:
        return False
    cached = await _core_no_account_cache.get(cache_key)
    is_unprovisioned = isinstance(cached, dict) and cached.get("no_account") is True
    if is_unprovisioned:
        _emit_cache_event("hit", cache_key)
    return is_unprovisioned


async def remember_core_account_unprovisioned() -> None:
    """Record a short-lived NO_ACCOUNT_FOUND result for the current tenant/user."""

    cache_key = _core_account_cache_key()
    if cache_key is None:
        return
    await _core_no_account_cache.set(cache_key, {"no_account": True})
    _emit_cache_event("remember", cache_key)
    logger.info(
        "Remembered Core no-account result for the current user",
        event="core_account.unprovisioned_cache.remembered",
        data={"scope": _cache_scope_tag(cache_key).removeprefix("scope:"), "ttl_sec": _CORE_NO_ACCOUNT_CACHE_TTL_SEC},
    )
