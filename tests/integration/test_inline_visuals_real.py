"""Opt-in real provider checks for streamed visuals and the separate file-export path.

Run with PLATFORM_LLM_API_KEY_SOURCE=environment, OPENAI_API_KEY and disposable PostgreSQL and Redis.
"""

from base64 import b64decode
from io import BytesIO
from uuid import uuid4

from docx import Document
from openpyxl import load_workbook
import pytest

from agentflow_core.app.endpoints.artifact_types import ArtifactTypeCreateRequest, create_artifact_type
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.defaults import artifact_id_for
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.guardrails import llm_evaluator
from agentflow_core.llm.litellm_service import LiteLLMService
from tests.fixtures.guardrail_chat import ChatHarness, root_answers
from tests.integration.test_agent_definition_history import history_api  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.real_api,
    pytest.mark.usefixtures("funded_processing_tenant"),
]


@pytest.fixture
async def visual_chat(history_api, monkeypatch, request):  # noqa: F811
    client, owner, _ = history_api
    db = await get_database()
    if request.param == "bundled":
        main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
        assert main is not None
        agent_id = main.id
    else:
        fields = {"name": "VisualTest", "description": "A general purpose assistant."}
        if request.param == "standalone":
            main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
            assert main is not None
            fields.update(parent_ids=[main.id], knowledge_base_ids=[], guardrail_ids=[])
        if request.param == "previous":
            fields["artifact_type_ids"] = [artifact_id_for(t) for t in ("html_canvas", "report", "spreadsheet")]
        response = await client.post("/api/v1/agents", json=fields)
        assert response.status_code == 201, response.text
        agent_id = response.json()["id"]
        if request.param == "previous":
            await bootstrap_tenant(db)
    harness = ChatHarness(monkeypatch, LiteLLMService(), llm_evaluator.call_guardrail_model)
    harness.principal = owner
    conversation = await ConversationService.create_conversation(owner_user_id=owner.user_id, agent_id=agent_id)
    return harness, agent_id, conversation.id


@pytest.mark.parametrize("visual_chat", ["bundled", "standalone", "previous"], indirect=True)
async def test_chart_demo_publishes_visuals(visual_chat):
    """Require visible artifacts without a loop of rejected drafts."""
    harness, agent_id, cid = visual_chat
    stream = await harness.stream(
        agent_id,
        "Show me a bunch of charts and tables. This is a test so make up whatever you want",
        conversation_id=cid,
        model="openai/gpt-5.4-mini",
    )
    answers = await root_answers(cid)
    saved = await ArtifactService.get_artifacts_by_conversation(cid)
    visible = [a.artifact_type for a in saved if a.id in stream and any(a.id in text for text, _ in answers)]
    assert sum("repairing_generated_content" in line for line in stream.splitlines() if line.startswith("data:")) <= 1
    assert visible.count("chart") >= 2 and "table" in visible, [text for text, _ in answers]


@pytest.mark.parametrize("visual_chat", ["standalone", "previous"], indirect=True)
async def test_specialized_chart_preserves_supplied_steps(visual_chat):
    """The short guide must still let an agent discover and render a specialized chart."""
    harness, agent_id, cid = visual_chat
    stream = await harness.stream(
        agent_id,
        "Show a waterfall chart of inventory. Start at 80 units, receive 30, then ship 12.",
        conversation_id=cid,
        model="openai/gpt-5.4-mini",
    )
    (chart,) = await ArtifactService.get_artifacts_by_conversation(cid)
    assert chart.id in stream and any(chart.id in text for text, _ in await root_answers(cid))
    assert chart.artifact_type == "chart" and chart.content["kind"] == "waterfall"
    assert chart.content["baseline"] == 80
    assert [row[chart.content["value_key"]] for row in chart.content["dataset"]["rows"]] == [30, -12]


@pytest.mark.parametrize("visual_chat", ["bundled", "standalone"], indirect=True)
async def test_grouped_visuals_load_layout_and_format(visual_chat):
    """A layout skill and an artifact spec must compose in the same turn."""
    harness, agent_id, cid = visual_chat
    stream = await harness.stream(
        agent_id,
        "Use the rich-ui skill to put two native bar charts side by side. "
        "Orders: Monday 11, Tuesday 13. Returns: Monday 2, Tuesday 3.",
        conversation_id=cid,
        model="openai/gpt-5.4-mini",
    )
    parts = await ConversationService.get_conversation_parts(cid, limit=None)
    calls = [p for p in parts if p.part_type == "tool_request"]
    assert not {"write_file", "save_as_file"}.intersection(p.tool_name for p in calls)
    assert any(
        p.tool_name == "load_skill" and p.input_data and p.input_data.get("skill_name") == "rich-ui" for p in calls
    )
    assert any(
        p.tool_name == "load_artifact_spec" and p.input_data and p.input_data.get("name") == "chart" for p in calls
    )
    saved = await ArtifactService.get_artifacts_by_conversation(cid)
    assert len(saved) == 2
    assert all(a.artifact_type == "chart" and a.content["kind"] == "bar" and a.id in stream for a in saved)
    [answer] = await root_answers(cid)
    group, closing, _ = answer[0].partition("<split>")[2].partition("</split>")
    assert closing and all(a.id in group for a in saved)


@pytest.mark.parametrize("visual_chat", ["standalone", "new"], indirect=True)
async def test_carousel_without_skill_hint(visual_chat):
    """A natural request must produce a navigable layout around real saved chart markers."""
    harness, agent_id, cid = visual_chat
    await harness.stream(
        agent_id,
        "Put three charts in a carousel. Show weekly visits as a line, orders as bars and returns as a line. "
        "Week one had 50 visits, 8 orders and 1 return. Week two had 61 visits, 10 orders and 2 returns.",
        conversation_id=cid,
        model="openai/gpt-5.4-mini",
    )
    saved = await ArtifactService.get_artifacts_by_conversation(cid)
    [answer] = await root_answers(cid)
    group, closing, _ = answer[0].partition("<carousel>")[2].partition("</carousel>")
    assert closing and len(saved) == 3
    assert all(item.artifact_type == "chart" and item.id in group for item in saved)


@pytest.mark.parametrize("model", ["openai/gpt-5.4-mini", "openai/gpt-5.4"])
@pytest.mark.parametrize("visual_chat", ["standalone", "new", "previous", "bundled"], indirect=True)
async def test_inline_visuals_and_follow_up_edit(visual_chat, model):
    harness, agent_id, cid = visual_chat
    stream = await harness.stream(
        agent_id,
        "Show me a line graph, a bar chart and a table inline, using the same sample data: "
        "weekly users 1200, 1380, 1310. No files.",
        conversation_id=cid,
        model=model,
    )
    parts = await ConversationService.get_conversation_parts(cid, limit=None)
    assert "create_artifact" not in {part.tool_name for part in parts}
    answers = await root_answers(cid)
    saved = await ArtifactService.get_artifacts_by_conversation(cid)
    assert sorted(a.artifact_type for a in saved) == ["chart", "chart", "table"]
    assert sorted(a.content["kind"] for a in saved if a.artifact_type == "chart") == ["bar", "line"]
    for artifact in saved:
        assert artifact.id in stream and any(artifact.id in text for text, _ in answers)
        rows = artifact.content["dataset"]["rows"]
        assert any([row[key] for row in rows] == [1200, 1380, 1310] for key in rows[0])

    await harness.stream(
        agent_id,
        "Rename just the bar chart to Weekly active users. Leave everything else unchanged.",
        conversation_id=cid,
        model=model,
    )
    expected = {a.id: a.content for a in saved}
    bar = next(a for a in saved if a.content.get("kind") == "bar")
    expected[bar.id] = {**bar.content, "title": "Weekly active users"}
    after = await ArtifactService.get_artifacts_by_conversation(cid)
    assert {a.id: a.content for a in after} == expected

    await harness.stream(
        agent_id,
        "Correct only the line graph's final value to 1450. Leave the other visuals unchanged.",
        conversation_id=cid,
        model=model,
    )
    line = next(a for a in saved if a.content.get("kind") == "line")
    last = expected[line.id]["dataset"]["rows"][-1]
    last[next(key for key, value in last.items() if value == 1310)] = 1450
    updated = await ArtifactService.get_artifacts_by_conversation(cid)
    assert {a.id: a.content for a in updated} == expected


@pytest.mark.parametrize("model", ["openai/gpt-5.4-mini", "openai/gpt-5.4"])
@pytest.mark.parametrize("visual_chat", ["standalone"], indirect=True)
async def test_export_new_report(visual_chat, monkeypatch, model):
    harness, agent_id, cid = visual_chat
    files = []

    async def capture(**kwargs):
        data = kwargs["content_bytes"]
        files.append([p.text for p in Document(BytesIO(data)).paragraphs])
        return {
            "file_id": "file_renewals",
            "name": kwargs["filename"],
            "size": len(data),
            "content_type": kwargs["content_type"],
        }

    monkeypatch.setattr("agentflow_core.attachments.artifact_export.ingest_bytes", capture)
    stream = await harness.stream(
        agent_id,
        "Create a short report titled Renewals saying exactly 'Three accounts renew this quarter.' "
        "and export it now as a downloadable Word DOCX file.",
        conversation_id=cid,
        model=model,
    )
    saved = await ArtifactService.get_artifacts_by_conversation(cid)
    assert len(files) == 1 and "Three accounts renew this quarter." in files[0]
    [download] = [a for a in saved if a.artifact_type == "saved_file"]
    [report] = [a for a in saved if a.artifact_type == "report"]
    answers = await root_answers(cid)
    assert download.id in stream and any(download.id in text for text, _ in answers), answers
    await harness.stream(
        agent_id,
        "Edit that same report to say 'Four accounts renew this quarter.' No new file needed.",
        conversation_id=cid,
        model=model,
    )
    after = await ArtifactService.get_artifacts_by_conversation(cid)
    assert {a.id for a in after} == {report.id, download.id}
    assert "Four accounts renew this quarter." in next(a.content["content"] for a in after if a.id == report.id)


@pytest.mark.parametrize(
    ("visual_chat", "region"), [("new", "Boston"), ("bundled", "District 9")], indirect=["visual_chat"]
)
async def test_custom_renderer_uses_request_values(visual_chat, region):
    harness, agent_id, cid = visual_chat
    await create_artifact_type(
        ArtifactTypeCreateRequest(
            name="regional_summary",
            label="Regional summary",
            description="Show the latest regional sales by location.",
            mdx_source='@surface summary catalog=basic\n@root\n<BarChart id="root" rows="{{/rows}}" />',
            example_data={"rows": [{"label": "Demo", "value": 999}]},
            agent_ids=[agent_id],
        ),
        harness.principal,
    )
    stream = await harness.stream(
        agent_id,
        f"Show the Regional summary artifact for sales in {region} (23) and Chicago (47).",
        conversation_id=cid,
        model="openai/gpt-5.4-mini",
    )
    artifacts = await ArtifactService.get_artifacts_by_conversation(cid)
    if len(artifacts) != 1:
        parts = await ConversationService.get_conversation_parts(cid, limit=None)
        pytest.fail(
            f"Expected one regional summary, got {[a.artifact_type for a in artifacts]}. "
            f"Tools: {[p.tool_name for p in parts if p.tool_name]}. "
            f"Answers: {[text for text, _ in await root_answers(cid)]}"
        )
    [saved] = artifacts
    assert saved.artifact_type == "regional_summary" and saved.id in stream
    assert sorted((row["label"], row["value"]) for row in saved.content["rows"]) == sorted(
        [(region, 23), ("Chicago", 47)]
    )


@pytest.mark.parametrize("visual_chat", ["new"], indirect=True)
async def test_workbook_edit_keeps_formula_and_recalculates_download(visual_chat):
    harness, agent_id, cid = visual_chat
    model = "openai/gpt-5.4-mini"
    stream = await harness.stream(
        agent_id,
        "Make an editable Excel workbook with one sheet called Sales. "
        "Set A1 to 6, B1 to 7, and C1 to the formula =A1*B1.",
        conversation_id=cid,
        model=model,
    )
    [first] = await ArtifactService.get_artifacts_by_conversation(cid)
    assert first.artifact_type == "spreadsheet" and first.id in stream
    assert first.content["calculation"]["sheets"][0]["cells"]["C1"]["value"] == 42
    await harness.stream(agent_id, "Change just A1 to 8.", conversation_id=cid, model=model)
    [edited] = await ArtifactService.get_artifacts_by_conversation(cid)
    assert edited.id == first.id
    data = b64decode(edited.content["calculation"]["xlsx_base64"])
    assert load_workbook(BytesIO(data))["Sales"]["C1"].value == "=A1*B1"
    assert load_workbook(BytesIO(data), data_only=True)["Sales"]["C1"].value == 56


@pytest.mark.parametrize("visual_chat", ["bundled", "new"], indirect=True)
async def test_named_format_and_chart_survive_a_catalog_change(visual_chat):
    """A new similarly named format must not divert a follow-up or turn native output into files."""
    harness, agent_id, cid = visual_chat

    async def add_format(label: str) -> str:
        name = f"custom_artifact_{uuid4().hex}"
        await create_artifact_type(
            ArtifactTypeCreateRequest(
                name=name,
                label=label,
                description=f"{label} status",
                mdx_source='@surface status catalog=basic\n@root\n<Text id="root">{{/project}}</Text>',
                example_data={"project": "Demo"},
                agent_ids=[agent_id],
            ),
            harness.principal,
        )
        return name

    target = await add_format("Dispatch log 418")
    model = "openai/gpt-5.4-mini"
    first = await harness.stream(
        agent_id,
        "Show the Dispatch log 418 using its saved format for project Elm. "
        "Also show a line graph of orders: Jan 12, Feb 15, Mar 11.",
        conversation_id=cid,
        model=model,
    )
    original = await ArtifactService.get_artifacts_by_conversation(cid)
    assert sorted(a.artifact_type for a in original) == ["chart", target]
    assert all(a.id in first for a in original)
    assert next(a for a in original if a.artifact_type == target).content["project"] == "Elm"

    await add_format("Dispatch log 481")
    second = await harness.stream(
        agent_id, "Show a second, separate Dispatch log 418 for project Oak.", conversation_id=cid, model=model
    )
    saved = await ArtifactService.get_artifacts_by_conversation(cid)
    original_ids = {a.id for a in original}
    assert original_ids < {a.id for a in saved}
    [added] = [a for a in saved if a.id not in original_ids]
    assert added.id in second and added.artifact_type == target and added.content["project"] == "Oak"
    parts = await ConversationService.get_conversation_parts(cid, limit=None)
    calls = [p.tool_name for p in parts if p.part_type == "tool_request"]
    assert not {"generate_image", "write_file", "save_as_file"}.intersection(calls), calls
