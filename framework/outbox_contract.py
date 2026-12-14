"""Persisted outbox handler names and the protected conversation-writer targets they map to.

Both the outbox service (which decodes writer envelopes) and the handler
registrations need these names. They live here, apart from the handlers, so
neither module has to import the other to agree on them.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from framework.execution_contract import build_execution_response_part_id
from framework.utils.json_types import JsonObject

# Handler names are stored in the DB as strings; changing them is a
# rolling-deploy hazard (rows enqueued under the old name would become
# "unknown handler" on the new code). The Python helpers were renamed to
# reflect agent_text/agent_reasoning, but these persisted handler names
# intentionally keep their original values so queued rows continue to drain.
HANDLER_COMPLETE_EXECUTION_PART = "complete_execution_part"
HANDLER_RECORD_AGENT_TEXT_SEGMENT = "record_text_segment"
HANDLER_RECORD_AGENT_REASONING_SEGMENT = "record_reasoning_segment"
HANDLER_RECORD_LLM_USAGE = "record_llm_usage"
HANDLER_RECORD_LLM_REQUEST_SNAPSHOT = "record_llm_request_snapshot"
HANDLER_ARTIFACT_ACTION_FOLLOW_UP = "artifact_action_follow_up"
HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION = "goal_progress_after_artifact_action"
HANDLER_QUESTION_ANSWER_FOLLOW_UP = "question_answer_follow_up"
HANDLER_INTEGRATION_CONNECTED_FOLLOW_UP = "integration_connected_follow_up"
HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP = "trigger_background_follow_up"
HANDLER_TRIGGER_CHILD_MESSAGE_WAKE = "trigger_child_message_wake"
HANDLER_CLEANUP_DELETED_CONVERSATIONS = "cleanup_deleted_conversations"


class TerminalOutboxError(RuntimeError):
    """A durable intent is permanently invalid and must remain parked for operators."""


class WriterIntentTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["execution_part", "text", "reasoning", "snapshot", "scope"]
    conversation_id: str | None = None
    call_id: str | None = None
    root_call_id: str | None = None
    part_id: str | None = None
    parent_call_id: str | None = None

    def expected_part_ids(self) -> frozenset[str]:
        if self.part_id is None:
            return frozenset()
        if self.kind == "execution_part":
            return frozenset({self.part_id, build_execution_response_part_id(self.part_id)})
        if self.kind in {"text", "reasoning"}:
            return frozenset({self.part_id})
        return frozenset()


def protected_outbox_target(handler_name: str, payload: JsonObject) -> WriterIntentTarget | None:
    """Select only the four original conversation-writer intents from actual producer facts."""
    kinds: dict[str, Literal["execution_part", "text", "reasoning", "snapshot"]] = {
        HANDLER_COMPLETE_EXECUTION_PART: "execution_part",
        HANDLER_RECORD_AGENT_TEXT_SEGMENT: "text",
        HANDLER_RECORD_AGENT_REASONING_SEGMENT: "reasoning",
        HANDLER_RECORD_LLM_REQUEST_SNAPSHOT: "snapshot",
    }
    kind = kinds.get(handler_name)
    if kind is None:
        return None
    if kind == "snapshot":
        if "conversation_id" not in payload:
            raise ValueError("A request snapshot requires its explicit server conversation identity")
        if payload["conversation_id"] is None:
            return None
    part_id = payload.get("part_id")
    if kind in {"execution_part", "text", "reasoning"} and (
        not isinstance(part_id, str) or not part_id or part_id != part_id.strip()
    ):
        raise ValueError("Protected transcript intents require their exact stable part_id")
    return WriterIntentTarget(
        kind=kind,
        conversation_id=payload.get("conversation_id"),
        call_id=payload.get("call_id"),
        root_call_id=payload.get("root_call_id"),
        part_id=part_id,
    )


__all__ = [
    "HANDLER_ARTIFACT_ACTION_FOLLOW_UP",
    "HANDLER_CLEANUP_DELETED_CONVERSATIONS",
    "HANDLER_COMPLETE_EXECUTION_PART",
    "HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION",
    "HANDLER_INTEGRATION_CONNECTED_FOLLOW_UP",
    "HANDLER_QUESTION_ANSWER_FOLLOW_UP",
    "HANDLER_RECORD_AGENT_REASONING_SEGMENT",
    "HANDLER_RECORD_AGENT_TEXT_SEGMENT",
    "HANDLER_RECORD_LLM_REQUEST_SNAPSHOT",
    "HANDLER_RECORD_LLM_USAGE",
    "HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP",
    "HANDLER_TRIGGER_CHILD_MESSAGE_WAKE",
    "WriterIntentTarget",
    "protected_outbox_target",
]
