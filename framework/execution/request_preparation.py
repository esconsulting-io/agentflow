from __future__ import annotations

from html import escape
from typing import Any

from framework.execution.runtime_context import RuntimeContext
from framework.llm.model_registry import normalize_supported_model_id
from framework.logging.enhanced_logger import get_logger
from framework.personalization import extract_personalization
from framework.services.core_user_profile import fetch_core_user_profile
from framework.services.prompt_config_service import get_prompt_config_service
from framework.services.settings_service import get_settings_service

logger = get_logger()

_BROWSER_LOCATION_NAMESPACES = ("browser_location", "location", "geolocation")
_BROWSER_LOCATION_COORD_ALIASES: dict[str, tuple[str, ...]] = {
    "latitude": ("latitude", "lat"),
    "longitude": ("longitude", "lon", "lng"),
    "accuracy_meters": ("accuracy_meters", "accuracy"),
}
_BROWSER_LOCATION_PASSTHROUGH_FIELDS = frozenset(
    {
        "timezone",
        "city",
        "region",
        "country",
        "country_code",
        "formatted_address",
        "address",
    }
)
_BROWSER_LOCATION_SCALAR_TYPES = (str, int, float, bool)


async def _load_user_settings(user_id: str) -> dict[str, Any]:
    """Load merged user settings as a dictionary."""
    settings_service = await get_settings_service()
    settings = await settings_service.get_settings(user_id=user_id)
    return settings if isinstance(settings, dict) else {}


def _extract_personalization(user_settings: dict[str, Any]) -> dict[str, str] | None:
    """Extract personalization data from user settings, or None if absent."""
    return extract_personalization(user_settings)


async def _fetch_user_profile() -> dict[str, Any]:
    """Fetch title, department, and manager status from core API.

    The shared Core profile helper is also used by CRM prompt context, so a
    request only pays one current-user GraphQL read per short TTL window.
    """
    try:
        profile = await fetch_core_user_profile()
    except Exception:  # noqa: BLE001
        logger.debug("Failed to load user profile", exc_info=True)
        return {}
    return profile.request_context_payload() if profile is not None else {}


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
) -> RuntimeContext:
    """Build per-request context used for system prompt injection."""
    request_context = RuntimeContext(
        user_company=current_user.tenant_name,
        user_timezone=client_timezone,
    )
    if current_user.name:
        request_context.user_name = current_user.name
    if current_user.email:
        request_context.user_email = current_user.email

    if isinstance(user_profile, dict):
        if user_profile.get("title"):
            request_context.user_title = user_profile["title"]
        if user_profile.get("department"):
            request_context.user_department = user_profile["department"]
        if user_profile.get("is_manager"):
            request_context.user_is_manager = True

    # Personalization is always provided; the per-agent ``personalization``
    # block assignment decides whether it renders for the executing agent.
    personalization_data = _extract_personalization(user_settings)
    if personalization_data is not None:
        request_context.personalization = personalization_data

    model_settings = user_settings.get("model", {})
    sub_agent_model = model_settings.get("subAgentModel")
    if sub_agent_model is not None:
        request_context.sub_agent_model = normalize_supported_model_id(
            sub_agent_model,
            field_name="settings.model.subAgentModel",
        )
    sub_agent_reasoning_effort = model_settings.get("subAgentReasoningEffort")
    if sub_agent_reasoning_effort is not None:
        request_context.sub_agent_reasoning_effort = sub_agent_reasoning_effort

    if prompt_configs:
        request_context.prompt_configs = prompt_configs

    if isinstance(session_context, dict) and session_context:
        browser_location = _extract_browser_location_context(session_context)
        if browser_location:
            request_context.browser_location = browser_location

        for namespace, raw in session_context.items():
            if not isinstance(raw, dict):
                continue
            renderer = _SESSION_CONTEXT_RENDERERS.get(namespace)
            if renderer is None:
                if namespace in _BROWSER_LOCATION_NAMESPACES:
                    continue
                # Unknown namespace from the SPA; skip but log once per key
                # so operators notice new fields that aren't wired into a
                # renderer yet. Can't raise — that would break rollout when
                # the SPA ships a new key before agentflow knows about it.
                logger.debug(f"session_context: no renderer for namespace '{namespace}'; skipping")
                continue
            rendered = renderer(raw)
            if rendered:
                request_context.add_runtime_prompt_block(namespace, rendered)

    return request_context


def _prompt_escape(value: Any) -> str:
    """Escape client-provided scalar values before rendering XML-ish prompt context."""
    return escape(str(value))


def _extract_browser_location_context(session_context: dict[str, Any]) -> dict[str, Any] | None:
    """Preserve browser geolocation context for tools without prompt-injecting it.

    Canonicalizes the coordinate aliases the SPA may send (``lat``/``latitude``,
    ``lon``/``lng``/``longitude``, ``accuracy``/``accuracy_meters``) into a
    single canonical key per concept so downstream tools never see the alias
    set.
    """
    for namespace in _BROWSER_LOCATION_NAMESPACES:
        raw = session_context.get(namespace)
        if not isinstance(raw, dict):
            continue
        browser_location: dict[str, Any] = {}
        for canonical, aliases in _BROWSER_LOCATION_COORD_ALIASES.items():
            for alias in aliases:
                if alias not in raw:
                    continue
                value = raw[alias]
                if value is not None and not isinstance(value, _BROWSER_LOCATION_SCALAR_TYPES):
                    continue
                browser_location[canonical] = value
                break
        for key in _BROWSER_LOCATION_PASSTHROUGH_FIELDS:
            if key not in raw:
                continue
            value = raw[key]
            if value is None or isinstance(value, _BROWSER_LOCATION_SCALAR_TYPES):
                browser_location[key] = value
        if browser_location:
            return browser_location
    return None


def _render_page_context(data: dict[str, Any]) -> str | None:
    """Render the 'page' session context key into an XML-ish prompt block."""
    page_id = data.get("page_id")
    if not isinstance(page_id, str) or not page_id.strip():
        return None

    page_label = data.get("page_label", page_id)
    lines: list[str] = ["<page_context>"]
    lines.append(f"  page: {_prompt_escape(page_label)} ({_prompt_escape(page_id)})")

    route = data.get("route")
    if isinstance(route, dict):
        path = route.get("path", "")
        query = route.get("query")
        if isinstance(query, dict) and query:
            qs = "&amp;".join(f"{_prompt_escape(k)}={_prompt_escape(v)}" for k, v in query.items())
            lines.append(f"  route: {_prompt_escape(path)}?{qs}")
        elif path:
            lines.append(f"  route: {_prompt_escape(path)}")

    docs_url = data.get("docs_url")
    if isinstance(docs_url, str) and docs_url.strip():
        lines.append(f"  docs: {_prompt_escape(docs_url.strip())}")

    llm_context = data.get("llm_context")
    if isinstance(llm_context, str) and llm_context.strip():
        lines.append("")
        lines.append(f"  {_prompt_escape(llm_context.strip())}")

    visible_data = data.get("data")
    if isinstance(visible_data, dict) and visible_data:
        lines.append("")
        lines.append("  <visible_data>")
        for key, value in visible_data.items():
            if isinstance(value, list):
                lines.append(f"    {_prompt_escape(key)}: {', '.join(_prompt_escape(v) for v in value)}")
            else:
                lines.append(f"    {_prompt_escape(key)}: {_prompt_escape(value)}")
        lines.append("  </visible_data>")

    lines.append("</page_context>")
    return "\n".join(lines)


def _render_selection_context(data: dict[str, Any]) -> str | None:
    """Render a 'selection' session context key (e.g. selected record/row).

    Expected shape (all fields optional except one identifier):
        {
            "type": "account" | "opportunity" | ...,
            "id": "...",
            "name": "...",
            "fields": {extra key/values to surface},
        }
    """
    type_ = data.get("type")
    id_ = data.get("id")
    if not isinstance(id_, str) or not id_.strip():
        return None
    lines = ["<selection_context>"]
    if isinstance(type_, str) and type_.strip():
        lines.append(f"  type: {_prompt_escape(type_.strip())}")
    lines.append(f"  id: {_prompt_escape(id_.strip())}")
    name = data.get("name")
    if isinstance(name, str) and name.strip():
        lines.append(f"  name: {_prompt_escape(name.strip())}")
    fields = data.get("fields")
    if isinstance(fields, dict) and fields:
        lines.append("  <fields>")
        for k, v in fields.items():
            lines.append(f"    {_prompt_escape(k)}: {_prompt_escape(v)}")
        lines.append("  </fields>")
    lines.append("</selection_context>")
    return "\n".join(lines)


# Namespace → renderer registry for session_context. Frontends can attach
# arbitrary dict-shaped context under a namespace key; the renderer here
# decides how (and whether) it enters the prompt. Unknown namespaces are
# silently skipped with a debug log so adding new fields on the SPA side
# doesn't break agentflow — but operators see them in the logs when they
# forget to register a renderer.
_SESSION_CONTEXT_RENDERERS: dict[str, Any] = {
    "page": _render_page_context,
    "selection": _render_selection_context,
}
