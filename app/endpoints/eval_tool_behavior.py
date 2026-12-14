"""Validation of the tool responses evaluation questions mock; never executes a tool."""

from __future__ import annotations

from typing import Any

from app.api_errors import ApiError
from framework.error_codes import ErrorCode
from framework.tools.evaluation_tool_behavior_service import validate_saved_tool_mocks


async def validate_question_tool_mocks(questions: Any) -> None:
    try:
        await validate_saved_tool_mocks([mock for question in questions for mock in question.tool_mocks])
    except ValueError as exc:
        raise ApiError(422, ErrorCode.EVALUATION_TOOL_MOCKS_INVALID, str(exc)) from exc
