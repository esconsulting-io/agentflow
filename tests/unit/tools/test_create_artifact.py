"""A real saved identity is available only after an authorized artifact creation succeeds."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.artifacts.json_contract import canonical_json_hash
from framework.artifacts.specs import ArtifactContentValidationError
from framework.context.tool_context import clear_context
from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.artifact_contracts import MINIMAL_CONTENT_BY_TYPE
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tools.internal import create_artifact as module


@pytest.fixture
def creation(monkeypatch):
    clear_context()
    content = {"title": "Evidence — Café", "content": "# Evidence\n\nReadiness is **75%**.\n"}
    saved = ArtifactData(
        id="art_new_evidence",
        conversation_id="conv_create",
        artifact_type="report",
        content=content,
        state={"stream_status": "complete"},
        created_by_part_id="part_create",
    )
    db = SimpleNamespace(verify_conversation_access=AsyncMock(return_value=True))
    catalog = AsyncMock(return_value=[SimpleNamespace(id="report-type", name="report")])
    persist = AsyncMock(return_value=saved)
    monkeypatch.setattr(module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(module, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(module, "list_artifacts", catalog)
    monkeypatch.setattr(module.ArtifactService, "create_artifact_with_context", persist)
    runtime = build_tool_runtime_context(
        call_id="call_create",
        conversation_id="conv_create",
        message_id="part_create",
        agent_id="agent_create",
        user_id="writer",
    )
    yield saved, db, catalog, persist, runtime
    clear_context()


async def test_created_artifact_returns_only_the_saved_identity_and_exact_snapshot(creation):
    saved, db, catalog, persist, runtime = creation
    events = [event async for event in module.create_artifact("report", saved.content, runtime=runtime)]
    db.verify_conversation_access.assert_awaited_once_with("conv_create", "writer", required_access_level="editor")
    catalog.assert_awaited_once_with(db=db, agent_id="agent_create", scope=None)
    persist.assert_awaited_once_with(
        conversation_id="conv_create",
        artifact_type="report",
        content=saved.content,
        created_by_part_id="part_create",
        state={"stream_status": "complete"},
    )
    assert events[0]["type"] == "artifact_result_delta"
    assert events[0]["artifact_id"] == saved.id
    assert events[0]["content"] == saved.content
    assert events[1] == {
        "saved": True,
        "artifact_ids": [saved.id],
        "artifact_type": "report",
        "content_hash": canonical_json_hash(saved.content),
        "preview": events[0]["preview"],
    }
    assert events[1]["preview"]["title"] == "Evidence — Café"


@pytest.mark.parametrize("condition", ["read_only", "unassigned", "tool_owned", "internal", "invalid_content"])
async def test_rejected_creation_cannot_emit_a_snapshot_or_saved_identity(creation, condition):
    saved, db, catalog, persist, runtime = creation
    artifact_type = "report"
    if condition == "read_only":
        db.verify_conversation_access.return_value = False
    elif condition == "unassigned":
        catalog.return_value = []
    elif condition in {"tool_owned", "internal"}:
        artifact_type = "saved_file" if condition == "tool_owned" else "approval_request"
        catalog.return_value = [SimpleNamespace(id="other-type", name=artifact_type)]
    else:
        persist.side_effect = ArtifactContentValidationError("report", [{"loc": ("content",), "msg": "Required"}])
    events = []
    if condition == "invalid_content":
        with pytest.raises(ToolError) as error:
            async for event in module.create_artifact(artifact_type, {}, runtime=runtime):
                events.append(event)
        assert error.value.error_type == "ArtifactContentInvalid"
        assert error.value.message == "Artifact content is invalid. Fields to correct:\ncontent: Required"
    else:
        with pytest.raises(ToolError) as error:
            async for event in module.create_artifact(artifact_type, saved.content, runtime=runtime):
                events.append(event)
        assert error.value.error_type == (
            "ArtifactWriteForbidden" if condition == "read_only" else "ArtifactNotCreatable"
        )
        persist.assert_not_awaited()
    assert events == []


async def test_signed_policy_can_deny_creation_of_an_assigned_type(creation):
    saved, _db, _catalog, persist, runtime = creation
    principal = authenticated_principal_fixture(
        user_id="writer",
        tenant_name="qa",
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "a1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "registered": True,
                        "strategy": "catalog",
                        "resourceType": "artifact_type",
                        "resourceId": "report-type",
                        "bindingAction": "remove",
                        "enabled": False,
                        "scopeType": "hq_account",
                        "scopeId": "hq-1",
                    }
                ]
            }
        },
        token_claims={"policy_snapshot_digest": "denied-report"},
    )
    set_full_context_fixture(bearer_token=None, tenant_id="qa", user_id=principal.user_id, auth_principal=principal)
    with pytest.raises(ToolError) as error:
        _ = [event async for event in module.create_artifact("report", saved.content, runtime=runtime)]
    assert error.value.error_type == "ArtifactNotCreatable"
    persist.assert_not_awaited()


async def test_generated_preparation_failure_is_structured_and_never_saved(creation):
    artifact_type = "draft_email"
    saved, _db, catalog, persist, runtime = creation
    saved.artifact_type = artifact_type
    saved.content = deepcopy(MINIMAL_CONTENT_BY_TYPE[artifact_type])
    catalog.return_value = [SimpleNamespace(id="generated-type", name=artifact_type)]
    content = deepcopy(MINIMAL_CONTENT_BY_TYPE[artifact_type])
    content["attachments"] = [{"art_id": " art_invalid"}]
    emitted = []
    with pytest.raises(ToolError) as error:
        async for event in module.create_artifact(artifact_type, content, runtime=runtime):
            emitted.append(event)
    assert error.value.error_type == "ArtifactContentInvalid"
    assert error.value.is_retryable is False
    assert error.value.message.startswith("Artifact content is invalid. Fields to correct:")
    assert emitted == []
    persist.assert_not_awaited()


async def test_template_creation_copies_all_saved_rows_and_wiring_without_model_reconstruction(creation):
    saved, _db, catalog, persist, runtime = creation
    template = {
        "title": "Regional map",
        "places": [
            {
                "id": "brasilia",
                "lat": -15.8,
                "lng": -47.9,
                "details": {"news": "", "news_input": {"source": "news", "query": "Brasília"}},
            },
            {
                "id": "rio",
                "lat": -22.9,
                "lng": -43.2,
                "details": {"news": "", "news_input": {"source": "news", "query": "Rio"}},
            },
        ],
    }
    source = '@surface regional catalog=basic\n@root\n<Map id="map" title="Locations" markers="{{/places}}" />'
    spec = SimpleNamespace(id="map-type", name="regional_map", mdx_source=source, example_data=template)
    catalog.return_value = [spec]
    before = deepcopy(template)

    async def save(**kwargs):
        from framework.artifacts.custom_renderer import validate_custom_artifact_runtime_data

        validate_custom_artifact_runtime_data(template, kwargs["content"], mdx_source=source)
        saved.artifact_type = "regional_map"
        saved.content = kwargs["content"]
        return saved

    persist.side_effect = save
    events = [event async for event in module.create_artifact("regional_map", use_template=True, runtime=runtime)]
    assert events[0]["content"] == before
    assert events[1]["saved"] is True
    assert events[1]["artifact_ids"] == [saved.id]
    assert template == before
    assert saved.content is not template


@pytest.mark.parametrize(
    "content,use_template,error_type",
    [
        (None, False, "ArtifactInputInvalid"),
        ({}, True, "ArtifactInputInvalid"),
        (None, True, "ArtifactTemplateUnavailable"),
    ],
)
async def test_creation_rejects_ambiguous_inputs_or_missing_template_without_saving(
    creation, content, use_template, error_type
):
    _saved, _db, catalog, persist, runtime = creation
    catalog.return_value = [SimpleNamespace(id="report-type", name="report", mdx_source=None, example_data=None)]
    with pytest.raises(ToolError) as error:
        _ = [event async for event in module.create_artifact("report", content, use_template, runtime=runtime)]
    assert error.value.error_type == error_type
    persist.assert_not_awaited()


async def test_tool_validation_outage_is_retryable_and_never_saves_draft(creation, monkeypatch):
    from framework.tools.draft import ToolDraftValidationUnavailableError

    saved, _db, _catalog, persist, runtime = creation
    monkeypatch.setattr(
        module.AuthoredArtifactContent,
        "prepare",
        AsyncMock(
            side_effect=(
                ToolDraftValidationUnavailableError(
                    "The tool validation service is unavailable. Please try again later."
                )
            )
        ),
    )
    with pytest.raises(ToolError) as error:
        _ = [event async for event in module.create_artifact("report", saved.content, runtime=runtime)]
    assert error.value.error_type == "ArtifactValidationUnavailable"
    assert error.value.is_retryable is True
    persist.assert_not_awaited()
