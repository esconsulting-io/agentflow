"""Deep-copy recursive merge for generic JSON documents; explicit replacement values win."""

import copy
from typing import Any


def merge_json_objects(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge JSON object config; later scoped overrides win."""

    merged = copy.deepcopy(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = merge_json_objects(current, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged
