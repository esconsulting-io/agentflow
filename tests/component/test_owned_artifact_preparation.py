"""Owner-derived values must be prepared for both authored and native content saves."""

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import BaseModel, ConfigDict
import pytest

from framework.artifacts import defaults, specs
from framework.artifacts.catalog import Artifact
from framework.artifacts.content_edits import editable_artifact_content
from framework.database.base import ArtifactData
from framework.services import artifact_service as service


@pytest.mark.parametrize("llm_authored", [True, False])
async def test_owner_preparation_recomputes_read_only_fields_and_rejects_native_candidates_before_write(
    monkeypatch, llm_authored
):
    class Document(BaseModel):
        model_config = ConfigDict(extra="forbid")
        text: str
        source_id: str
        word_count: int | None = None

    async def prepare(content):
        assert "word_count" not in content
        assert content["source_id"] == "source"
        if not content["text"]:
            raise ValueError("Document must have text")
        return {**content, "word_count": len(content["text"].split())}

    kind = "prepared_document_test"
    monkeypatch.setitem(
        defaults._DEFAULTS,
        kind,
        replace(
            defaults.get_artifact_default("report"),
            name=kind,
            new_agent_order=None,
            llm_authored=llm_authored,
            supports_streaming=False,
            content_preparer=prepare,
            derived_content_keys=frozenset({"word_count"}),
            server_managed_content_keys=frozenset({"source_id"}),
        ),
    )
    monkeypatch.setitem(specs._CONTENT_SCHEMAS, kind, Document)
    created = await service._validate_content_for_persistence(
        None, kind, {"text": "one two three", "source_id": "source"}, conversation_id="conv_prepared", previous=None
    )
    assert created == {"text": "one two three", "source_id": "source", "word_count": 3}
    assert editable_artifact_content(kind, created) == ({"text": "one two three"} if llm_authored else created)
    current = ArtifactData(id="art_prepared", conversation_id="conv_prepared", artifact_type=kind, content=created)
    writes = []

    async def save(_id, content, *_args, **_kwargs):
        writes.append(content)
        current.content = content
        return current

    database = SimpleNamespace(
        get_artifact=AsyncMock(return_value=current),
        verify_conversation_access=AsyncMock(return_value=True),
        verify_artifact_mutation_access=AsyncMock(return_value=True),
        update_artifact_content_with_system_events=save,
    )
    monkeypatch.setattr(service, "get_database", AsyncMock(return_value=database))
    catalog = Artifact(
        id="prepared_type",
        name=kind,
        description="Prepared document",
        label="Document",
        icon="table_cells",
        body="",
        default_status="Ready",
        in_progress_status="Preparing",
        updated_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(service, "_load_artifact_context_spec", AsyncMock(return_value=(catalog, None)))
    saved = await service.ArtifactService.update_artifact_content_for_user(
        current.id, {"text": "four five", "word_count": 999}, "user-edit", "writer"
    )
    assert saved.content == {"text": "four five", "source_id": "source", "word_count": 2}
    with pytest.raises(specs.ArtifactContentValidationError) as failure:
        await service.ArtifactService.update_artifact_content_for_user(current.id, {"text": ""}, "user-edit", "writer")
    assert failure.value.feedback == ": Document must have text"
    assert writes == [{"text": "four five", "source_id": "source", "word_count": 2}]
    assert current.content == writes[0]
