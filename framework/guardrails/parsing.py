"""JSON parsing helpers for policy-native guardrail models."""

from __future__ import annotations

import json
import re
from typing import Any

from framework.guardrails.constants import GUARDRAIL_STATES
from framework.llm.response_formats import strict_json_schema

_WHOLE_JSON_FENCE = re.compile(r"```(?:json)?\s*\r?\n([\s\S]*?)\r?\n```", re.IGNORECASE)


def build_policy_native_messages(*, guardrail_id: str, policy: str, user_text: str) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                f"{policy}\n\nThe active guardrail ID is {json.dumps(guardrail_id)}. "
                "triggered_guardrail_ids must contain only that ID for a non-clear verdict, "
                "or be empty for state=0.\n\nReasoning: high"
            ),
        },
        {"role": "user", "content": user_text},
    ]


def build_guardrail_verdict_response_format() -> dict[str, Any]:
    """Reuse one provider grammar; validate active policy IDs against each result.

    Policy sets change with cadence, tenant and agent. Encoding them in the
    schema forces providers to compile a new grammar for each combination.
    The prompt owns the active IDs and the verdict parser enforces membership.
    """
    return strict_json_schema(
        "guardrail_verdict",
        properties={
            "state": {"type": "integer", "enum": list(GUARDRAIL_STATES)},
            "label": {"type": "string", "description": "Empty string when state is 0."},
            "evidence": {"type": ["string", "null"], "description": "Null or empty string when state is 0."},
            "triggered_guardrail_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Only IDs from the active guardrail policies. Empty array when state is 0.",
            },
        },
        required=["state", "label", "evidence", "triggered_guardrail_ids"],
    )


def extract_json_object(content: object) -> dict[str, Any] | None:
    """Return one exact JSON object, optionally wrapped in one whole JSON fence."""
    if not isinstance(content, str) or not content.strip():
        return None
    json_str = content.strip()
    fenced = _WHOLE_JSON_FENCE.fullmatch(json_str)
    if fenced is not None:
        json_str = fenced.group(1).strip()
    try:
        payload = json.loads(json_str)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None
