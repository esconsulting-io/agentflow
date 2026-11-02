from __future__ import annotations

from unittest.mock import patch
from xml.etree import ElementTree

import pytest

from framework.artifacts import Artifact
from framework.context.tool_context import clear_context
from framework.prompts import catalog_block
from framework.prompts.block_registry import PromptBlockEmpty
from framework.prompts.resource_catalogs import render_artifact_catalog
from prompts.dynamic.available_artifacts import PROMPT as available_artifacts_prompt
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _artifact(name: str, description: str, *, artifact_id: str | None = None) -> Artifact:
    return Artifact(
        id=artifact_id or f"artifact-{name}-id",
        name=name,
        description=description,
        label=name.replace("_", " ").title(),
        icon="file-text",
        body="",
        default_status="Complete",
        in_progress_status="",
    )


def test_available_artifacts_maps_user_labels_to_exact_names_without_teaching_body() -> None:
    rendered = render_artifact_catalog(
        [
            Artifact(
                id="artifact-report-id",
                name="custom_artifact_c10d0e1551f44422919f0938f4714512",
                description="Monthly & <quarterly> adoption trend.",
                label="QA <Chart> & Fidelity",
                icon="file-text",
                body="<report><title>Full teaching contract</title></report>",
                default_status="Draft",
                in_progress_status="Generating",
            )
        ]
    )

    catalog = ElementTree.fromstring(rendered)
    assert [{field.tag: field.text for field in entry} for entry in catalog.findall("artifact")] == [
        {
            "name": "custom_artifact_c10d0e1551f44422919f0938f4714512",
            "label": "QA <Chart> & Fidelity",
            "description": "Monthly & <quarterly> adoption trend.",
        }
    ]


def test_available_artifacts_omits_tool_imperative_and_dormant_artifacts() -> None:
    rendered = render_artifact_catalog(
        [
            _artifact("report", "Use when the user needs a polished report."),
            _artifact("draft_plan", "Produced by the planning tool."),
            _artifact("model_council", "Produced by the Model Council tool."),
            _artifact("model_election", "Produced by the Model Election tool."),
            _artifact("podcast_episode", "Produced by the podcast tool."),
            _artifact("python_execution_result", "Dormant preview contract."),
        ]
    )

    assert "<name>report</name>" in rendered
    for hidden_name in (
        "draft_plan",
        "model_council",
        "model_election",
        "podcast_episode",
        "python_execution_result",
    ):
        assert hidden_name not in rendered


def test_available_artifacts_raises_empty_when_only_hidden_artifacts() -> None:
    with pytest.raises(PromptBlockEmpty):
        render_artifact_catalog([_artifact("model_election", "Produced by the Model Election tool.")])


@pytest.mark.asyncio
async def test_available_artifacts_filters_canonical_artifact_type_decision() -> None:
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("u1"),
        tenant_name="t1",
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "account-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "registered": True,
                        "strategy": "catalog",
                        "resourceType": "artifact_type",
                        "resourceId": "artifact-denied-id",
                        "bindingAction": "remove",
                        "enabled": False,
                        "scopeType": "hq_account",
                        "scopeId": "hq-1",
                    }
                ]
            }
        },
        token_claims={"policy_snapshot_digest": "digest-account-1"},
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="t1",
        user_id=principal.user_id,
        agent_id="agent-main",
        auth_principal=principal,
    )

    denied = _artifact("denied", "Must stay hidden.", artifact_id="artifact-denied-id")
    allowed = _artifact("allowed", "May render.")

    async def _list_artifacts(*, db, agent_id, scope):  # noqa: ARG001
        return [denied, allowed]

    try:
        with (
            patch.object(available_artifacts_prompt, "list_runtime_artifacts", side_effect=_list_artifacts),
            patch.object(catalog_block, "get_database", return_value=object()),
        ):
            rendered = await available_artifacts_prompt.render()
    finally:
        clear_context()

    assert "denied" not in rendered
    assert "allowed" in rendered
