"""Visual batches survive intervening work and checkpoint before full-deck paging."""

import hashlib
import importlib
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from reportlab.pdfgen import canvas

from framework.agents.agent import Agent
from framework.exceptions import ToolError
from framework.knowledge.sources.slide_deck import DeckManifest, SlideDeck, SlideEvidence
from framework.models.enums import INJECTED_CONTINUATION_KEY
from framework.models.executable import ExecutionContext
from framework.tools.result_serialization import tool_result_to_json_string
from framework.tools.runtime_context import build_tool_runtime_context
from framework.vision import file_views
from tools.attachments.view_file import view_file

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture
def visual_deck(monkeypatch):
    output = io.BytesIO()
    pdf = canvas.Canvas(output, pagesize=(320, 180))
    for number in range(1, 25):
        pdf.setFillColorRGB(number / 24, 0, 0)
        pdf.rect(0, 0, 320, 180, stroke=0, fill=1)
        pdf.showPage()
    pdf.save()
    payload = output.getvalue()
    manifest = DeckManifest(
        original_key="attachments/review.pptx",
        original_sha256="a" * 64,
        pdf_sha256=hashlib.sha256(payload).hexdigest(),
        slides=[SlideEvidence(number=n, native_text=f"SLIDE {n}\n[Image]", ocr_text="") for n in range(1, 25)],
    )
    deck = SlideDeck(manifest, payload, "b" * 64)
    module = importlib.import_module("tools.attachments.view_file")
    monkeypatch.setattr(
        module,
        "require_view_source",
        AsyncMock(return_value=file_views.ViewSource("tenant", "slides", manifest.original_key, "a" * 64)),
    )
    prepare = AsyncMock(return_value=file_views.ViewedFile.from_deck(deck))
    monkeypatch.setattr(module, "load_view", prepare)
    monkeypatch.setattr(
        file_views, "require_selected_view", AsyncMock(return_value=file_views.ViewedFile.from_deck(deck))
    )
    return SimpleNamespace(deck=deck, source=str(uuid4()), prepare=prepare)


async def _view(history, source, numbers, observations):
    call_id = str(uuid4())
    arguments = {"source": source, "pages": numbers, "previous_observations": observations}
    history.append(
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "view_file", "arguments": json.dumps(arguments)},
                }
            ],
        }
    )
    result = await view_file(
        **arguments, runtime=build_tool_runtime_context(call_id=call_id, conversation_history=history)
    )
    history.append(
        {
            "role": "tool",
            "name": "view_file",
            "tool_call_id": call_id,
            "content": tool_result_to_json_string(result, tool_name="view_file", tool_call_id=call_id),
        }
    )
    return result


class _ResponseChain:
    def prepare_metadata(self):
        return {}

    async def record(self, _metadata):
        return None


async def _provider_request(history):
    requests = []

    class Provider:
        async def create_response(self, **kwargs):
            requests.append(kwargs["messages"])

            async def stream():
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="Reviewed"), finish_reason="stop")]
                )

            return stream()

    # A non-chaining provider must see prior observations in its full history;
    # it cannot recover visual details from OpenAI's server-side response state.
    agent = Agent(
        name="VisualPagingReview", llm_service=Provider(), llm_config={"model": "anthropic/claude-sonnet-4-6"}
    )
    context = ExecutionContext(call_id=str(uuid4()), conversation_history=history)
    async for _ in agent.chat(messages=history, context=context, tools=[], response_chain=_ResponseChain()):
        pass
    assert len(requests) == 1
    return requests[0]


def _image_count(request):
    return sum(
        part.get("type") == "image_url"
        for message in request
        if isinstance(message.get("content"), list)
        for part in message["content"]
    )


@pytest.mark.asyncio
async def test_latest_visual_batch_survives_other_tools_and_parent_continuations(visual_deck):
    history = [{"role": "user", "content": "Compare the slide colors"}]
    await _view(history, visual_deck.source, [1, 2], "")
    history.extend(
        [
            {
                "role": "assistant",
                "tool_calls": [{"id": "calc", "function": {"name": "calculator", "arguments": "{}"}}],
            },
            {"role": "tool", "name": "calculator", "tool_call_id": "calc", "content": "2"},
            {"role": "user", "content": "Include chart colors in the answer", INJECTED_CONTINUATION_KEY: True},
        ]
    )
    durable = json.dumps(history)
    request = await _provider_request(history)
    assert _image_count(request) == 2
    assert json.dumps(history) == durable
    assert "data:image" not in durable
    history.append({"role": "user", "content": "Start a separate question"})
    assert _image_count(await _provider_request(history)) == 0


@pytest.mark.asyncio
async def test_replacement_requires_bound_observations_before_loading_new_visuals(visual_deck):
    history = [{"role": "user", "content": "Review the deck"}]
    await _view(history, visual_deck.source, [1, 2], "")
    visual_deck.prepare.reset_mock()
    with pytest.raises(ToolError, match="Before replacing the current view batch"):
        await view_file(
            visual_deck.source,
            "",
            [3, 4],
            runtime=build_tool_runtime_context(call_id=str(uuid4()), conversation_history=history),
        )
    visual_deck.prepare.assert_not_awaited()
    assert _image_count(await _provider_request(history)) == 2


@pytest.mark.asyncio
async def test_full_deck_paging_keeps_durable_visual_findings_beyond_sixteen_slides(visual_deck):
    history = [{"role": "user", "content": "Review all 24 slide panels"}]
    observations = [
        "",
        "Slides 1–8 have dark red panels; labels are unreadable.",
        "Slides 9–16 have medium red panels; no arrows are visible.",
    ]
    for index, numbers in enumerate((list(range(1, 9)), list(range(9, 17)), list(range(17, 25)))):
        result = await _view(history, visual_deck.source, numbers, observations[index])
        request = await _provider_request(history)
        assert _image_count(request) == 8
        if index:
            checkpoint = result["observation_checkpoint"]
            assert checkpoint == {
                "selections": [
                    {
                        "source": visual_deck.source,
                        "kind": "slides",
                        "pages": list(range(1 + (index - 1) * 8, 9 + (index - 1) * 8)),
                        "asset_sha256": "b" * 64,
                    }
                ],
                "observations": observations[index],
            }
    replayed_request = await _provider_request(json.loads(json.dumps(history)))
    for observation in observations[1:]:
        assert observation in json.dumps(replayed_request, ensure_ascii=False)
    assert _image_count(replayed_request) == 8
    assert "data:image" not in json.dumps(history)
