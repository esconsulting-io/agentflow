"""Opt-in real provider checks for streamed visuals and the separate file-export path.

Run with PLATFORM_LLM_API_KEY_SOURCE=environment, OPENAI_API_KEY and disposable PostgreSQL and Redis.
"""

from base64 import b64decode
from io import BytesIO

from docx import Document
from openpyxl import load_workbook
import pytest

from app.endpoints.artifact_types import ArtifactTypeCreateRequest, create_artifact_type
from framework.artifacts.artifact_service import ArtifactService
from framework.artifacts.defaults import artifact_id_for
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.conversation_management.conversation_service import ConversationService
from framework.database.connection import get_database
from framework.guardrails import llm_evaluator
from framework.llm.litellm_service import LiteLLMService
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
async def test_nano_chart_demo_publishes_visuals(visual_chat):
    """A list headed 'Chart' must not pass as a displayed chart."""
    harness, agent_id, cid = visual_chat
    stream = await harness.stream(
        agent_id,
        "Show me a bunch of charts and tables. This is a test so make up whatever you want",
        conversation_id=cid,
        model="openai/gpt-5.4-nano",
    )
    answers = await root_answers(cid)
    saved = await ArtifactService.get_artifacts_by_conversation(cid)
    visible = [a.artifact_type for a in saved if a.id in stream and any(a.id in text for text, _ in answers)]
    assert visible.count("chart") >= 2 and "table" in visible, [text for text, _ in answers]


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

    monkeypatch.setattr("framework.attachments.artifact_export.ingest_bytes", capture)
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


@pytest.mark.parametrize("visual_chat", ["new"], indirect=True)
async def test_custom_renderer_uses_request_values(visual_chat):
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
        "Show the Regional summary artifact for sales in Boston (23) and Chicago (47).",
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
    assert sorted((row["label"], row["value"]) for row in saved.content["rows"]) == [("Boston", 23), ("Chicago", 47)]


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
