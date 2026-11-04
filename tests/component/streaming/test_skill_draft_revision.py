"""A same-id skill revision updates support files through artifact streaming."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.artifacts.defaults import get_artifact_default
from framework.skills.draft import SkillDraftContent
from framework.streaming.artifact_middleware import ArtifactMiddleware, ArtifactService

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


@pytest.mark.asyncio
async def test_same_id_skill_revision_preserves_local_edits_and_updates_support_file(monkeypatch):
    get_artifact_default("draft_skill")
    content = SkillDraftContent(
        name="studio-status",
        description="Locally edited studio attendance description.",
        body="Use fictional attendance facts.",
        tags=["studio"],
        required_tools=["read_settings"],
        files={"notes/template.md": "Fictional QA data\n", "refs/attendance.json": '{"attended": 81}'},
    ).model_dump()
    row = SimpleNamespace(
        id="art_studio_status",
        conversation_id="conv_studio_status",
        artifact_type="draft_skill",
        content=copy.deepcopy(content),
        state={"stream_status": "complete"},
    )
    created = AsyncMock()

    async def update(*, artifact_id, content, state, **kwargs):
        assert artifact_id == row.id
        row.content = copy.deepcopy(content)
        row.state.update(state)
        return row

    monkeypatch.setattr(ArtifactService, "get_artifact", AsyncMock(return_value=row))
    monkeypatch.setattr(ArtifactService, "create_artifact_with_context", created)
    monkeypatch.setattr(ArtifactService, "update_artifact_content_state_with_context", AsyncMock(side_effect=update))

    # This root-only store has no delegated revisions; writes resolve to its saved row.
    async def get_artifact_for_write(artifact_id):
        return await ArtifactService.get_artifact(artifact_id)

    monkeypatch.setattr(ArtifactService, "get_artifact_for_write", get_artifact_for_write)
    content["files"]["notes/template.md"] += "REVISION-QA\n"
    xml = f'<draft_skill id="{row.id}">{json.dumps(content)}</draft_skill>'
    middleware = ArtifactMiddleware(row.conversation_id, "msg_revision", allowed_artifact_types={"draft_skill"})
    output = ""
    for start in range(0, len(xml), 23):
        output += await middleware.process_chunk(xml[start : start + 23])
    output += await middleware.flush()

    assert f'id="{row.id}"' in output
    assert 'type="draft_skill"' in output
    assert row.content == content
    assert row.content["description"] == "Locally edited studio attendance description."
    assert row.content["files"]["refs/attendance.json"] == '{"attended": 81}'
    assert row.state["stream_status"] == "complete"
    created.assert_not_awaited()
