"""Execution-scoped private artifact authoring and user-visible projections."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Set
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import re
from typing import Any

from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.markers import iter_artifact_markers
from framework.artifacts.progress import (
    ARTIFACT_DRAFT_CONTENT_TYPE,
    ARTIFACT_PROGRESS_CONTENT_TYPE,
    ARTIFACT_RESULT_DELTA_CONTENT_TYPE,
)

_ARTIFACT_LIVE_CONTENT_TYPES = frozenset({ARTIFACT_PROGRESS_CONTENT_TYPE, ARTIFACT_RESULT_DELTA_CONTENT_TYPE})
ARTIFACT_PRIVATE_RESULT_METADATA_KEY = "artifact_private_result"
_ARTIFACT_ID_IN_TEXT = re.compile(r"(?<![A-Za-z0-9_-])art_[A-Za-z0-9_-]{1,128}")
_ARTIFACT_REF_TAG = re.compile(r'<artifact ref="(?P<artifact_id>art_[A-Za-z0-9_-]{1,128})" />')


@dataclass(frozen=True, slots=True)
class ArtifactAuthoringScope:
    """The agent execution on whose behalf artifact writes and presentations run."""

    conversation_id: str
    agent_call_id: str
    root_call_id: str
    defer_publication: bool = False

    @property
    def delegated(self) -> bool:
        return self.agent_call_id != self.root_call_id

    @property
    def writes_drafts(self) -> bool:
        return self.delegated or self.defer_publication


_authoring_scope: ContextVar[ArtifactAuthoringScope | None] = ContextVar("artifact_authoring_scope", default=None)


def current_artifact_authoring_scope() -> ArtifactAuthoringScope | None:
    return _authoring_scope.get()


@contextmanager
def artifact_authoring_scope(scope: ArtifactAuthoringScope | None) -> Iterator[None]:
    token = _authoring_scope.set(scope)
    try:
        yield
    finally:
        _authoring_scope.reset(token)


def artifact_draft_placeholder(artifact_type: Any) -> dict[str, Any]:
    """The only user-facing trace of a draft: its type and display label, never content or ids."""
    exact_type = artifact_type if isinstance(artifact_type, str) else None
    default = get_artifact_default(exact_type) if exact_type is not None else None
    return {
        "type": ARTIFACT_DRAFT_CONTENT_TYPE,
        "artifact_type": exact_type,
        "label": default.label if default is not None else None,
    }


def _is_string_member(value: Any, members: Set[str]) -> bool:
    """Artifact field names also occur in ordinary tool JSON, where their values may be objects or lists."""
    return isinstance(value, str) and value in members


def child_scope_live_payload(payload: Any) -> Any:
    """Replace a delegated execution's live artifact frame with the draft placeholder."""
    scope = current_artifact_authoring_scope()
    if scope is None or not scope.delegated:
        return payload
    if not isinstance(payload, Mapping) or not _is_string_member(payload.get("type"), _ARTIFACT_LIVE_CONTENT_TYPES):
        return payload
    from framework.services.artifact_service import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.artifact_service
        INTERNAL_ARTIFACT_TYPES,
    )

    artifact_type = payload.get("artifact_type")
    if _is_string_member(artifact_type, INTERNAL_ARTIFACT_TYPES):
        return payload
    return artifact_draft_placeholder(artifact_type)


def referenced_artifact_ids(value: Any) -> set[str]:
    """Every artifact id that appears anywhere in a JSON-shaped value."""
    return set(_ARTIFACT_ID_IN_TEXT.findall(json.dumps(value, default=str, ensure_ascii=False)))


def _draft_reference_type(value: Mapping[str, Any], draft_ids: frozenset[str]) -> tuple[bool, Any]:
    artifact_type = value.get("artifact_type")
    if _is_string_member(value.get("artifact_id"), draft_ids):
        return True, artifact_type
    if "artifact_type" in value and _is_string_member(value.get("id"), draft_ids):
        return True, artifact_type
    artifact_ids = value.get("artifact_ids")
    if isinstance(artifact_ids, list) and any(_is_string_member(item, draft_ids) for item in artifact_ids):
        return True, artifact_type
    return False, None


def _withhold_text(text: str, draft_ids: frozenset[str], *, historical_snapshots: bool) -> str:
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            structured = json.loads(text)
        except json.JSONDecodeError:
            pass
        else:
            projected = withhold_artifact_drafts(structured, draft_ids, historical_snapshots=historical_snapshots)
            return text if projected == structured else json.dumps(projected, ensure_ascii=False)
    if not any(draft_id in text for draft_id in draft_ids):
        return text
    parts: list[str] = []
    cursor = 0
    for marker in iter_artifact_markers(text):
        if marker.group("artifact_id") in draft_ids:
            parts.append(text[cursor : marker.start()])
            cursor = marker.end()
    parts.append(text[cursor:])
    return _ARTIFACT_REF_TAG.sub(
        lambda match: "" if match.group("artifact_id") in draft_ids else match.group(0),
        "".join(parts),
    )


NOT_DRAFTED = object()


def drafted_artifact_type(value: Any) -> Any:
    """The artifact type of the first draft placeholder inside ``value``, or ``NOT_DRAFTED``."""
    if isinstance(value, Mapping):
        if value.get("type") == ARTIFACT_DRAFT_CONTENT_TYPE:
            return value.get("artifact_type")
        values: Any = value.values()
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        return NOT_DRAFTED
    for item in values:
        found = drafted_artifact_type(item)
        if found is not NOT_DRAFTED:
            return found
    return NOT_DRAFTED


def withhold_artifact_drafts(value: Any, draft_ids: frozenset[str], *, historical_snapshots: bool = False) -> Any:
    """Project a user-visible value so no draft content, presentation, or id survives.

    Any object that describes a draft (a snapshot, live frame, or tool result naming it) becomes the draft
    placeholder; presentation markers and refs naming a draft are removed from text.

    Published refs do not publish historical child snapshots. Readers of those snapshots set
    ``historical_snapshots``; the stored values and the parent's internal tool results remain unchanged.
    """
    if not draft_ids and not historical_snapshots:
        return value
    if isinstance(value, str):
        return _withhold_text(value, draft_ids, historical_snapshots=historical_snapshots)
    if isinstance(value, Mapping):
        artifact_ids = value.get("artifact_ids")
        if historical_snapshots and (
            _is_string_member(value.get("type"), _ARTIFACT_LIVE_CONTENT_TYPES)
            or ("artifact_type" in value and (isinstance(value.get("id"), str) or "content" in value))
            or isinstance(value.get("artifact_id"), str)
            or (isinstance(artifact_ids, list) and any(isinstance(item, str) for item in artifact_ids))
        ):
            placeholder = artifact_draft_placeholder(value.get("artifact_type"))
            return {"result": placeholder} if "result" in value else placeholder
        is_draft_reference, artifact_type = _draft_reference_type(value, draft_ids)
        if is_draft_reference:
            placeholder = artifact_draft_placeholder(artifact_type)
            return {"result": placeholder} if "result" in value else placeholder
        return {
            key: withhold_artifact_drafts(item, draft_ids, historical_snapshots=historical_snapshots)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [withhold_artifact_drafts(item, draft_ids, historical_snapshots=historical_snapshots) for item in value]
    if isinstance(value, tuple):
        return tuple(
            withhold_artifact_drafts(item, draft_ids, historical_snapshots=historical_snapshots) for item in value
        )
    return value


__all__ = [
    "ARTIFACT_DRAFT_CONTENT_TYPE",
    "ARTIFACT_PRIVATE_RESULT_METADATA_KEY",
    "NOT_DRAFTED",
    "ArtifactAuthoringScope",
    "artifact_authoring_scope",
    "artifact_draft_placeholder",
    "child_scope_live_payload",
    "current_artifact_authoring_scope",
    "drafted_artifact_type",
    "referenced_artifact_ids",
    "withhold_artifact_drafts",
]
