# path: framework/utils/example.py
from typing import Any


def helper(row: dict[str, Any]) -> dict[str, Any]:  # outside database/services/endpoints
    return row
