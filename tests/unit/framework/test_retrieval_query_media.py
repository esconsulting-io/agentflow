"""Unit coverage for caption-first retrieval query construction.

These exercise ``build_retrieval_query_text`` — the helper that turns a
(possibly multimodal) chat turn into the text that gets embedded for KB search.
The vision/caption LLM call is mocked deterministically; everything else is real
(gating, capping, fallback, text assembly).
"""

import pytest

from framework.knowledge import query_media as query_media_module
from framework.knowledge.query_media import build_retrieval_query_text
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def _image_content(name: str = "chart.png") -> dict:
    """An attachment payload dict shaped like ``gather_attachment_contents`` output."""
    return {
        "content": "",
        "metadata": {
            "file_type": ".png",
            "url": f"https://example.com/{name}",
        },
    }


def _text_content() -> dict:
    return {"content": "report body", "metadata": {"file_type": ".pdf"}}


class _RecordingAnalyzer:
    """Stands in for VisionAnalyzer; records the captioning call args."""

    instances: list["_RecordingAnalyzer"] = []

    def __init__(self, caption: str | None = "a bar chart of Q3 revenue by region"):
        self._caption = caption
        self.calls: list[dict] = []
        _RecordingAnalyzer.instances.append(self)

    async def describe_images_for_search(self, image_contents, *, model, max_chars):
        self.calls.append({"images": image_contents, "model": model, "max_chars": max_chars})
        return self._caption


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4"}), tenant_id="tenant-a")


@pytest.fixture(autouse=True)
def _reset_recorder():
    _RecordingAnalyzer.instances = []
    yield
    _RecordingAnalyzer.instances = []


def _install_analyzer(monkeypatch, caption="a bar chart of Q3 revenue by region"):
    monkeypatch.setattr(
        query_media_module,
        "VisionAnalyzer",
        lambda: _RecordingAnalyzer(caption=caption),
    )


def _force_vision_supported(monkeypatch, supported: bool):
    monkeypatch.setattr(query_media_module, "supports_vision", lambda _model: supported)
    if not supported:
        use_tenant_model_policy(monkeypatch, platform_model_policy(enabled=set()), tenant_id="tenant-a")


async def test_text_only_query_passes_through_without_vision_call(monkeypatch):
    # A captioning path that would explode if invoked, proving no VLM call.
    def _boom():
        raise AssertionError("captioning must not run for a text-only query")

    monkeypatch.setattr(query_media_module, "VisionAnalyzer", _boom)
    _force_vision_supported(monkeypatch, True)

    result = await build_retrieval_query_text("what is the revenue?", [], model="openai/vision-model")

    assert result == "what is the revenue?"


async def test_non_image_attachments_do_not_trigger_captioning(monkeypatch):
    def _boom():
        raise AssertionError("captioning must not run when there are no image attachments")

    monkeypatch.setattr(query_media_module, "VisionAnalyzer", _boom)
    _force_vision_supported(monkeypatch, True)

    result = await build_retrieval_query_text("summarize", [_text_content()], model="openai/vision-model")

    assert result == "summarize"


async def test_image_query_appends_caption_to_search_text(monkeypatch):
    _install_analyzer(monkeypatch, caption="a bar chart of Q3 revenue by region")
    _force_vision_supported(monkeypatch, True)

    result = await build_retrieval_query_text(
        "what does this show?",
        [_image_content()],
        model="openai/vision-model",
    )

    assert "what does this show?" in result
    assert "[image: a bar chart of Q3 revenue by region]" in result
    # The caption is part of the text that will be embedded — not dropped.
    assert result == "what does this show?\n\n[image: a bar chart of Q3 revenue by region]"


async def test_image_only_query_uses_caption_as_search_text(monkeypatch):
    _install_analyzer(monkeypatch, caption="a network topology diagram")
    _force_vision_supported(monkeypatch, True)

    result = await build_retrieval_query_text("", [_image_content()], model="openai/vision-model")

    assert result == "[image: a network topology diagram]"


async def test_caption_count_is_capped(monkeypatch):
    _install_analyzer(monkeypatch)
    _force_vision_supported(monkeypatch, True)
    monkeypatch.setattr(query_media_module, "RETRIEVAL_QUERY_CAPTION_MAX_IMAGES", 2)

    images = [_image_content(f"img{i}.png") for i in range(5)]
    await build_retrieval_query_text("describe", images, model="openai/vision-model")

    assert len(_RecordingAnalyzer.instances) == 1
    captioned = _RecordingAnalyzer.instances[0].calls[0]["images"]
    assert len(captioned) == 2


async def test_caption_model_uses_tenant_vision_model_when_request_model_lacks_vision(monkeypatch):
    _install_analyzer(monkeypatch)
    # The request model is not vision-capable; the tenant waterfall supplies one that is.
    monkeypatch.setattr(query_media_module, "supports_vision", lambda model: model == "openai/gpt-5.4")

    result = await build_retrieval_query_text("x", [_image_content()], model="text-only-model")

    assert _RecordingAnalyzer.instances[0].calls[0]["model"] == "openai/gpt-5.4"
    assert "[image:" in result


async def test_unavailable_vision_model_falls_back_to_text_only(monkeypatch):
    def _boom():
        raise AssertionError("captioning must not run when no vision model is available")

    monkeypatch.setattr(query_media_module, "VisionAnalyzer", _boom)
    _force_vision_supported(monkeypatch, False)

    result = await build_retrieval_query_text("describe this", [_image_content()], model="text-only-model")

    # Prior drop behaviour: image silently absent, text-only query preserved.
    assert result == "describe this"


async def test_captioning_failure_falls_back_to_text_only(monkeypatch):
    class _FailingAnalyzer:
        async def describe_images_for_search(self, *_args, **_kwargs):
            raise ConnectionError("vision endpoint down")

    monkeypatch.setattr(query_media_module, "VisionAnalyzer", _FailingAnalyzer)
    _force_vision_supported(monkeypatch, True)

    result = await build_retrieval_query_text("describe this", [_image_content()], model="openai/vision-model")

    assert result == "describe this"


async def test_empty_caption_falls_back_to_text_only(monkeypatch):
    _install_analyzer(monkeypatch, caption=None)
    _force_vision_supported(monkeypatch, True)

    result = await build_retrieval_query_text("describe this", [_image_content()], model="openai/vision-model")

    assert result == "describe this"
