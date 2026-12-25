"""Internal parent-visible result carried by canonical child-notice receipts."""

from __future__ import annotations

from html import escape
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.context.system_context import data_provenance_disclosure, named_context_block
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY

CHILD_NOTICE_RESULT_KEY = "_child_notice_result"


class ChildNoticeResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    content: Annotated[str, Field(min_length=1)]
    tool_call_id: Annotated[str, Field(min_length=1)]
    tool_name: Annotated[str, Field(min_length=1)]
    task_id: Annotated[str, Field(min_length=1)] | None = None
    cached_summary: bool = False
    fitted_content: str | None = Field(default=None, exclude=True)

    def tool_message(self) -> dict[str, Any]:
        message: dict[str, Any] = {
            "role": "tool",
            "content": self.content,
            "tool_call_id": self.tool_call_id,
            "name": self.tool_name,
        }
        if self.cached_summary:
            message[CACHED_TOOL_RESULT_KEY] = True
        return message

    def render(self, prompt: str) -> str:

        return (
            prompt
            + "\n\n"
            + named_context_block(
                "background_result",
                data_provenance_disclosure(
                    escape(self.content if self.fitted_content is None else self.fitted_content, quote=False),
                    source="background task result",
                ),
                attrs={
                    "tool_name": self.tool_name,
                    "call_id": self.tool_call_id,
                    **({"task_id": self.task_id} if self.task_id is not None else {}),
                },
            )
        )


def render_child_notice_message(message: dict[str, Any]) -> dict[str, Any]:
    """Use the same result composition for token sizing, compaction and provider input."""
    result = message.get(CHILD_NOTICE_RESULT_KEY)
    if result is None:
        return message
    if message.get("role") != "user" or not isinstance(result, ChildNoticeResult):
        raise ValueError("Only a canonical child-notice result may use the internal result sidecar")
    return {
        **{key: value for key, value in message.items() if key != CHILD_NOTICE_RESULT_KEY},
        "content": result.render(message["content"]),
    }
