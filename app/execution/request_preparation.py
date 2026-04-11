from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.services.prompt_config_service import get_prompt_config_service
from framework.services.settings_service import get_settings_service

logger = get_logger()

_USER_PROFILE_CACHE_TTL_SEC = 300
_USER_PROFILE_CACHE_MAX_ENTRIES = 500


class _TTLLRUCache:
    """Tiny per-process TTL + LRU cache backed by OrderedDict.

    Bounded and self-evicting: oldest entry drops when size hits the cap, and
    an individual entry is treated as missing once it exceeds ``ttl_sec``.
    Thread/async safety is inherited from CPython dict atomicity — reads and
    writes are individually atomic, but callers should not interleave a read
    with a write on the same key expecting linearizability.
    """

    __slots__ = ("_store", "_max_size", "_ttl_sec")

    def __init__(self, *, max_size: int, ttl_sec: float) -> None:
        self._store: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        self._max_size = max_size
        self._ttl_sec = ttl_sec

    def get(self, key: str) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        value, written_at = entry
        if time.time() - written_at > self._ttl_sec:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return value

    def set(self, key: str, value: Any) -> None:
        if key in self._store:
            self._store[key] = (value, time.time())
            self._store.move_to_end(key)
            return
        while len(self._store) >= self._max_size:
            self._store.popitem(last=False)
        self._store[key] = (value, time.time())


_user_profile_cache = _TTLLRUCache(
    max_size=_USER_PROFILE_CACHE_MAX_ENTRIES,
    ttl_sec=_USER_PROFILE_CACHE_TTL_SEC,
)


def _update_vision_message_text(vision_parts: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """Update or insert the text part in a vision message parts list."""
    updated_parts: list[dict[str, Any]] = []
    text_part_updated = False
    for part in vision_parts:
        if isinstance(part, dict) and part.get("type") == "text" and not text_part_updated:
            updated_parts.append({"type": "text", "text": text})
            text_part_updated = True
        else:
            updated_parts.append(part)
    if not text_part_updated:
        updated_parts.insert(0, {"type": "text", "text": text})
    return updated_parts


async def _load_user_settings(user_id: str) -> dict[str, Any]:
    """Load merged user settings as a dictionary."""
    settings_service = await get_settings_service()
    settings = await settings_service.get_settings(user_id=user_id)
    return settings if isinstance(settings, dict) else {}


def _extract_personalization(user_settings: dict[str, Any]) -> dict[str, str] | None:
    """Extract personalization data from user settings, or None if absent."""
    personalization = user_settings.get("personalization")
    if not isinstance(personalization, dict):
        return None
    return {
        "baseStyleTone": personalization.get("baseStyleTone", "default"),
        "customInstructions": personalization.get("customInstructions", ""),
        "aboutUser": personalization.get("aboutUser", ""),
    }


async def _fetch_user_profile() -> dict[str, Any]:
    """Fetch title, department, and manager status from core API (cached 5min per tenant+user)."""
    from framework.context.tool_context import get_bearer_token, get_tenant_id, get_user_id

    user_id = get_user_id()
    tenant_id = get_tenant_id()
    cache_key = f"{tenant_id}:{user_id}" if tenant_id and user_id else user_id

    if cache_key:
        cached = _user_profile_cache.get(cache_key)
        if cached is not None:
            return dict(cached)

    try:
        from tools.graphql.client_singleton import get_graphql_client

        client = await get_graphql_client()
        if client is None:
            return {}
        data = await client.execute(
            "MeProfile",
            "query MeProfile { me { title department managedReps { userId } } }",
            bearer_token_override=get_bearer_token(),
        )
        me = (data or {}).get("me") if isinstance(data, dict) else None
        if not isinstance(me, dict):
            return {}
        profile: dict[str, Any] = {}
        for key in ("title", "department"):
            val = me.get(key)
            if isinstance(val, str) and val.strip():
                profile[key] = val.strip()
        managed_reps = me.get("managedReps")
        if isinstance(managed_reps, list) and len(managed_reps) > 0:
            profile["is_manager"] = True

        if cache_key:
            _user_profile_cache.set(cache_key, profile)
        return profile
    except Exception:  # noqa: BLE001
        logger.debug("Failed to load user profile", exc_info=True)
        return {}


async def _load_prompt_configs(user_id: str) -> dict[str, Any]:
    """Load effective prompt configs (defaults + user overrides) for a user."""
    prompt_config_service = await get_prompt_config_service()
    return await prompt_config_service.list_effective_prompt_configs(user_id=user_id)


def _build_request_context(
    *,
    current_user,
    user_settings: dict[str, Any],
    client_timezone: str | None,
    user_profile: dict[str, Any] | None = None,
    prompt_configs: dict[str, Any] | None = None,
    session_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build per-request context used for system prompt injection."""
    request_context: dict[str, Any] = {
        "user_name": current_user.name,
        "user_email": current_user.email,
        "user_company": current_user.tenant_name,
        "user_timezone": client_timezone,
    }

    if isinstance(user_profile, dict):
        if user_profile.get("title"):
            request_context["user_title"] = user_profile["title"]
        if user_profile.get("department"):
            request_context["user_department"] = user_profile["department"]
        if user_profile.get("is_manager"):
            request_context["user_is_manager"] = True

    personalization_data = _extract_personalization(user_settings)
    if personalization_data is not None:
        request_context["personalization"] = personalization_data

    model_settings = user_settings.get("model", {})
    sub_agent_model = model_settings.get("subAgentModel")
    if sub_agent_model is not None:
        request_context["sub_agent_model"] = sub_agent_model
    sub_agent_reasoning_effort = model_settings.get("subAgentReasoningEffort")
    if sub_agent_reasoning_effort is not None:
        request_context["sub_agent_reasoning_effort"] = sub_agent_reasoning_effort

    if prompt_configs:
        request_context["prompt_configs"] = prompt_configs

    if isinstance(session_context, dict) and session_context:
        page_data = session_context.get("page")
        if isinstance(page_data, dict):
            rendered = _render_page_context(page_data)
            if rendered:
                request_context.setdefault("runtime_prompt_blocks", {})["page"] = rendered

    return request_context


def _render_page_context(data: dict[str, Any]) -> str | None:
    """Render the 'page' session context key into an XML-ish prompt block."""
    page_id = data.get("page_id")
    if not isinstance(page_id, str) or not page_id.strip():
        return None

    page_label = data.get("page_label", page_id)
    lines: list[str] = ["<page_context>"]
    lines.append(f"  page: {page_label} ({page_id})")

    route = data.get("route")
    if isinstance(route, dict):
        path = route.get("path", "")
        query = route.get("query")
        if isinstance(query, dict) and query:
            qs = "&".join(f"{k}={v}" for k, v in query.items())
            lines.append(f"  route: {path}?{qs}")
        elif path:
            lines.append(f"  route: {path}")

    docs_url = data.get("docs_url")
    if isinstance(docs_url, str) and docs_url.strip():
        lines.append(f"  docs: {docs_url.strip()}")

    llm_context = data.get("llm_context")
    if isinstance(llm_context, str) and llm_context.strip():
        lines.append("")
        lines.append(f"  {llm_context.strip()}")

    visible_data = data.get("data")
    if isinstance(visible_data, dict) and visible_data:
        lines.append("")
        lines.append("  <visible_data>")
        for key, value in visible_data.items():
            if isinstance(value, list):
                lines.append(f"    {key}: {', '.join(str(v) for v in value)}")
            else:
                lines.append(f"    {key}: {value}")
        lines.append("  </visible_data>")

    lines.append("</page_context>")
    return "\n".join(lines)
