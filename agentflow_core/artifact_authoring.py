"""Bind artifact writes and live projections to their authoring call."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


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
