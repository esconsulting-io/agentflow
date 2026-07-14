"""Tests for the multimodal-aware reflection capability tool.

Reflection used to be structurally text-only: ``original_query`` was validated
``must be str`` and string-interpolated into a single text prompt, so on a
vision turn the judge never saw the image. These tests pin the new behaviour:

- a vision turn whose reflection model is vision-capable forwards the image
  content part to the LLM call (the composed user message preserves it);
- a text-only turn composes the same plain-text request as before (no media,
  no ``require_vision_model`` flag);
- when the reflection model is NOT vision-capable, a vision turn falls back to
  text extraction so text-only-model setups never break;
- the input validation caps the text portion and part count.

The LLM boundary is stubbed by capturing the exact ``messages`` /
``require_vision_model`` the tool sends — that captured request is the real
artifact under test, not a mock of the tool's own logic.
"""

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from config.settings import DEFAULT_REFLECTION_LLM_MODEL, REFLECTION_JUDGE_REQUEST_TIMEOUT_SECONDS
from framework.exceptions import ToolError
from framework.prompts.templates import REFINEMENT_PROMPT, REFLECTION_RUBRIC
from framework.tools.runtime_context import build_tool_runtime_context
from tests.utils.real_data_factory import RealTestDataFactory
from tools.internal import reflection as reflection_module
from tools.internal.reflection import (
    MAX_REFLECTION_QUERY_CHARS,
    MAX_REFLECTION_QUERY_PARTS,
    _build_original_request_content,
    _validate_original_query,
    reflection,
)

pytestmark = pytest.mark.unit

VISION_MODEL = "openai/gpt-5.4-mini"  # supports_vision == True in the registry
TEXT_ONLY_MODEL = "xai/grok-4.20"  # registry model without vision support

_ADEQUATE_JSON = '{"adequate": true, "critique": ""}'

_IMAGE_PART = {
    "type": "image_url",
    # Base64 payload far larger than MAX_REFLECTION_QUERY_CHARS so a regression
    # that lets the blob into the text portion would trip the char cap.
    "image_url": {"url": "data:image/png;base64," + "A" * (MAX_REFLECTION_QUERY_CHARS + 4000), "detail": "low"},
}


def _runtime(history: list[dict[str, Any]] | None = None):
    return build_tool_runtime_context(
        call_id="call_reflection",
        conversation_history=history,
    )


class _CapturingLLMService:
    """Fake LLM service that records the request and returns a canned verdict."""

    def __init__(self, content: str = _ADEQUATE_JSON):
        self.captured: dict[str, Any] = {}
        self._content = content

    async def create_chat_completion(self, **kwargs: Any) -> Any:
        self.captured = kwargs
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self._content))])


async def _run_reflection(original_query: Any, *, model: str) -> _CapturingLLMService:
    """Invoke the reflection tool against a given judge model and capture the LLM call.

    The judge always runs on ``DEFAULT_REFLECTION_LLM_CONFIG`` (callers cannot
    override it), so the model under test is injected by patching that config —
    mirroring how a deployment would configure the judge model.
    """
    fake = _CapturingLLMService()
    judge_config = {"model": model, "temperature": 0.0}
    with (
        patch.object(reflection_module.ServiceRegistry, "get", return_value=fake),
        patch.object(reflection_module, "DEFAULT_REFLECTION_LLM_CONFIG", judge_config),
    ):
        results = [
            result
            async for result in reflection(
                response="The image shows a single red sports car.",
                original_query=original_query,
                runtime=_runtime(),
            )
        ]
    assert len(results) == 1
    return fake


def _image_parts(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return []
    return [part for part in content if isinstance(part, dict) and part.get("type") == "image_url"]


def _text_from_message_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _contains_terms(text: str, terms: tuple[str, ...]) -> bool:
    lower_text = text.lower()
    return all(term.lower() in lower_text for term in terms)


def _text_message_content_containing(messages: list[dict[str, Any]], *, role: str, snippet: str) -> str:
    for message in messages:
        content = _text_from_message_content(message["content"])
        if message["role"] == role and snippet in content:
            return content
    raise AssertionError(f"No {role!r} text message contained {snippet!r}")


def _last_text_message_content(messages: list[dict[str, Any]], *, role: str) -> str:
    for message in reversed(messages):
        content = _text_from_message_content(message["content"])
        if message["role"] == role and content:
            return content
    raise AssertionError(f"No {role!r} text message contained text")


def _message_content_with_image(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for message in messages:
        content = message["content"]
        if isinstance(content, list) and _image_parts(content):
            return content
    raise AssertionError("No multimodal message contained an image part")


class _DeterministicCompletionJudge(_CapturingLLMService):
    """Rule-based judge fixture that exercises the completion rubric inputs."""

    def __init__(self, *, tool_name: str):
        super().__init__()
        self._tool_name = tool_name

    async def create_chat_completion(self, **kwargs: Any) -> Any:
        self.captured = kwargs
        messages = kwargs["messages"]
        system_text = "\n".join(
            _text_from_message_content(message["content"]) for message in messages if message["role"] == "system"
        )
        answer_text = _last_text_message_content(messages, role="user")
        evaluation_text = "\n".join(_text_from_message_content(message["content"]) for message in messages)
        has_tool_context = f'available tool "{self._tool_name.lower()}"' in evaluation_text.lower()
        has_completion_axis = all(
            phrase in system_text
            for phrase in (
                "task completion",
                "concrete deliverable",
                "genuinely cannot be inferred",
            )
        )

        if (
            has_completion_axis
            and has_tool_context
            and _contains_terms(answer_text, ("want", "check", "pipeline", "forecast"))
        ):
            content = json.dumps(
                {
                    "adequate": False,
                    "critique": (
                        "The response punts instead of using the available "
                        f"{self._tool_name} tool to return the requested forecast."
                    ),
                }
            )
        elif (
            has_completion_axis
            and has_tool_context
            and _contains_terms(answer_text, ("which", "region", "check", "pipeline", "forecast"))
        ):
            content = json.dumps({"adequate": True, "critique": ""})
        else:
            content = json.dumps(
                {
                    "adequate": False,
                    "critique": "The deterministic judge fixture did not recognize the completion-rubric context.",
                }
            )

        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


# ---------------------------------------------------------------------------
# Vision turn + vision model: image reaches the LLM call
# ---------------------------------------------------------------------------


async def test_vision_turn_forwards_image_part_to_llm() -> None:
    original_query = [
        {"type": "text", "text": "What car is in this photo?"},
        _IMAGE_PART,
    ]

    fake = await _run_reflection(original_query, model=VISION_MODEL)

    messages = fake.captured["messages"]
    assert any(message["role"] == "system" for message in messages)
    image_parts = _image_parts(_message_content_with_image(messages))
    assert len(image_parts) == 1
    assert image_parts[0]["image_url"]["url"] == _IMAGE_PART["image_url"]["url"]
    # The vision request must flag a vision model so any tenant remap also
    # lands on a vision-capable model.
    assert fake.captured["require_vision_model"] is True


async def test_vision_turn_preserves_user_text_alongside_image() -> None:
    original_query = [
        {"type": "text", "text": "Identify the make and model."},
        _IMAGE_PART,
    ]

    fake = await _run_reflection(original_query, model=VISION_MODEL)

    request_content = _message_content_with_image(fake.captured["messages"])
    text_parts = [p for p in request_content if p.get("type") == "text"]
    joined = " ".join(p["text"] for p in text_parts)
    assert "Identify the make and model." in joined


# ---------------------------------------------------------------------------
# Text-only turn: composes plain text, no media, no vision flag
# ---------------------------------------------------------------------------


async def test_text_only_turn_composes_plain_text_request() -> None:
    fake = await _run_reflection("Summarize the quarterly report.", model=VISION_MODEL)

    messages = fake.captured["messages"]
    request_content = _text_message_content_containing(
        messages,
        role="user",
        snippet="Summarize the quarterly report.",
    )
    assert "Original User Request:" in request_content
    assert fake.captured["require_vision_model"] is False


async def test_text_only_turn_has_no_image_parts() -> None:
    fake = await _run_reflection("Plain text question.", model=VISION_MODEL)

    for message in fake.captured["messages"]:
        assert not _image_parts(message["content"])


# ---------------------------------------------------------------------------
# Non-vision model: vision turn falls back to text extraction
# ---------------------------------------------------------------------------


async def test_non_vision_model_falls_back_to_text_for_vision_turn() -> None:
    original_query = [
        {"type": "text", "text": "Describe the chart trend."},
        _IMAGE_PART,
    ]

    fake = await _run_reflection(original_query, model=TEXT_ONLY_MODEL)

    # No image survives — the text portion is extracted into a plain string.
    request_content = _text_message_content_containing(
        fake.captured["messages"],
        role="user",
        snippet="Describe the chart trend.",
    )
    assert "Original User Request:" in request_content
    assert fake.captured["require_vision_model"] is False


def test_build_request_content_text_fallback_is_not_multimodal() -> None:
    content, send_media = _build_original_request_content(
        [{"type": "text", "text": "hi"}, _IMAGE_PART],
        reflection_model=TEXT_ONLY_MODEL,
    )
    assert send_media is False
    assert isinstance(content, str)
    assert "hi" in content


def test_build_request_content_vision_keeps_parts() -> None:
    content, send_media = _build_original_request_content(
        [{"type": "text", "text": "hi"}, _IMAGE_PART],
        reflection_model=VISION_MODEL,
    )
    assert send_media is True
    assert isinstance(content, list)
    assert any(p.get("type") == "image_url" for p in content)


# ---------------------------------------------------------------------------
# Validation: text caps and part caps
# ---------------------------------------------------------------------------


def test_validate_accepts_plain_string() -> None:
    assert _validate_original_query("  hello  ") == "hello"


def test_validate_rejects_empty_string() -> None:
    with pytest.raises(ToolError):
        _validate_original_query("   ")


def test_validate_rejects_oversized_text() -> None:
    with pytest.raises(ToolError):
        _validate_original_query("x" * (MAX_REFLECTION_QUERY_CHARS + 1))


def test_validate_accepts_multimodal_list() -> None:
    query = [{"type": "text", "text": "what is this"}, _IMAGE_PART]
    assert _validate_original_query(query) == query


def test_validate_accepts_image_only_turn() -> None:
    # An image-only turn (no text part) is a legitimate vision turn: the base64
    # blob must not count against MAX_REFLECTION_QUERY_CHARS, so validation passes.
    query = [_IMAGE_PART]
    assert _validate_original_query(query) == query


def test_validate_accepts_empty_text_plus_image_turn() -> None:
    query = [{"type": "text", "text": ""}, _IMAGE_PART]
    assert _validate_original_query(query) == query


def test_validate_rejects_oversized_multimodal_text_portion() -> None:
    query = [{"type": "text", "text": "x" * (MAX_REFLECTION_QUERY_CHARS + 1)}, _IMAGE_PART]
    with pytest.raises(ToolError):
        _validate_original_query(query)


def test_validate_rejects_too_many_parts() -> None:
    query = [{"type": "text", "text": "x"}] * (MAX_REFLECTION_QUERY_PARTS + 1)
    with pytest.raises(ToolError):
        _validate_original_query(query)


def test_validate_rejects_empty_list() -> None:
    with pytest.raises(ToolError):
        _validate_original_query([])


def test_validate_rejects_non_str_non_list() -> None:
    with pytest.raises(ToolError):
        _validate_original_query(42)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Judge config: dedicated cheap model + tight timeout, no caller override
# ---------------------------------------------------------------------------


async def test_judge_runs_on_dedicated_reflection_model() -> None:
    """The judge must use the configured reflection model, not whatever the
    caller passes — there is no override path into the reflection tool."""
    fake = _CapturingLLMService()
    with patch.object(reflection_module.ServiceRegistry, "get", return_value=fake):
        results = [
            result
            async for result in reflection(
                response="A concise answer.",
                original_query="What is the capital of France?",
                runtime=_runtime(),
            )
        ]

    assert len(results) == 1
    assert fake.captured["model"] == DEFAULT_REFLECTION_LLM_MODEL


async def test_judge_uses_tight_request_timeout() -> None:
    """The judge call must pass the dedicated short timeout so a slow judge
    cannot blank the UI for the full 300s request timeout."""
    fake = await _run_reflection("Plain text question.", model=DEFAULT_REFLECTION_LLM_MODEL)
    assert fake.captured["request_timeout"] == REFLECTION_JUDGE_REQUEST_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# Completion rubric: punts vs. genuinely missing required parameters
# ---------------------------------------------------------------------------


def _available_lookup_tool_history(*, tool_name: str, required_parameters: str) -> list[dict[str, str]]:
    return [
        {
            "role": "system",
            "content": (
                f'Available tool "{tool_name}" retrieves pipeline forecast data. '
                f"Required parameters: {required_parameters}."
            ),
        },
        {
            "role": "user",
            "content": "Check the enterprise pipeline forecast for this quarter and summarize the risk.",
        },
    ]


async def test_completion_rubric_rejects_offer_to_do_available_lookup() -> None:
    """A final answer that offers to do available work must be scored as a punt."""
    tool_name = RealTestDataFactory.create_unique_id("pipeline_forecast_lookup")
    fake = _DeterministicCompletionJudge(tool_name=tool_name)

    with patch.object(reflection_module.ServiceRegistry, "get", return_value=fake):
        results = [
            result
            async for result in reflection(
                response="Want me to check the pipeline forecast?",
                original_query="Check the enterprise pipeline forecast for this quarter and summarize the risk.",
                runtime=_runtime(
                    _available_lookup_tool_history(
                        tool_name=tool_name,
                        required_parameters="segment and quarter; both are already present in the request",
                    )
                ),
            )
        ]

    assert len(results) == 1
    assert results[0].adequate is False
    assert "punt" in results[0].critique.lower()
    assert tool_name in results[0].critique

    messages = fake.captured["messages"]
    evaluation_context = _last_text_message_content(messages, role="user")
    assert tool_name in evaluation_context
    assert _contains_terms(evaluation_context, ("want", "check", "pipeline", "forecast"))


async def test_completion_rubric_allows_clarifying_question_for_missing_required_parameter() -> None:
    """A clarifying question is adequate when a required tool parameter is truly missing."""
    tool_name = RealTestDataFactory.create_unique_id("pipeline_forecast_lookup")
    fake = _DeterministicCompletionJudge(tool_name=tool_name)

    with patch.object(reflection_module.ServiceRegistry, "get", return_value=fake):
        results = [
            result
            async for result in reflection(
                response="Which region should I check before I pull the pipeline forecast?",
                original_query="Check the pipeline forecast and summarize the risk.",
                runtime=_runtime(
                    _available_lookup_tool_history(
                        tool_name=tool_name,
                        required_parameters="region and quarter; the conversation contains no region",
                    )
                ),
            )
        ]

    assert len(results) == 1
    assert results[0].adequate is True
    assert results[0].critique == ""


def test_reflection_rubric_includes_completion_axis() -> None:
    assert "task completion" in REFLECTION_RUBRIC
    assert "concrete deliverable" in REFLECTION_RUBRIC
    assert "genuinely cannot be inferred" in REFLECTION_RUBRIC


def test_refinement_prompt_uses_directive_not_polite_request() -> None:
    rendered = REFINEMENT_PROMPT.format(critique="The draft stops before the deliverable.")

    assert "Review the critique and output an improved answer that resolves it." in rendered
    assert "Can you review" not in rendered
    assert "Critique: The draft stops before the deliverable." in rendered


# ---------------------------------------------------------------------------
# Verdict-missing: unparseable judge output approves-as-unverified
# ---------------------------------------------------------------------------


async def test_unparseable_judge_output_approves_as_unverified() -> None:
    """A judge that emits non-JSON yields a verdict-missing approval rather than
    failing the draft closed."""
    fake = _CapturingLLMService(content="not json at all")
    with patch.object(reflection_module.ServiceRegistry, "get", return_value=fake):
        results = [
            result
            async for result in reflection(
                response="A concise answer.",
                original_query="What is the capital of France?",
                runtime=_runtime(),
            )
        ]

    assert len(results) == 1
    assert results[0].adequate is True
    assert results[0].verdict_missing is True
    assert results[0].critique == ""
