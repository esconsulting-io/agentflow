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

``ToolAction`` declares the exact tools an authenticated app-owned backend
action may execute after the user reviews and confirms the artifact. This is
the code-owned authority boundary for bypassing a second tool approval prompt;
it is independent of any agent's assigned tool catalog.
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


@dataclass(frozen=True)
class ToolAction:
    """Tools and lifecycle states owned by one reviewed backend action.

    ``tool_names`` is the complete allowlist for the action. The backend may
    choose one or more of these tools while executing the action, but no
    undeclared tool can inherit the artifact-review approval.

    The state names are semantic roots. Their timestamp and audit companions
    are derived consistently by the framework:

    - ``<completed_state>_at``
    - ``<in_progress_state>_at``
    - ``<action_name>_failed_at``
    - ``<action_name>_outcome_unknown``
    - ``<action_name>_outcome_unknown_at``
    - ``<completed_state>_content_hash``
    - ``<completed_state>_tool_name``
    - ``<completed_state>_approval_source``
    """

    tool_names: tuple[str, ...]
    completed_state: str
    in_progress_state: str
    discarded_state: str | None = "discarded"
    lease_timeout_seconds: int = 900


@dataclass(frozen=True, slots=True)
class ArtifactToolActionConfig:
    """Validated, artifact-qualified execution contract for a ``ToolAction``."""

    artifact_type: str
    action_name: str
    tool_names: tuple[str, ...]
    completed_state: str
    in_progress_state: str
    discarded_state: str | None = "discarded"
    lease_timeout_seconds: int = 900

    @property
    def completed_at_state(self) -> str:
        return f"{self.completed_state}_at"

    @property
    def in_progress_at_state(self) -> str:
        return f"{self.in_progress_state}_at"

    @property
    def failed_at_state(self) -> str:
        return f"{self.action_name}_failed_at"

    @property
    def outcome_unknown_state(self) -> str:
        return f"{self.action_name}_outcome_unknown"

    @property
    def outcome_unknown_at_state(self) -> str:
        return f"{self.outcome_unknown_state}_at"

    @property
    def content_hash_state(self) -> str:
        return f"{self.completed_state}_content_hash"

    @property
    def tool_name_state(self) -> str:
        return f"{self.completed_state}_tool_name"

    @property
    def approval_source_state(self) -> str:
        return f"{self.completed_state}_approval_source"

    @property
    def discarded_at_state(self) -> str | None:
        return f"{self.discarded_state}_at" if self.discarded_state is not None else None

    @property
    def managed_state_fields(self) -> tuple[tuple[str, str], ...]:
        fields = [
            ("completed_state", self.completed_state),
            ("completed_at_state", self.completed_at_state),
            ("in_progress_state", self.in_progress_state),
            ("in_progress_at_state", self.in_progress_at_state),
            ("failed_at_state", self.failed_at_state),
            ("outcome_unknown_state", self.outcome_unknown_state),
            ("outcome_unknown_at_state", self.outcome_unknown_at_state),
            ("content_hash_state", self.content_hash_state),
            ("tool_name_state", self.tool_name_state),
            ("approval_source_state", self.approval_source_state),
        ]
        if self.discarded_state is not None:
            fields.append(("discarded_state", self.discarded_state))
        if self.discarded_at_state is not None:
            fields.append(("discarded_at_state", self.discarded_at_state))
        return tuple(fields)

    @property
    def managed_state_keys(self) -> frozenset[str]:
        return frozenset(state_key for _field_name, state_key in self.managed_state_fields)


ActionSpec = StateAction | EventAction

__all__ = [
    "ActionSpec",
    "ArtifactToolActionConfig",
    "ContentEditAction",
    "EventAction",
    "StateAction",
    "ToolAction",
]
