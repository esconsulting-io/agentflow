"""The prior turns of a seeded Lab question, replayed as history in every candidate conversation.

A candidate answers the seeded question in the same context the observed answer had: each candidate
conversation opens with one system-authored event whose metadata holds the source conversation's visible
turns before the seeded question. History replay renders that event as those user and assistant turns.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

SEED_HISTORY_METADATA_KEY = "agent_lab_seed_history"


class SeedHistoryTurn(BaseModel):
    """One visible turn of the source conversation, as its agent read it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["user", "assistant"]
    # A user turn holds the model-visible input, including rendered attachments; an assistant turn its text.
    content: JsonValue
    # When a user turn was sent; replay stamps user turns with it. Assistant turns carry none.
    started_at: datetime | None


SEED_HISTORY_TURNS = TypeAdapter(list[SeedHistoryTurn])


def replayed_event_turns(metadata: Any, content: str, started_at: datetime | None) -> list[SeedHistoryTurn]:
    """The turns a stored system event replays as: its seed history, or the event itself as one user-role turn."""
    if isinstance(metadata, dict) and SEED_HISTORY_METADATA_KEY in metadata:
        return SEED_HISTORY_TURNS.validate_python(metadata[SEED_HISTORY_METADATA_KEY])
    return [SeedHistoryTurn(role="user", content=content, started_at=started_at)]
