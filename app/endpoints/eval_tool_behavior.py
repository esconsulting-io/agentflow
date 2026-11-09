"""Validation of the tool responses evaluation questions mock; never executes a tool."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from framework.services.evaluation_tool_behavior_service import validate_saved_tool_mocks


async def validate_question_tool_mocks(questions: Any) -> None:
    try:
        await validate_saved_tool_mocks([mock for question in questions for mock in question.tool_mocks])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
