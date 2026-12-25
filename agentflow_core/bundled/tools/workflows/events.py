"""The workflow event catalog shared by automations and goal waits.

The installation's workflow-event provider owns the catalog (``journeyEventCatalog``). Automations start on the events
that publish ``automationFilterFields`` (``surface="automation"``, with ``automationExample``); a goal waits for events
on its wait surfaces (``surface="goal_wait"``, ``waitFilterFields``). ``search_workflow_events`` is the one
model-facing read of it, and the goal wait tools validate their filters against the same parsed catalog.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
import re
from time import monotonic
from typing import Annotated, Any, Literal

from pydantic import Field

from agentflow_core.artifacts import ProgressPhrase
from agentflow_core.context.tool_context import get_auth_principal, get_is_tenant_admin, get_tenant_id, get_user_id
from agentflow_core.decorators.tool import tool
from agentflow_core.evals.context import active_eval_environment
from agentflow_core.exceptions import ToolError
from agentflow_core.plugins.workflow_events import require_workflow_event_provider
from agentflow_core.utils.validation import validate_exact_string

WorkflowEventSurface = Literal["automation", "goal_wait"]

SEARCH_WORKFLOW_EVENTS_TOOL_NAME = "search_workflow_events"
_CATALOG_TTL_SECONDS = 60
_FILTER_FIELD_TYPES = frozenset({"string", "number", "boolean", "datetime"})
_SURFACE_CATALOG_KEYS: dict[str, tuple[frozenset[str], str]] = {
    "automation": (frozenset({"entry_trigger"}), "automationFilterFields"),
    "goal_wait": (frozenset({"wait_until", "wait_for_any"}), "waitFilterFields"),
}
_QUERY_STOPWORDS = frozenset({"a", "an", "and", "the", "on", "in", "of", "or", "to", "when", "for", "is", "my"})
_FILTER_CONTRACTS: dict[str, str] = {
    "automation": (
        'An event automation\'s trigger is {"kind": "event", "event_id": <event_id>, "filters": '
        '[{"field": <filter_fields.id>, "operator": <one of that field\'s operators>, "value": <value>}]}. '
        "Copy event_id and field ids exactly, use only the listed operators and allowed_values, and include every "
        "required field. Filter so the automation fires only on what the user asked for; `example` is a ready shape."
    ),
    "goal_wait": (
        "event_filter must be a JSON object with filters or filterGroups and at least one rule: "
        '{"field": "<filter_fields.id>", "operator": "eq", "value": "<value>"}. '
        "Copy event_id and filter_fields.id exactly; do not split event_id into source/event_type and do "
        "not translate labels into aliases such as meeting_id or snake_case variants. Filter values must be "
        "literal — copy real ids from tool results (thread ids, record ids); template placeholders are rejected. "
        "Use only the operators published for the chosen field. Use default_filter when it applies; "
        "otherwise fill this shape from filter_fields."
    ),
}


@dataclass(frozen=True, slots=True)
class _CatalogCacheEntry:
    cached_at: float
    context_key: tuple[Any, ...]
    provider: object
    response: dict[str, Any]


class _CatalogCache:
    """The last validated provider response, reused only inside the same caller authority until its TTL."""

    __slots__ = ("entry",)

    def __init__(self) -> None:
        self.entry: _CatalogCacheEntry | None = None


_catalog = _CatalogCache()
_catalog_lock = asyncio.Lock()


def _catalog_error(tool_name: str, message: str) -> ToolError:
    return ToolError(
        f"journeyEventCatalog returned {message}",
        tool_name=tool_name,
        is_retryable=False,
        error_type="WORKFLOW_EVENT_CATALOG_INVALID",
    )


def _required_list(value: Any, field_name: str, tool_name: str) -> list[Any]:
    if not isinstance(value, list):
        raise _catalog_error(tool_name, f"invalid {field_name}")
    return value


def _exact(value: Any, field_name: str, tool_name: str) -> str:
    return validate_exact_string(
        value, field_name=field_name, tool_name=tool_name, error_type="WORKFLOW_EVENT_CATALOG_INVALID"
    )


def _contains_template_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return "{{" in value
    if isinstance(value, list):
        return any(_contains_template_placeholder(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_template_placeholder(item) for item in value.values())
    return False


def _string_list(value: Any, field_name: str, tool_name: str) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or not item or item.strip() != item for item in value)
    ):
        raise _catalog_error(tool_name, f"invalid {field_name}")
    return list(value)


def _filter_field(raw: Any, *, event_id: str, tool_name: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _catalog_error(tool_name, f"an invalid filter field for {event_id}")
    field_id = _exact(raw.get("id"), "filter field id", tool_name)
    path = f"{event_id}.{field_id}"
    field_type = raw.get("type")
    if not isinstance(field_type, str) or field_type not in _FILTER_FIELD_TYPES:
        raise _catalog_error(tool_name, f"invalid type for {path}")
    field: dict[str, Any] = {
        "id": field_id,
        "label": _exact(raw.get("label"), f"{path}.label", tool_name),
        "type": field_type,
        "operators": _string_list(raw.get("allowedOperators"), f"allowedOperators for {path}", tool_name),
    }
    if raw.get("allowedValues") is not None:
        field["allowed_values"] = _string_list(raw["allowedValues"], f"allowedValues for {path}", tool_name)
    if raw.get("allowedOptions") is not None:
        options = _required_list(raw["allowedOptions"], f"allowedOptions for {path}", tool_name)
        if any(not isinstance(option, dict) or set(option) != {"value", "label"} for option in options):
            raise _catalog_error(tool_name, f"invalid allowedOptions for {path}")
        field["allowed_options"] = [dict(option) for option in options]
    if raw.get("required") is not None:
        if type(raw["required"]) is not bool:
            raise _catalog_error(tool_name, f"invalid required flag for {path}")
        field["required"] = raw["required"]
    if raw.get("default") is not None:
        field["default"] = raw["default"]
    if raw.get("description") is not None:
        field["description"] = _exact(raw["description"], f"{path}.description", tool_name)
    return field


def parse_workflow_event_catalog(
    response: dict[str, Any], *, surface: WorkflowEventSurface, tool_name: str
) -> dict[str, Any]:
    """Every event offered on ``surface``, with its filter fields in model-facing form."""
    catalog = response.get("journeyEventCatalog") if isinstance(response, dict) else None
    if not isinstance(catalog, dict):
        raise _catalog_error(tool_name, "no catalog")
    surfaces, fields_key = _SURFACE_CATALOG_KEYS[surface]
    events: list[dict[str, Any]] = []
    for raw_source in _required_list(catalog.get("sources"), "sources", tool_name):
        if not isinstance(raw_source, dict):
            raise _catalog_error(tool_name, "an invalid source")
        source_label = _exact(raw_source.get("label"), "source.label", tool_name)
        for raw_event in _required_list(raw_source.get("events"), "source.events", tool_name):
            if not isinstance(raw_event, dict):
                raise _catalog_error(tool_name, "an invalid event")
            supported = _required_list(raw_event.get("supportedSurfaces"), "event.supportedSurfaces", tool_name)
            if any(not isinstance(item, str) or not item or item != item.strip() for item in supported):
                raise _catalog_error(tool_name, "invalid event.supportedSurfaces")
            if not surfaces.intersection(supported):
                continue
            if surface == "automation" and (
                raw_event.get(fields_key) is None or raw_event.get("automationExample") is None
            ):
                # Automation support publishes both owner-scoped filter fields
                # and a ready example. Goal waits have an independent surface.
                continue
            source = _exact(raw_event.get("source"), "event.source", tool_name)
            event_type = _exact(raw_event.get("eventType"), "event.eventType", tool_name)
            event_id = f"{source}.{event_type}"
            event: dict[str, Any] = {
                "event_id": event_id,
                "source": source,
                "source_label": source_label,
                "event_type": event_type,
                "label": _exact(raw_event.get("label"), "event.label", tool_name),
                "description": _exact(raw_event.get("description"), "event.description", tool_name),
                "object_types": _required_list(raw_event.get("objectTypes"), "event.objectTypes", tool_name),
                "filter_fields": [
                    _filter_field(raw_field, event_id=event_id, tool_name=tool_name)
                    for raw_field in _required_list(raw_event.get(fields_key), f"event.{fields_key}", tool_name)
                ],
            }
            if surface == "goal_wait":
                default_filter = raw_event.get("defaultWaitFilter")
                if default_filter is not None and not _contains_template_placeholder(default_filter):
                    event["default_filter"] = default_filter
            else:
                example = raw_event.get("automationExample")
                if example is not None:
                    if not isinstance(example, dict):
                        raise _catalog_error(tool_name, f"an invalid automationExample for {event_id}")
                    event["example"] = example
            events.append(event)
    return {"event_ids": [event["event_id"] for event in events], "events": events}


def _catalog_context_key() -> tuple[Any, ...] | None:
    principal = get_auth_principal()
    tenant, user = get_tenant_id(), get_user_id()
    if principal is None or tenant is None or user is None:
        return None
    # Providers can use any verified grant or credential field, not just the
    # effective user. Keep the full authority distinct without retaining tokens
    # in the cache key itself.
    authority = sha256(principal.model_dump_json().encode()).digest()
    return (tenant, user, get_is_tenant_admin(), authority)


def _cached_catalog(
    surface: WorkflowEventSurface, *, tool_name: str, context_key: tuple[Any, ...] | None, provider: object
) -> dict[str, Any] | None:
    entry = _catalog.entry
    if (
        entry is None
        or context_key is None
        or entry.context_key != context_key
        or entry.provider is not provider
        or monotonic() - entry.cached_at >= _CATALOG_TTL_SECONDS
    ):
        return None
    try:
        return parse_workflow_event_catalog(entry.response, surface=surface, tool_name=tool_name)
    except ToolError:
        # Another surface may expose an invalid part of the raw response. Never
        # pin a provider failure until TTL expiry after it has been repaired.
        _catalog.entry = None
        raise


async def load_workflow_event_catalog(surface: WorkflowEventSurface, *, tool_name: str) -> dict[str, Any]:
    """Cache validated provider responses only inside the same caller authority."""
    provider = require_workflow_event_provider()
    if active_eval_environment() is not None:
        return parse_workflow_event_catalog(
            await provider.fetch_event_catalog(tool_name=tool_name), surface=surface, tool_name=tool_name
        )
    context_key = _catalog_context_key()
    cached = _cached_catalog(surface, tool_name=tool_name, context_key=context_key, provider=provider)
    if cached is not None:
        return cached
    async with _catalog_lock:
        cached = _cached_catalog(surface, tool_name=tool_name, context_key=context_key, provider=provider)
        if cached is not None:
            return cached
        response = await provider.fetch_event_catalog(tool_name=tool_name)
        parsed = parse_workflow_event_catalog(response, surface=surface, tool_name=tool_name)
        if context_key is not None:
            _catalog.entry = _CatalogCacheEntry(monotonic(), context_key, provider, response)
        return parsed


def _query_terms(query: str) -> list[str]:
    return [term for term in re.findall(r"[a-z0-9]+", query.lower()) if term not in _QUERY_STOPWORDS]


def _event_search_text(event: dict[str, Any]) -> str:
    parts = [event["event_id"], event["source_label"], event["label"], event["description"]]
    parts.extend(field["label"] for field in event["filter_fields"])
    return " ".join(parts).lower().replace(".", " ").replace("_", " ")


def _matching_events(events: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    terms = _query_terms(query)
    if not terms:
        return events
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for index, event in enumerate(events):
        text = _event_search_text(event)
        score = sum(1 for term in terms if term in text)
        if score:
            scored.append((-score, index, event))
    return [event for _, _, event in sorted(scored, key=lambda item: (item[0], item[1]))]


SurfaceInput = Annotated[
    WorkflowEventSurface,
    Field(
        description=(
            '"automation": events an automation can start on (create_automation / update_automation triggers). '
            '"goal_wait": events a goal can wait for (wait_until / wait_for_any).'
        )
    ),
]
QueryInput = Annotated[
    str | None,
    Field(
        default=None,
        min_length=1,
        max_length=100,
        description='Words to match against event names and descriptions, such as "deal stage", "email" or "Slack".',
    ),
]
EventIdInput = Annotated[
    str | None,
    Field(
        default=None,
        min_length=3,
        max_length=241,
        description="Exact event_id to return on its own, such as mail.email_received.",
    ),
]


@tool(
    name=SEARCH_WORKFLOW_EVENTS_TOOL_NAME,
    label="Search Workflow Events",
    description=(
        'List the events an automation can start on (surface="automation") or a goal can wait for '
        '(surface="goal_wait"), with each event\'s filter fields: their ids, value types, operators, allowed '
        'values and, for automations, a ready example. query matches names and descriptions ("deal stage", '
        '"email", "Slack mention"); event_id returns one exact event. Returns {surface, event_ids, events: '
        "[{event_id, label, description, object_types, filter_fields: [{id, label, type, operators, "
        "allowed_values?, required?, default?}], example? | default_filter?}], filter_contract}. Use the filters so "
        "an automation or wait fires only on what the user asked for. event_ids always lists every event on the "
        "surface, so a query with no match still shows what exists."
    ),
    tags=["workflow", "automation", "goal", "event"],
    group="Workflows",
    icon="agentic-playbook",
    progress_updates=(ProgressPhrase(phase="searching_events", status="Checking workflow events..."),),
)
async def search_workflow_events(
    surface: SurfaceInput,
    query: QueryInput = None,
    event_id: EventIdInput = None,
) -> dict[str, Any]:
    """Search the shared workflow event catalog for automations or goal waits."""
    tool_name = SEARCH_WORKFLOW_EVENTS_TOOL_NAME
    if query is not None and event_id is not None:
        raise ToolError(
            "Pass either query or event_id, not both.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    catalog = await load_workflow_event_catalog(surface, tool_name=tool_name)
    events: list[dict[str, Any]] = catalog["events"]
    if event_id is not None:
        exact_event_id = validate_exact_string(event_id, field_name="event_id", tool_name=tool_name)
        events = [event for event in events if event["event_id"] == exact_event_id]
        if not events:
            raise ToolError(
                f"No {surface} event is {exact_event_id}; valid event_ids: {', '.join(catalog['event_ids'])}",
                tool_name=tool_name,
                is_retryable=False,
                error_type="WORKFLOW_EVENT_NOT_FOUND",
            )
    elif query is not None:
        events = _matching_events(events, query)
    return {
        "surface": surface,
        "event_ids": catalog["event_ids"],
        "events": [{key: value for key, value in event.items() if key != "source_label"} for event in events],
        "filter_contract": _FILTER_CONTRACTS[surface],
    }
