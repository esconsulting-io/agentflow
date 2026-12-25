"""Shape-preserving merge for validated settings: object sections merge and lists replace."""

from typing import Any

from agentflow_core.utils.json_types import JsonObject

_SETTINGS_MISSING: object = object()


def merge_settings_objects(base: JsonObject, override: JsonObject) -> JsonObject:
    result: dict[str, Any] = {}
    for key, base_value in base.items():
        override_value = override.get(key, _SETTINGS_MISSING)
        if isinstance(base_value, dict):
            nested_override = override_value if isinstance(override_value, dict) else {}
            result[key] = merge_settings_objects(base_value, nested_override)
        elif override_value is _SETTINGS_MISSING:
            result[key] = list(base_value) if isinstance(base_value, list) else base_value
        else:
            result[key] = list(override_value) if isinstance(override_value, list) else override_value
    for key, override_value in override.items():
        if key in result:
            continue
        if isinstance(override_value, dict):
            result[key] = merge_settings_objects(override_value, {})
        elif isinstance(override_value, list):
            result[key] = list(override_value)
        else:
            result[key] = override_value
    return result
