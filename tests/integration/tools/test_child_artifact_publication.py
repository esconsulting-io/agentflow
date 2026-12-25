"""A real sub-agent's report reaches the user only when the root agent presents it (#1750 privacy).

The root agent and its sub-agent run their production turn loops on a bootstrapped tenant; only the model
provider is scripted. While the root agent holds the sub-agent's result, the report is a draft: user-facing
artifact reads, listings, and the conversation stream snapshot do not expose it. The root's presentation
publishes it.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from agentflow_core.artifacts import get_artifact as get_artifact_spec
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.connection import get_database, tenant_context
from tests.integration.tools.background_children import (
    BackgroundChildren,
    ProviderCall,
    ToolUse,
)

pytestmark = [pytest.mark.integration]

_SECRET = "SECRET-CHILD-REPORT-BODY"
_ARTIFACT_ID = re.compile(r"(?<![A-Za-z0-9_-])art_[A-Za-z0-9_-]+")


async def _snapshot(harness: BackgroundChildren) -> str:
    from agentflow_core.app.endpoints.conversation_stream_projection import snapshot_or_update_event
    from agentflow_core.app.endpoints.conversation_streams import _build_conversation_stream_snapshot

    return json.dumps(
        snapshot_or_update_event(
            "conversation_snapshot",
            harness.conversation_id,
            await _build_conversation_stream_snapshot(harness.conversation_id, harness.user_id),
        ),
        default=str,
    )


async def test_a_sub_agent_report_is_a_draft_until_the_root_presents_it(children) -> None:
    drafts: dict[str, str] = {}
    observed: dict[str, Any] = {}
    holder: dict[str, BackgroundChildren] = {}

    async def observe_while_the_root_holds_the_result() -> None:
        harness = holder["harness"]
        async with tenant_context(harness.tenant):
            observed["user_read"] = await ArtifactService.get_artifact(drafts["presented"])
            observed["listed"] = {
                artifact.id for artifact in await ArtifactService.get_artifacts_by_conversation(harness.conversation_id)
            }
            observed["snapshot"] = await _snapshot(harness)
            observed["row"] = await ArtifactReadStore(await get_database()).get_artifact(drafts["presented"])

    async def script(call: ProviderCall) -> list[Any]:
        results = call.last_tool_results()
        if call.agent == "ResearchAgent":
            return [
                f"<report><title>Q3</title><content>{_SECRET}</content></report>",
                "<report><title>Kept</title><content>never published</content></report>",
            ]
        if "ResearchAgent" in results:
            drafts["presented"], drafts["kept"] = dict.fromkeys(_ARTIFACT_ID.findall(results["ResearchAgent"]))
            await observe_while_the_root_holds_the_result()
            return [f'Here is the report.\n\n<artifact ref="{drafts["presented"]}" />']
        return [ToolUse("ResearchAgent", {"message": "Draft the Q3 report.", "blocking": True})]

    harness: BackgroundChildren = await children(script)
    holder["harness"] = harness
    async with tenant_context(harness.tenant):
        db = await get_database()
        report = await get_artifact_spec(db, "report")
        await AgentCatalogStore(db).assign_artifact(harness.agent_ids["ResearchAgent"], report.id)
    await harness.root_turn("Have the research agent draft the Q3 report.")
    harness.assert_clean()

    presented, kept = drafts["presented"], drafts["kept"]
    (child_call_id,) = await harness.child_call_ids()
    assert observed["user_read"] is None
    assert observed["row"].draft.owner_call_id == child_call_id
    assert presented not in observed["listed"]
    assert _SECRET not in observed["snapshot"]
    assert presented not in observed["snapshot"]
    assert kept not in observed["snapshot"]

    async with tenant_context(harness.tenant):
        published = await ArtifactService.get_artifact(presented)
        listed = {
            artifact.id for artifact in await ArtifactService.get_artifacts_by_conversation(harness.conversation_id)
        }
        snapshot = await _snapshot(harness)
        kept_row = await ArtifactReadStore(await get_database()).get_artifact(kept)
        kept_user_read = await ArtifactService.get_artifact(kept)
    assert published is not None and published.draft is None
    assert published.content["content"] == _SECRET
    assert presented in listed
    assert f'id=\\"{presented}\\"' in snapshot
    assert kept_row.draft is not None
    assert kept_user_read is None
    assert kept not in listed
    assert kept not in snapshot
