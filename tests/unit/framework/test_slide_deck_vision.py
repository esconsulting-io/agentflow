"""Slide evidence must reach the provider as pixels without bypassing read policy."""

import base64
import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
import zipfile

from botocore.exceptions import ClientError
from PIL import Image
import pytest
from reportlab.pdfgen import canvas

from framework.agents.agent import Agent
from framework.context.tool_context import clear_context
from framework.exceptions import ToolError
from framework.knowledge import document_access
from framework.knowledge.sources import slide_deck
from framework.models.executable import ExecutionContext
from framework.tools.result_serialization import tool_result_to_json_string
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool
from framework.vision import file_views
from framework.vision.slide_context import AutomaticSlideContext
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.attachments.view_file import view_file as _view_file

pytestmark = [pytest.mark.unit, pytest.mark.fast]


async def view_pages(source, pages):
    return await _view_file(
        source, previous_observations="", pages=pages, runtime=build_tool_runtime_context(call_id="slide-test")
    )


class ObjectStore:
    def __init__(self):
        self.objects = {}
        self.reads = []
        self.writes = []

    async def download_bytes(self, key, *, max_bytes):
        self.reads.append(key)
        if key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        value = self.objects[key]
        assert len(value) <= max_bytes
        return value

    async def upload_bytes_if_absent(self, content, key, *, content_type):
        self.writes.append((key, content_type))
        if key in self.objects:
            return False
        self.objects[key] = content
        return True


def archive(key, original_sha256="a" * 64, count=2):
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(640, 360))
    for text in ("NATIVE STAGE 1", "SCREENSHOT SECRET 7391", *[f"Extra slide {n}" for n in range(3, count + 1)]):
        pdf.setFont("Helvetica", 22)
        pdf.drawString(50, 280, text)
        pdf.showPage()
    pdf.save()
    payload = output.getvalue()
    manifest = slide_deck.DeckManifest(
        original_key=key,
        original_sha256=original_sha256,
        pdf_sha256=hashlib.sha256(payload).hexdigest(),
        slides=[
            slide_deck.SlideEvidence(number=1, native_text="=== SLIDE 1 ===\nNATIVE STAGE 1", ocr_text=""),
            slide_deck.SlideEvidence(
                number=2, native_text="=== SLIDE 2 ===\n[Image]", ocr_text="SCREENSHOT SECRET 7391"
            ),
        ]
        + [
            slide_deck.SlideEvidence(number=n, native_text=f"Extra slide {n}", ocr_text="") for n in range(3, count + 1)
        ],
    )
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as package:
        package.writestr("manifest.json", manifest.model_dump_json())
        package.writestr("slides.pdf", payload)
    return result.getvalue()


@pytest.fixture
def authorized_deck(monkeypatch):
    clear_context()
    tenant = "slide-test"
    user = canonical_test_user_id("slide-reader")
    file_id = str(uuid4())
    key = f"attachments/universal/unassigned/{file_id}_test.pptx"
    store = ObjectStore()
    store.objects[slide_deck.asset_key(key, "a" * 64)] = archive(key)
    set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=user, agent_id=str(uuid4()))
    metadata = {
        "file_id": file_id,
        "original_name": "test.pptx",
        "uploaded_by_user_id": user,
        "file_type": ".pptx",
        "content_hash": "a" * 64,
        "s3_key": key,
    }
    monkeypatch.setattr(file_views, "get_attachment_metadata", AsyncMock(return_value=metadata))
    stores = {tenant: store, "other-tenant": ObjectStore()}
    monkeypatch.setattr(slide_deck, "get_s3_service", lambda selected: stores[selected])
    yield SimpleNamespace(source=file_id, store=store, key=key, metadata=metadata, tenant=tenant)
    clear_context()


class Chain:
    def prepare_metadata(self):
        return {}

    async def record(self, _metadata):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("source_kind", ["attachment", "kb"])
@pytest.mark.parametrize("checksum", [None, "", "g" * 64, "A" * 64])
async def test_invalid_original_checksum_is_nonretryable_before_asset_reads(
    authorized_deck, monkeypatch, source_kind, checksum
):
    source = authorized_deck.source
    if source_kind == "kb":
        source = "kb://test-kb/test-document"
        monkeypatch.setattr(
            file_views,
            "require_kb_document_reference",
            AsyncMock(
                return_value=(
                    None,
                    {"file_name": "deck.pptx", "s3_key": authorized_deck.key, "original_sha256": checksum},
                )
            ),
        )
    else:
        authorized_deck.metadata["content_hash"] = checksum

    selection = file_views.ViewSelection(source=source, kind="slides", pages=[1], asset_sha256="b" * 64)
    with pytest.raises(ToolError, match="checksum.*Rebuild or re-upload") as caught:
        await file_views.require_selected_view(selection)

    assert caught.value.is_retryable is False
    assert authorized_deck.store.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source", ["attached_document:899fc198-e411-428f-bac2-a3a21470e851", " file ", "kb://bad/path/extra"]
)
async def test_malformed_slide_source_is_a_nonretryable_validation_error(authorized_deck, source):
    tool = Tool(name="view_file", description="Inspect files", func=_view_file.func, strict_runtime_contract=True)
    events = [
        event
        async for event in tool.run(
            input={"source": source, "pages": [1], "previous_observations": ""},
            runtime=build_tool_runtime_context(call_id="malformed-source"),
            stream=False,
        )
    ]
    error = next(event.content for event in events if event.type.value == "error")
    assert error["error_type"] == "ToolValidationError"
    assert error["retryable"] is False
    assert "canonical" in error["error_message"] or "kb://" in error["error_message"]
    assert "mappingproxy" not in str(error)
    assert authorized_deck.store.reads == []


@pytest.mark.asyncio
async def test_zoom_reaches_dispatch_with_overview_and_preserves_automatic_context(authorized_deck):
    crop = slide_deck.SlideCrop(left=0.5, top=0.0, right=1.0, bottom=1.0)
    tool = Tool(name="view_file", description="Inspect files", func=_view_file.func, strict_runtime_contract=True)
    events = [
        event
        async for event in tool.run(
            input={
                "source": authorized_deck.source,
                "pages": [2],
                "previous_observations": "",
                "crop": crop.model_dump(),
            },
            runtime=build_tool_runtime_context(call_id="zoom"),
            stream=False,
        )
    ]
    assert not [event for event in events if event.type.value == "error"]
    result = next(event.content["result"] for event in events if event.type.value == "end")
    assert result["crop"] == crop.model_dump()
    history = [
        {"role": "user", "content": "Zoom the right-hand diagram"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "zoom",
                    "function": {
                        "name": "view_file",
                        "arguments": json.dumps(
                            {"source": authorized_deck.source, "pages": [2], "crop": crop.model_dump()}
                        ),
                    },
                }
            ],
        },
        {"role": "tool", "name": "view_file", "tool_call_id": "zoom", "content": json.dumps(result)},
    ]
    original = json.dumps(history)
    authorized_deck.store.reads.clear()
    request = await file_views.append_view_images(
        history,
        model="openai/gpt-5.4",
        conversation_id=None,
        automatic=AutomaticSlideContext(query="Read screenshot", sources=[authorized_deck.source]),
    )
    parts = request[-1]["content"]
    images = [
        Image.open(io.BytesIO(base64.b64decode(part["image_url"]["url"].split(",")[1])))
        for part in parts
        if part["type"] == "image_url"
    ]
    assert len(images) == 3  # both automatic overviews plus the selected zoom
    assert [(image.width, image.height) for image in images[:2]] == [(1600, 900), (1600, 900)]
    assert images[2].height == 1600 and images[2].width < 1600
    assert "zoom {'left': 0.5" in str(parts)
    assert json.dumps(history) == original
    assert len(authorized_deck.store.reads) == 1


@pytest.mark.asyncio
async def test_invalid_zoom_geometry_is_rejected_before_any_source_read(authorized_deck):
    tool = Tool(name="view_file", description="Inspect files", func=_view_file.func, strict_runtime_contract=True)
    events = [
        event
        async for event in tool.run(
            input={
                "source": authorized_deck.source,
                "pages": [2],
                "previous_observations": "",
                "crop": {"left": 0.8, "top": 0.0, "right": 0.2, "bottom": 1.0},
            },
            runtime=build_tool_runtime_context(call_id="invalid-zoom"),
            stream=False,
        )
    ]
    error = next(event.content for event in events if event.type.value == "error")
    assert error["error_type"] == "ToolValidationError"
    assert error["retryable"] is False
    assert "width and height each at least 0.02" in error["error_message"]
    assert authorized_deck.store.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["none", "checkpoint", "retry"])
async def test_first_provider_request_has_relevant_slides_without_a_tool_call(authorized_deck, recovery, monkeypatch):
    from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext

    requests = []

    class Provider:
        async def create_response(self, **kwargs):
            requests.append(kwargs["messages"])
            if recovery == "retry" and len(requests) == 1:
                from litellm.exceptions import ContextWindowExceededError

                raise ContextWindowExceededError(message="context full", model="openai/gpt-5.4", llm_provider="openai")

            async def stream():
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="7391"), finish_reason="stop")]
                )

            return stream()

    history = [{"role": "user", "content": "Read the screenshot secret on physical slide 2"}]
    original = json.dumps(history)
    agent = Agent(name="SlideAutomaticTest", llm_service=Provider(), llm_config={"model": "openai/gpt-5.4"})
    recovered = [{"role": "user", "content": "Continue from the slide observations."}]
    monkeypatch.setattr(agent.memory_manager, "reactive_recovery", AsyncMock(return_value=recovered))
    monkeypatch.setattr(agent.memory_manager, "manage_conversation_history", AsyncMock(return_value=recovered))
    monkeypatch.setattr(
        agent.memory_manager,
        "count_outbound_context_tokens",
        AsyncMock(side_effect=[10_000_000, 10] if recovery == "checkpoint" else [10, 10]),
    )
    runtime = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        slide_context=AutomaticSlideContext(
            query=history[0]["content"],
            sources=[authorized_deck.source],
        ),
    )
    async for _ in agent.chat(
        messages=history,
        context=ExecutionContext(call_id=str(uuid4())),
        request_context=runtime,
        tools=[],
        response_chain=Chain(),
    ):
        pass
    parts = requests[-1][-1]["content"]
    assert isinstance(parts, list), "The first provider request must contain actual image parts"
    images = [part for part in parts if part["type"] == "image_url"]
    assert len(images) == 2
    assert all(base64.b64decode(part["image_url"]["url"].split(",")[1]).startswith(b"\x89PNG") for part in images)
    assert json.dumps(history) == original
    assert len(authorized_deck.store.reads) == (1 if recovery == "none" else 2)
    assert not authorized_deck.store.writes
    restored = RuntimeContext.from_payload(runtime.to_payload())
    assert restored.slide_context == runtime.slide_context
    assert restored.for_child_agent().slide_context is None


@pytest.mark.asyncio
async def test_automatic_slide_pixels_do_not_bypass_revoked_attachment_access(authorized_deck):
    authorized_deck.metadata["uploaded_by_user_id"] = "other-owner"
    messages = await file_views.append_view_images(
        [{"role": "user", "content": "Read diagram"}],
        model="openai/gpt-5.4",
        conversation_id=None,
        automatic=AutomaticSlideContext(query="Read diagram", sources=[authorized_deck.source]),
    )
    assert "Do not guess" in str(messages[-1])
    assert "image_url" not in str(messages[-1])
    assert authorized_deck.store.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recovery", ["none", "checkpoint", "retry", "checkpoint_revoked", "retry_revoked", "checkpoint_oversized"]
)
async def test_selected_slide_reaches_provider_and_not_durable_history(authorized_deck, recovery, monkeypatch):
    result = await view_pages(authorized_deck.source, [2])
    authorized_deck.store.reads.clear()
    history = [
        {"role": "user", "content": "What is the screenshot secret?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_slide",
                    "type": "function",
                    "function": {
                        "name": "view_file",
                        "arguments": json.dumps({"source": authorized_deck.source, "pages": [2]}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "name": "view_file",
            "tool_call_id": "call_slide",
            "content": tool_result_to_json_string(result, tool_name="view_file", tool_call_id="call_slide"),
        },
    ]
    original = json.dumps(history)
    requests = []

    class Provider:
        async def create_response(self, **kwargs):
            requests.append(kwargs["messages"])
            if recovery.startswith("retry") and len(requests) == 1:
                from litellm.exceptions import ContextWindowExceededError

                raise ContextWindowExceededError(message="context full", model="openai/gpt-5.4", llm_provider="openai")

            async def stream():
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="7391"), finish_reason="stop")]
                )

            return stream()

    agent = Agent(name="SlideTestAgent", llm_service=Provider(), llm_config={"model": "openai/gpt-5.4"})
    # The memory manager owns summarization; this regression owns the rebuilt
    # provider payload when its summary no longer contains the selection tool.
    recovered = [{"role": "user", "content": "Continue from the slide observations."}]

    async def recover(*_args, **_kwargs):
        if recovery.endswith("revoked"):
            authorized_deck.metadata["uploaded_by_user_id"] = "different-owner"
        return recovered

    monkeypatch.setattr(agent.memory_manager, "reactive_recovery", recover)
    monkeypatch.setattr(agent.memory_manager, "manage_conversation_history", recover)
    measured = []

    async def count_request(messages, **_kwargs):
        measured.append(messages)
        return (
            10_000_000
            if recovery.startswith("checkpoint") and (len(measured) == 1 or recovery.endswith("oversized"))
            else 10
        )

    monkeypatch.setattr(agent.memory_manager, "count_outbound_context_tokens", count_request)
    context = ExecutionContext(call_id=str(uuid4()), conversation_history=history)
    if recovery.endswith("revoked"):
        with pytest.raises(ToolError) as error:
            async for _ in agent.chat(messages=history, context=context, tools=[], response_chain=Chain()):
                pass
        assert error.value.error_type == "ACCESS_DENIED"
        assert len(requests) == (1 if recovery.startswith("retry") else 0)
        assert len(authorized_deck.store.reads) == 1  # no pixel read after revocation
        assert "data:image" not in json.dumps(context.conversation_history)
        return
    if recovery.endswith("oversized"):
        from framework.agents.conversation_memory import OutboundContextBudgetExceeded

        with pytest.raises(OutboundContextBudgetExceeded):
            async for _ in agent.chat(messages=history, context=context, tools=[], response_chain=Chain()):
                pass
        assert requests == []  # retaining pixels cannot bypass the final budget guard
        assert len(measured) == 2
        assert all("image_url" in str(request) for request in measured)
        assert "data:image" not in json.dumps(context.conversation_history)
        return
    async for _ in agent.chat(messages=history, context=context, tools=[], response_chain=Chain()):
        pass
    parts = requests[-1][-1]["content"]
    assert isinstance(parts, list), "Compaction/retry must retain the selected pixels at provider dispatch"
    labels = [part["text"] for part in parts if part["type"] == "text"]
    assert any("physical slide 2" in text for text in labels)
    assert not any("physical slide 1" in text for text in labels)
    images = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
    assert len(images) == 1
    assert base64.b64decode(images[0].split(",")[1]).startswith(b"\x89PNG")
    assert json.dumps(history) == original
    assert "SCREENSHOT SECRET 7391" in result["evidence"][0]
    assert authorized_deck.store.writes == []  # warm viewing never rebuilds assets
    assert "data:image" not in original
    assert "data:image" not in json.dumps(context.conversation_history)
    for request in [*measured, *requests]:
        assert (
            sum(
                part.get("type") == "image_url"
                for message in request
                if isinstance(message.get("content"), list)
                for part in message["content"]
            )
            == 1
        )


@pytest.mark.asyncio
async def test_attachment_permission_is_rechecked_before_cached_pixels(authorized_deck):
    result = await view_pages(authorized_deck.source, [1])
    authorized_deck.metadata["uploaded_by_user_id"] = "different-owner"
    authorized_deck.store.reads.clear()
    with pytest.raises(ToolError) as error:
        await file_views.require_selected_view(
            file_views.ViewSelection(
                source=authorized_deck.source, kind="slides", pages=[1], asset_sha256=result["asset_sha256"]
            )
        )
    assert error.value.error_type == "ACCESS_DENIED"
    assert authorized_deck.store.reads == []


@pytest.mark.asyncio
async def test_kb_text_and_slide_reads_share_signed_scope_denial(monkeypatch):
    clear_context()
    set_full_context_fixture(
        bearer_token=None, tenant_id="slide-test", user_id=canonical_test_user_id("reader"), agent_id=str(uuid4())
    )
    from framework.context.tool_context import set_knowledge_bases

    set_knowledge_bases([])
    reads = AsyncMock(side_effect=AssertionError("Denied reads must never reach the database"))
    monkeypatch.setattr(document_access, "get_database", reads)
    # ``read_kb_document`` denies through ``kb_document_reader`` (its own integration coverage); only the slide
    # reader resolves KB documents through ``document_access``.
    with pytest.raises(ToolError) as error:
        await view_pages("kb://blocked/document", [1])
    assert error.value.error_type == "NOT_FOUND"
    reads.assert_not_awaited()
    clear_context()


@pytest.mark.asyncio
@pytest.mark.parametrize("member", ["manifest.json", "slides.pdf"])
async def test_cached_archive_rejects_duplicate_members(authorized_deck, member):
    key = slide_deck.asset_key(authorized_deck.key, "a" * 64)
    payload = io.BytesIO(authorized_deck.store.objects[key])
    with zipfile.ZipFile(payload, "a") as package, pytest.warns(UserWarning, match="Duplicate name"):
        package.writestr(member, package.read(member))
    authorized_deck.store.objects[key] = payload.getvalue()

    with pytest.raises(ValueError, match="archive has invalid members"):
        await slide_deck.load_slide_deck(authorized_deck.tenant, authorized_deck.key, "a" * 64)


@pytest.mark.asyncio
async def test_assets_are_tenant_bound_and_checksum_checked(authorized_deck):
    assert (
        await slide_deck.load_slide_deck("other-tenant", authorized_deck.key, authorized_deck.metadata["content_hash"])
        is None
    )
    deck = await slide_deck.load_slide_deck(
        authorized_deck.tenant, authorized_deck.key, authorized_deck.metadata["content_hash"]
    )
    with pytest.raises(ValueError, match="original or rendered checksum"):
        slide_deck._read_archive(
            authorized_deck.store.objects[
                slide_deck.asset_key(authorized_deck.key, authorized_deck.metadata["content_hash"])
            ],
            "another-original",
            authorized_deck.metadata["content_hash"],
        )
    selection = file_views.ViewSelection(source=authorized_deck.source, kind="slides", pages=[1], asset_sha256="b" * 64)
    with pytest.raises(ToolError, match="changed or are unavailable"):
        await file_views.require_selected_view(selection)
    assert deck.manifest.slides[1].ocr_text == "SCREENSHOT SECRET 7391"


@pytest.mark.asyncio
async def test_native_and_ocr_publish_in_their_physical_slide_chunks(authorized_deck, tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.util import Inches

    from framework.knowledge.chunking import ChunkingOverrides
    from framework.knowledge.source_files import SourceFileInput
    from framework.knowledge.sources.file import FileKnowledgeSource

    path = tmp_path / "deck.pptx"
    presentation = Presentation()
    for label in ("NATIVE STAGE 1", "[Image]"):
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, Inches(4), Inches(1)).text = label
    presentation.save(path)
    authorized_deck.metadata["content_hash"] = hashlib.sha256(path.read_bytes()).hexdigest()
    authorized_deck.store.objects[
        slide_deck.asset_key(authorized_deck.key, authorized_deck.metadata["content_hash"])
    ] = archive(authorized_deck.key, authorized_deck.metadata["content_hash"])
    source = SourceFileInput(
        document_id=str(uuid4()), object_key=authorized_deck.key, source_file="deck.pptx", original_filename="deck.pptx"
    )
    knowledge_source = FileKnowledgeSource(
        paths=[str(path)],
        file_sources={str(path): source},
        tenant_id=authorized_deck.tenant,
        chunking_overrides=ChunkingOverrides(chunk_size=1000, overlap=0.0),
    )
    monkeypatch.setattr(knowledge_source, "_apply_batch_enrichment", AsyncMock())
    chunks = [chunk async for chunk in knowledge_source.load()]
    assert knowledge_source.extraction_errors == {}
    screenshot_chunks = [chunk for chunk in chunks if "SCREENSHOT SECRET 7391" in chunk.content]
    assert len(screenshot_chunks) == 1
    assert screenshot_chunks[0].metadata["slide_number"] == 2
    assert all("SCREENSHOT SECRET 7391" not in chunk.content for chunk in chunks if chunk.metadata["slide_number"] == 1)
    assert "SCREENSHOT SECRET 7391" in knowledge_source.get_source_document("deck.pptx").content


@pytest.mark.asyncio
async def test_large_native_evidence_still_supplies_requested_pixels(authorized_deck, monkeypatch):
    from framework.tools.result_bounding import fit_tool_message_content

    result = await view_pages(authorized_deck.source, [2])
    result["evidence"] = ["x" * 100_000]
    bounded = fit_tool_message_content(
        json.dumps(result), budget_chars=4000, tool_call_id="large_slide", tool_name="view_file"
    )
    messages = [
        {"role": "user", "content": "Inspect slide 2"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "large_slide",
                    "function": {
                        "name": "view_file",
                        "arguments": json.dumps({"source": authorized_deck.source, "pages": [2]}),
                    },
                }
            ],
        },
        {"role": "tool", "name": "view_file", "tool_call_id": "large_slide", "content": bounded},
    ]
    request = await file_views.append_view_images(messages, model="openai/gpt-5.4", conversation_id=None)
    assert sum(part["type"] == "image_url" for part in request[-1]["content"]) == 1


@pytest.mark.asyncio
async def test_text_only_model_reports_missing_visuals_instead_of_claiming_to_view(authorized_deck, monkeypatch):
    result = await view_pages(authorized_deck.source, [2])
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "slide",
                    "function": {
                        "name": "view_file",
                        "arguments": json.dumps({"source": authorized_deck.source, "pages": [2]}),
                    },
                }
            ],
        },
        {"role": "tool", "name": "view_file", "tool_call_id": "slide", "content": json.dumps(result)},
    ]
    monkeypatch.setattr(file_views, "supports_vision", lambda _model: False)
    authorized_deck.store.reads.clear()
    request = await file_views.append_view_images(messages, model="text-only-test", conversation_id=None)
    assert "does not support vision" in request[-1]["content"]
    assert authorized_deck.store.reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "deleted", "failed"])
async def test_durable_worker_dispatches_decks_and_records_terminal_outcome(authorized_deck, monkeypatch, outcome):
    from framework.services import slide_deck_jobs
    from framework.workers.batch_capacity import BatchJobBackgroundCapacity
    from framework.workers.batch_worker import BatchJobWorker
    from tests.fixtures.batch_jobs import make_batch_job_ownership

    job_id = str(uuid4())
    ownership = make_batch_job_ownership(job_id)
    metadata = None if outcome == "deleted" else authorized_deck.metadata
    monkeypatch.setattr(slide_deck_jobs, "get_attachment_metadata", AsyncMock(return_value=metadata))
    monkeypatch.setattr(slide_deck_jobs, "mark_processing", AsyncMock(return_value=ownership))
    completed, failed = AsyncMock(), AsyncMock()
    monkeypatch.setattr(slide_deck_jobs, "mark_completed", completed)
    monkeypatch.setattr(slide_deck_jobs, "mark_failed", failed)
    if outcome == "failed":
        authorized_deck.store.objects[
            slide_deck.asset_key(authorized_deck.key, authorized_deck.metadata["content_hash"])
        ] = b"corrupt archive"
    worker = BatchJobWorker(tenant=authorized_deck.tenant, background_capacity=BatchJobBackgroundCapacity(1))
    await worker._process_job(
        {
            "id": job_id,
            "claim_generation": 0,
            "created_by_user_id": None,
            "metadata": {"operation": slide_deck_jobs.OPERATION, "config": {"file_id": authorized_deck.source}},
        }
    )
    assert job_id in worker._async_job_tasks
    await worker._async_job_tasks[job_id]
    if outcome == "failed":
        failed.assert_awaited_once_with(ownership, "Slide asset archive is corrupt. Rebuild or re-upload this deck.")
        completed.assert_not_awaited()
    else:
        completed.assert_awaited_once_with(ownership)
        failed.assert_not_awaited()
    if outcome == "deleted":
        assert authorized_deck.store.reads == []
    assert authorized_deck.store.writes == []


@pytest.mark.asyncio
async def test_warm_view_remote_io_is_independent_of_selected_slide_count(authorized_deck):
    authorized_deck.store.objects[
        slide_deck.asset_key(authorized_deck.key, authorized_deck.metadata["content_hash"])
    ] = archive(authorized_deck.key, count=8)
    for numbers in ([1], list(range(1, 9))):
        authorized_deck.store.reads.clear()
        result = await view_pages(authorized_deck.source, numbers)
        messages = [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "batch",
                        "function": {
                            "name": "view_file",
                            "arguments": json.dumps({"source": authorized_deck.source, "pages": numbers}),
                        },
                    }
                ],
            },
            {"role": "tool", "name": "view_file", "tool_call_id": "batch", "content": json.dumps(result)},
        ]
        request = await file_views.append_view_images(messages, model="openai/gpt-5.4", conversation_id=None)
        assert sum(part["type"] == "image_url" for part in request[-1]["content"]) == len(numbers)
        assert (
            authorized_deck.store.reads
            == [slide_deck.asset_key(authorized_deck.key, authorized_deck.metadata["content_hash"])] * 2
        )
    assert authorized_deck.store.writes == []
