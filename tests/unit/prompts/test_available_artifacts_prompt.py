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


def test_available_artifacts_renders_catalog_without_teaching_body() -> None:
    rendered = render_artifact_catalog(
        [
            Artifact(
                id="artifact-report-id",
                name="report",
                description="Use when the user needs a polished report.",
                label="Report",
                icon="file-text",
                body="<report><title>Full teaching contract</title></report>",
                default_status="Draft",
                in_progress_status="Generating",
            )
        ]
    )

    assert "<available_artifacts>" in rendered
    assert "<name>report</name>" in rendered
    assert "<label>Report</label>" not in rendered
    assert "<description>Use when the user needs a polished report.</description>" in rendered
    assert "load_artifact_spec" in rendered
    assert "Before emitting any authored-XML type" in rendered
    assert "never infer its tag body from the summary" in rendered
    assert "authored-XML types" in rendered
    assert "ref tag" in rendered
    assert "artifact-report-id" not in rendered
    assert "Full teaching contract" not in rendered
    assert "CDATA" not in rendered


def test_available_artifacts_escapes_summary_markup() -> None:
    rendered = render_artifact_catalog(
        [
            _artifact("records_table", "Rows & <records> table."),
            _artifact("report", "A <report> document."),
        ]
    )
    root = ElementTree.fromstring(rendered)
    assert root.text == "\n\n  "
    assert list(root)[-1].tail == "\n\n"
    entries = root.findall("artifact")

    assert [(entry.findtext("name"), entry.findtext("description")) for entry in entries] == [
        ("records_table", "Rows & <records> table."),
        ("report", "A <report> document."),
    ]
    assert "\n\n" in entries[0].tail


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
            patch.object(available_artifacts_prompt, "list_artifacts", side_effect=_list_artifacts),
            patch.object(catalog_block, "get_database", return_value=object()),
        ):
            rendered = await available_artifacts_prompt.render()
    finally:
        clear_context()

    assert "denied" not in rendered
    assert "allowed" in rendered
