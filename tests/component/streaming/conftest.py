"""Fixtures for tests that drive the response stream without a database."""

from copy import deepcopy

import pytest

from agentflow_core.artifacts.defaults import load_artifact_defaults
from agentflow_core.artifacts.specs import normalize_artifact_content
from agentflow_core.database.base import ArtifactData
from agentflow_core.streaming.artifact_middleware import ArtifactWriter


@pytest.fixture
def persisted(monkeypatch):
    """The artifacts the stream saved, validated and normalized as the store does but kept in this list."""
    load_artifact_defaults()
    records = []

    async def create(**kwargs):
        record = ArtifactData(
            id=f"art_visual_{len(records)}",
            conversation_id=kwargs["conversation_id"],
            artifact_type=kwargs["artifact_type"],
            content=(
                normalize_artifact_content(kwargs["artifact_type"], deepcopy(kwargs["content"]))
                if kwargs.get("validate_content", True)
                else deepcopy(kwargs["content"])
            ),
            state=deepcopy(kwargs["state"]),
            created_by_part_id=kwargs["created_by_part_id"],
        )
        records.append(record)
        return record

    async def update(*, artifact_id, content, state, **_kwargs):
        record = next(record for record in records if record.id == artifact_id)
        record.content = normalize_artifact_content(record.artifact_type, deepcopy(content), previous=record.content)
        record.state.update(state)
        return record

    monkeypatch.setattr(ArtifactWriter, "create_artifact_with_context", create)
    monkeypatch.setattr(ArtifactWriter, "create_artifact", create)
    monkeypatch.setattr(ArtifactWriter, "update_artifact_content_state_with_context", update)
    return records
