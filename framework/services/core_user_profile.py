"""Shared Core current-user profile lookup for request preparation and prompt blocks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.utils.core_account_status import is_core_account_unprovisioned, remember_core_account_unprovisioned
from framework.utils.shared_cache import SharedCache

logger = get_logger()

CORE_USER_PROFILE_GRAPHQL_TIMEOUT_SEC = 1.5
CORE_USER_PROFILE_GRAPHQL_MAX_ATTEMPTS = 1

_CORE_USER_PROFILE_CACHE_TTL_SEC = 120
_CORE_USER_PROFILE_CACHE_MAX_ENTRIES = 500
_CORE_USER_PROFILE_QUERY = """\
query MeProfile {
  me { userId email title department managedReps { userId } }
}"""
_CORE_USER_PROFILE_PRESENT_CACHE_KEYS = {"present", "is_manager", "user_id", "email", "title", "department"}


@dataclass(frozen=True)
class CoreUserProfile:
    user_id: str | None
    email: str | None
    title: str | None
    department: str | None
    is_manager: bool

    def request_context_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.title:
            payload["title"] = self.title
        if self.department:
            payload["department"] = self.department
        if self.is_manager:
            payload["is_manager"] = True
        return payload


_core_user_profile_cache = SharedCache(
    cache_name="core_user_profile",
    ttl_sec=_CORE_USER_PROFILE_CACHE_TTL_SEC,
    max_local_entries=_CORE_USER_PROFILE_CACHE_MAX_ENTRIES,
)
_core_user_profile_inflight_lock = asyncio.Lock()
_core_user_profile_inflight: dict[str, asyncio.Task[CoreUserProfile | None]] = {}


def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _cache_key() -> str | None:
    from framework.context.tool_context import get_tenant_id, get_user_id

    user_id = get_user_id()
    if not isinstance(user_id, str) or not user_id:
        return None
    tenant_id = get_tenant_id()
    if isinstance(tenant_id, str) and tenant_id:
        return f"{tenant_id}:{user_id}"
    return user_id


def _profile_from_me(me: dict[str, Any]) -> CoreUserProfile:
    managed_reps = me.get("managedReps")
    return CoreUserProfile(
        user_id=_clean_str(me.get("userId")),
        email=_clean_str(me.get("email")),
        title=_clean_str(me.get("title")),
        department=_clean_str(me.get("department")),
        is_manager=isinstance(managed_reps, list) and len(managed_reps) > 0,
    )


def _profile_to_cache_payload(profile: CoreUserProfile | None) -> dict[str, Any]:
    if profile is None:
        return {"present": False}
    payload: dict[str, Any] = {"present": True, "is_manager": profile.is_manager}
    if profile.user_id:
        payload["user_id"] = profile.user_id
    if profile.email:
        payload["email"] = profile.email
    if profile.title:
        payload["title"] = profile.title
    if profile.department:
        payload["department"] = profile.department
    return payload


def _profile_from_cache_payload(payload: Any) -> tuple[bool, CoreUserProfile | None]:
    if not isinstance(payload, dict):
        return False, None
    if payload.get("present") is False:
        if set(payload) != {"present"}:
            return False, None
        return True, None
    if payload.get("present") is not True:
        return False, None
    if not set(payload).issubset(_CORE_USER_PROFILE_PRESENT_CACHE_KEYS):
        return False, None
    if not isinstance(payload.get("is_manager"), bool):
        return False, None
    for field in ("user_id", "email", "title", "department"):
        value = payload.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            return False, None
    return True, CoreUserProfile(
        user_id=_clean_str(payload.get("user_id")),
        email=_clean_str(payload.get("email")),
        title=_clean_str(payload.get("title")),
        department=_clean_str(payload.get("department")),
        is_manager=payload["is_manager"],
    )


async def _get_cached_core_user_profile(cache_key: str) -> tuple[bool, CoreUserProfile | None]:
    cached = await _core_user_profile_cache.get(cache_key)
    return _profile_from_cache_payload(cached)


async def _finish_core_user_profile_fetch(cache_key: str, task: asyncio.Task[CoreUserProfile | None]) -> None:
    async with _core_user_profile_inflight_lock:
        if _core_user_profile_inflight.get(cache_key) is task:
            _core_user_profile_inflight.pop(cache_key, None)


def _schedule_core_user_profile_fetch_cleanup(cache_key: str, task: asyncio.Task[CoreUserProfile | None]) -> None:
    loop = task.get_loop()
    if loop.is_closed():
        return
    cleanup = _finish_core_user_profile_fetch(cache_key, task)
    try:
        loop.create_task(cleanup)
    except RuntimeError:
        cleanup.close()


async def _fetch_core_user_profile_uncached(cache_key: str | None) -> CoreUserProfile | None:
    from framework.context.tool_context import get_bearer_token
    from framework.services.graphql_client import get_graphql_client

    if await is_core_account_unprovisioned():
        return None

    client = await get_graphql_client()
    if client is None:
        return None

    data = await client.execute(
        "MeProfile",
        _CORE_USER_PROFILE_QUERY,
        bearer_token_override=get_bearer_token(),
        idempotent=True,
        timeout=CORE_USER_PROFILE_GRAPHQL_TIMEOUT_SEC,
        max_attempts=CORE_USER_PROFILE_GRAPHQL_MAX_ATTEMPTS,
    )
    me = data.get("me") if isinstance(data, dict) else None
    if not isinstance(me, dict):
        if isinstance(data, dict) and data.get("me") is None:
            await remember_core_account_unprovisioned()
            if cache_key:
                await _core_user_profile_cache.set(cache_key, _profile_to_cache_payload(None))
            logger.info("Skipping Core user profile because Core returned no current user")
        return None

    profile = _profile_from_me(me)
    if cache_key:
        await _core_user_profile_cache.set(cache_key, _profile_to_cache_payload(profile))
    return profile


async def fetch_core_user_profile() -> CoreUserProfile | None:
    """Fetch and cache the current Core user profile for this request's tenant/user."""

    cache_key = _cache_key()
    if not cache_key:
        return await _fetch_core_user_profile_uncached(None)

    cache_hit, profile = await _get_cached_core_user_profile(cache_key)
    if cache_hit:
        return profile

    async with _core_user_profile_inflight_lock:
        cache_hit, profile = await _get_cached_core_user_profile(cache_key)
        if cache_hit:
            return profile
        task = _core_user_profile_inflight.get(cache_key)
        if task is None:
            task = asyncio.create_task(_fetch_core_user_profile_uncached(cache_key))
            _core_user_profile_inflight[cache_key] = task
            task.add_done_callback(
                lambda completed_task, cache_key=cache_key: _schedule_core_user_profile_fetch_cleanup(
                    cache_key,
                    completed_task,
                ),
            )

    try:
        return await asyncio.shield(task)
    finally:
        if task.done():
            await _finish_core_user_profile_fetch(cache_key, task)
