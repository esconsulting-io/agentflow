"""Shared contract for ``draft_plan`` tool artifacts."""

from __future__ import annotations

import re
from typing import Any

from framework.models.agent_models import StepStatus

PLAN_ARTIFACT_TYPE = "draft_plan"
PLAN_VERSION = 1
MAX_PLAN_STEP_ID_CHARS = 64
MAX_PLAN_STEP_CONTENT_CHARS = 1000
PLAN_STEP_ID_PATTERN = r"^step_\d+$"
PLAN_STEP_KEYS = frozenset({"id", "content", "status", "order"})
PLAN_STEP_STATUSES = frozenset(status.value for status in StepStatus)

_PLAN_STEP_ID_RE = re.compile(PLAN_STEP_ID_PATTERN)


def plan_step_id(index: int) -> str:
    return f"step_{index + 1}"


def is_plan_version(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= PLAN_VERSION


def is_plan_step_payload(step: Any, *, expected_order: int, seen_step_ids: set[str]) -> bool:
    if not isinstance(step, dict) or set(step) != PLAN_STEP_KEYS:
        return False

    step_id = step["id"]
    content = step["content"]
    status = step["status"]
    order = step["order"]

    if (
        not isinstance(step_id, str)
        or _PLAN_STEP_ID_RE.fullmatch(step_id) is None
        or step_id in seen_step_ids
        or not isinstance(content, str)
        or not content.strip()
        or len(content) > MAX_PLAN_STEP_CONTENT_CHARS
        or not isinstance(status, str)
        or status not in PLAN_STEP_STATUSES
        or isinstance(order, bool)
        or not isinstance(order, int)
        or order != expected_order
    ):
        return False

    seen_step_ids.add(step_id)
    return True


def is_plan_steps_payload(steps: Any) -> bool:
    if not isinstance(steps, list):
        return False
    seen_step_ids: set[str] = set()
    return all(
        is_plan_step_payload(step, expected_order=index, seen_step_ids=seen_step_ids)
        for index, step in enumerate(steps)
    )
