"""Typed action specs for the ``@artifact`` decorator.

Artifacts declare one dict of actions with two trigger modes:

- ``StateAction`` — fires once when a state flag transitions falsy→truthy
  on ``PATCH /state``. Upserts a single system-event slot per
  (artifact, action). Matches the ``draft_email.sent`` pattern.

- ``EventAction`` — fires per-event via ``POST /artifacts/{id}/action``.
  Each event writes its own slot via a client-generated ``event_id``, so a
  multi-event artifact (e.g. a tasks table) surfaces every mutation to the
  agent instead of collapsing to the last one.

The two classes deliberately share no base and are not type-erased — the
decorator pattern-matches on the concrete type. Mixing them into the same
dict is fine and expected; an artifact can declare both a terminal state
transition and per-event mutations.

``EventAction`` accepts an optional Pydantic ``summary_schema`` that the
``/action`` endpoint uses to validate incoming payloads, and the
``/artifacts/schemas`` endpoint emits for frontend consumption. It can also
declare ``triggers_follow_up=True`` when recording the event should cause the
backend to start a follow-up agent message.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic import BaseModel


@dataclass(frozen=True)
class StateAction:
    """Action fired by the state-diff path on ``PATCH /state``.

    ``timestamp_key`` names the state field that carries the transition's
    timestamp (e.g. ``"sent_at"``). Set to ``None`` when no paired timestamp
    exists — the ``<artifact_action>`` envelope will simply lack an ``at=""``
    attribute.
    """

    timestamp_key: str | None = None


@dataclass(frozen=True)
class EventAction:
    """Action fired per-event via ``POST /artifacts/{id}/action``.

    ``summary_schema`` is the Pydantic model callers must match for the
    ``summary`` payload. When declared, the endpoint validates incoming
    summaries against it (400 on mismatch) and ``/artifacts/schemas``
    publishes it so frontends can generate types or runtime guards. Leaving
    it unset accepts any JSON-serializable dict — useful for rapid
    prototyping but gives up the type contract.

    ``triggers_follow_up`` is the wake-up contract: the event is still
    recorded as durable conversation context, and the backend also starts a
    follow-up agent message after the action succeeds. Existing artifacts
    default to context-only behavior.
    """

    summary_schema: type[BaseModel] | None = None
    triggers_follow_up: bool = False


@dataclass(frozen=True)
class ContentEditAction:
    """Action derived from a row-locked before/after content comparison.

    The summarizer returns a concise replay string, or ``None`` when the
    change is not meaningful enough to promote into the conversation.
    """

    summarizer: Callable[[dict[str, Any], dict[str, Any]], str | None]
    action_name: str = "user_edited"


ActionSpec = StateAction | EventAction

__all__ = ["ActionSpec", "ContentEditAction", "EventAction", "StateAction"]
