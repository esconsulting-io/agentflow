"""Deep-copy recursive merge for generic JSON documents; explicit replacement values win."""

import copy

from agentflow_core.utils.json_types import JsonObject


def merge_json_objects(base: JsonObject, override: JsonObject) -> JsonObject:
    """Deep-merge JSON object config; later scoped overrides win."""

    merged = copy.deepcopy(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = merge_json_objects(current, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged
