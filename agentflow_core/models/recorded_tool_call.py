"""A recorded tool call and its replay result."""

from __future__ import annotations

import copy
import json
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictStr,
    model_validator,
)

from agentflow_core.exceptions import ToolError


class RecordedToolCall(BaseModel):
    """One tool call of an observed turn: its exact model-sent arguments and the result the tool returned."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    tool_name: StrictStr = Field(min_length=1, max_length=255)
    arguments: dict[str, JsonValue]
    status: Literal["completed", "failed"]
    output: JsonValue = None
    error: StrictStr | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def outcome_matches_status(self) -> RecordedToolCall:
        if (self.status == "failed") != (self.error is not None):
            raise ValueError("A recorded tool call has an error exactly when it failed")
        if self.status == "failed" and self.output is not None:
            raise ValueError("A failed recorded tool call has no output")
        return self

    @property
    def key(self) -> str:
        return recorded_call_key(self.tool_name, self.arguments)

    def replay(self, tool_name: str) -> JsonValue:
        """Return the recorded output again, or raise the recorded failure again."""
        if self.error is not None:
            raise ToolError(self.error, tool_name=tool_name, is_retryable=False, error_type="TOOL_RECORDED_ERROR")
        return copy.deepcopy(self.output)


def recorded_call_key(tool_name: str, arguments: dict[str, Any]) -> str:
    """Identify a call by its tool name and exact arguments, independent of key order."""
    return json.dumps([tool_name, arguments], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
