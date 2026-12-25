"""Shape-tolerant field accessors for chat events, whether typed ``Event`` objects or their JSON dicts."""

from typing import Any

from agentflow_core.models.executable import Event
from agentflow_core.utils.json_types import JsonObject


def event_type_value(event: Any) -> str | None:
    if isinstance(event, Event):
        return event.type.value
    if isinstance(event, dict):
        raw_type = event.get("type")
        return raw_type if isinstance(raw_type, str) else None
    return None


def event_metadata(event: Any) -> JsonObject:
    if isinstance(event, Event):
        metadata = event.metadata
        if metadata is None:
            return {}
        return {
            "icon": metadata.icon,
            "display_name": metadata.display_name,
            "description": metadata.description,
            "content_type": metadata.content_type,
            **(metadata.additional_data or {}),
        }
    if isinstance(event, dict):
        metadata = event.get("metadata")
        return metadata if isinstance(metadata, dict) else {}
    return {}


def event_call_ids(event: Any) -> tuple[str | None, str | None, str | None]:
    if isinstance(event, Event):
        return event.call_id, event.parent_call_id, event.root_call_id
    if isinstance(event, dict):
        return event.get("call_id"), event.get("parent_call_id"), event.get("root_call_id")
    return None, None, None
