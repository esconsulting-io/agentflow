from __future__ import annotations

from html import escape
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agentflow_core.evals.reference import eval_environment_now
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.personalization import extract_personalization
from agentflow_core.plugins.request_profiles import RequestUserProfile, request_user_profile_provider_registry

logger = get_logger()


def _extract_personalization(user_settings: dict[str, Any]) -> dict[str, str] | None:
    """Extract personalization data from user settings, or None if absent."""
    return extract_personalization(user_settings)


async def fetch_user_profile() -> RequestUserProfile | None:
    """Best-effort request enrichment through the configured extension provider."""
    provider = request_user_profile_provider_registry.get()
    if provider is None:
        return None
    try:
        profile = await provider()
        if profile is not None and not isinstance(profile, RequestUserProfile):
            raise TypeError("request user-profile providers must return RequestUserProfile or None")
    except Exception:  # noqa: BLE001 - request profile enrichment is optional and provider failures are logged
        logger.debug("Failed to load user profile", exc_info=True)
        return None
    return profile


def build_request_context(
    *,
    current_user,
    user_settings: dict[str, Any],
    user_timezone: str | None,
    user_profile: RequestUserProfile | None = None,
    prompt_configs: dict[str, Any] | None = None,
    session_context: dict[str, Any] | None = None,
) -> RuntimeContext:
    """Build per-request context used for system prompt injection."""
    request_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        user_company=current_user.tenant_name,
        user_timezone=user_timezone,
        memory_enabled=user_settings["capabilities"]["memoryEnabled"],
        chat_search_enabled=user_settings["capabilities"]["chatSearchEnabled"],
        budget_context=current_user.runtime_budget_context,
    )
    if current_user.name:
        request_context.user_name = current_user.name
    if current_user.email:
        request_context.user_email = current_user.email

    if user_profile is not None:
        if user_profile.title:
            request_context.user_title = user_profile.title
        if user_profile.department:
            request_context.user_department = user_profile.department
        if user_profile.is_manager:
            request_context.user_is_manager = True

    # Personalization hydrates the direct invocation's ``current_user`` block.
    # ``RuntimeContext.for_child_agent`` removes it before delegated execution.
    personalization_data = _extract_personalization(user_settings)
    if personalization_data is not None:
        request_context.personalization = personalization_data

    if prompt_configs:
        request_context.prompt_configs = prompt_configs

    if isinstance(session_context, dict) and session_context:
        request_context.artifact_viewer_id = session_context.get("artifact_viewer_id")
        for namespace, raw in session_context.items():
            if not isinstance(raw, dict):
                continue
            renderer = _SESSION_CONTEXT_RENDERERS.get(namespace)
            if renderer is None:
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


def render_local_date_context(timezone_name: str, *, eval_environment: str | None) -> str | None:
    """The user's calendar date when this turn was sent, for the turn's own user message.

    Turn anchors are UTC (``<sent_at utc>``), so late evening in the Americas already reads as tomorrow; relative
    dates ("tomorrow", "Friday") must be worked out from this local date instead. The block is persisted with the
    turn, so every later rebuild of that turn renders the same date.
    """
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown client timezone; no local date on the turn", event="prompt.local_date.unknown_zone")
        return None
    today = eval_environment_now(eval_environment).astimezone(zone).date()
    return f'<local_date timezone="{escape(timezone_name)}">{today.strftime("%A")}, {today.isoformat()}</local_date>'


def _prompt_escape(value: Any) -> str:
    """Escape client-provided scalar values before rendering XML-ish prompt context."""
    return escape(str(value))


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


def _isolate_evaluation_settings(
    request: Any,
    user_settings: dict[str, Any],
    *,
    is_evaluation: bool,
) -> dict[str, Any]:
    """Exclude the initiator's private context before evaluation prompt preparation."""
    if not is_evaluation:
        return user_settings
    request.session_context = None
    return {
        **user_settings,
        "personalization": None,
        "capabilities": {
            **user_settings["capabilities"],
            "memoryEnabled": False,
            "memoryLearningEnabled": False,
            "chatSearchEnabled": False,
        },
    }
