"""JSON parsing helpers for policy-native guardrail models."""

from __future__ import annotations

import json
from typing import Any

from framework.utils.serialization import cleanup_json_response


def build_policy_native_messages(*, policy: str, user_text: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": f"{policy}\n\nReasoning: high"},
        {"role": "user", "content": user_text},
    ]


def extract_json_object(content: object) -> dict[str, Any] | None:
    if not isinstance(content, str) or not content.strip():
        return None
    json_str = cleanup_json_response(content)
    if json_str == content.strip() and "```json" in content:
        json_str = content.split("```json", 1)[1].split("```", 1)[0].strip()
    elif json_str == content.strip() and "```" in content:
        json_str = content.split("```", 1)[1].split("```", 1)[0].strip()
    elif json_str == content.strip():
        start = content.find("{")
        end = content.rfind("}") + 1
        if start >= 0 and end > start:
            json_str = content[start:end]
    try:
        payload = json.loads(json_str)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None
