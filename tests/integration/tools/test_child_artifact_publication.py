"""A real sub-agent's report reaches the user only when the root agent presents it (#1750 privacy).

The root agent and its sub-agent run their production turn loops on a bootstrapped tenant; only the model
provider is scripted. While the root agent holds the sub-agent's result, the report is a draft: user-facing
artifact reads, listings, and the conversation stream snapshot do not expose it. The root's presentation
publishes it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
import json
import re
from typing import Any

import pytest
import pytest_asyncio

from framework.artifacts import get_artifact as get_artifact_spec
from framework.database.connection import get_database, tenant_context
from framework.services.artifact_service import ArtifactService
from framework.services.tool_service import ToolService
from tests.integration.tools.background_children import (
    BackgroundChildren,
    ProviderCall,
    ToolUse,
    background_children,
)

pytestmark = [pytest.mark.integration]

_SECRET = "SECRET-CHILD-REPORT-BODY"
_ARTIFACT_ID = re.compile(r"(?<![A-Za-z0-9_-])art_[A-Za-z0-9_-]+")


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


async def _snapshot(harness: BackgroundChildren) -> str:
    from app.endpoints.conversations import (
        _build_conversation_stream_snapshot,
        _conversation_stream_snapshot_or_update_event,
    )

    return json.dumps(
        _conversation_stream_snapshot_or_update_event(
            "conversation_snapshot",
            harness.conversation_id,
            await _build_conversation_stream_snapshot(harness.conversation_id, harness.user_id),
        ),
        default=str,
    )


def _create_report(title: str, body: str) -> ToolUse:
    return ToolUse("create_artifact", {"artifact_type": "report", "content": {"title": title, "content": body}})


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
            observed["row"] = await (await get_database()).get_artifact(drafts["presented"])

    async def script(call: ProviderCall) -> list[Any]:
        results = call.last_tool_results()
        if call.agent == "ResearchAgent":
            if "create_artifact" not in results:
                return [_create_report("Q3", _SECRET)]
            created = _ARTIFACT_ID.search(results["create_artifact"]).group(0)
            if "presented" not in drafts:
                drafts["presented"] = created
                return [_create_report("Kept", "never presented")]
            drafts["kept"] = created
            return [f'Drafted.\n\n<artifact ref="{drafts["presented"]}" />']
        if "ResearchAgent" in results:
            await observe_while_the_root_holds_the_result()
            return [f'Here is the report.\n\n<artifact ref="{drafts["presented"]}" />']
        return [ToolUse("ResearchAgent", {"message": "Draft the Q3 report.", "blocking": True})]

    harness: BackgroundChildren = await children(script)
    holder["harness"] = harness
    async with tenant_context(harness.tenant):
        db = await get_database()
        report = await get_artifact_spec(db, "report")
        await db.assign_artifact(harness.agent_ids["ResearchAgent"], report.id)
        # The child needs each report's id within its turn to present one of them, so it holds create_artifact.
        creator = await ToolService.get_tool_by_name("create_artifact")
        assert creator is not None
        await db.assign_tool_to_agent(harness.agent_ids["ResearchAgent"], creator.id)

    await harness.root_turn("Have the research agent draft the Q3 report.")
    harness.assert_clean()

    presented, kept = drafts["presented"], drafts["kept"]
    (child_call_id,) = await harness.child_call_ids()
    assert observed["user_read"] is None
    assert observed["row"].draft.owner_call_id == child_call_id
    assert presented not in observed["listed"]
    assert _SECRET not in observed["snapshot"]
    assert presented not in observed["snapshot"]
    # Execution-only turns are visible before the root presents its answer.
    # The existing public draft trace permits only the type and display label.
    snapshot = json.loads(observed["snapshot"])
    draft_results = [
        event["content"]["result"]
        for message in snapshot["content"]["messages"]
        for event in message.get("unifiedEvents", [])
        if event["type"] == "end" and event.get("call_name") == "create_artifact"
    ]
    assert draft_results == [
        {"type": "artifact_draft", "artifact_type": "report", "label": "Report"},
        {"type": "artifact_draft", "artifact_type": "report", "label": "Report"},
    ]

    async with tenant_context(harness.tenant):
        published = await ArtifactService.get_artifact(presented)
        listed = {
            artifact.id for artifact in await ArtifactService.get_artifacts_by_conversation(harness.conversation_id)
        }
        snapshot = await _snapshot(harness)
        kept_row = await (await get_database()).get_artifact(kept)
        kept_user_read = await ArtifactService.get_artifact(kept)
    assert published is not None and published.draft is None
    assert published.content["content"] == _SECRET
    assert presented in listed
    assert f'id=\\"{presented}\\"' in snapshot
    assert kept_row.draft.owner_call_id == child_call_id
    assert kept_user_read is None
    assert kept not in listed
    assert kept not in snapshot
