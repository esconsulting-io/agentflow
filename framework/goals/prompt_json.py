"""JSON rendering helpers for goal prompt fragments."""

from __future__ import annotations

import json
from typing import Any


def json_for_goal_prompt(payload: dict[str, Any]) -> str:
    """Render JSON for prompt inclusion without accidental markup delimiters."""
    rendered = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return rendered.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
