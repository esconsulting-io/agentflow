"""Context-loading warnings: what a chat turn could not load, as the user turn records it."""

from __future__ import annotations

from typing import Literal, NamedTuple, NotRequired, TypedDict

ContextLoadingWarningSource = Literal["context_refs", "knowledge_bases", "memory", "system_prompt"]
ContextLoadingWarningCode = Literal[
    "resolution_failed",
    "resolution_timeout",
    "search_failed",
    "search_timeout",
    "recall_failed",
    "recall_timeout",
    "prompt_blocks_degraded",
    "image_caption_failed",
]


class ContextLoadingWarningPayload(TypedDict):
    """A context-loading warning as the user turn's metadata records it."""

    source: ContextLoadingWarningSource
    code: ContextLoadingWarningCode
    message: str
    requested_count: NotRequired[int]


class ContextLoadingWarning(NamedTuple):
    source: ContextLoadingWarningSource
    code: ContextLoadingWarningCode
    message: str
    requested_count: int | None = None

    def as_payload(self) -> ContextLoadingWarningPayload:
        payload: ContextLoadingWarningPayload = {
            "source": self.source,
            "code": self.code,
            "message": self.message,
        }
        if self.requested_count is not None:
            payload["requested_count"] = self.requested_count
        return payload
