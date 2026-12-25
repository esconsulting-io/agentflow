from __future__ import annotations

from typing import Any

import pytest

from agentflow_core.llm.batch_service import BatchLLMService


class _RecordingLLMService:
    def __init__(self, responses: list[dict[str, Any]] | None = None) -> None:
        self.responses = responses or []
        self.calls: list[dict[str, Any]] = []

    async def create_batch_completion(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(kwargs)
        return self.responses


async def test_process_batch_does_not_bill_placeholder_prompts_for_build_failures():
    llm_service = _RecordingLLMService(
        responses=[
            {"success": True, "content": "result-a"},
            {"success": True, "content": "result-c"},
        ]
    )
    service = BatchLLMService(llm_service)
    trusted_context = object()

    def build_messages(item: str) -> list[dict[str, str]]:
        if item == "bad":
            raise ValueError("cannot build")
        return [{"role": "user", "content": item}]

    results = await service.process_batch(
        items=["a", "bad", "c"],
        build_messages=build_messages,
        model="openai/gpt-5.4",
        usage_event_keys=["usage_a", "usage_bad", "usage_c"],
        context=trusted_context,
    )

    assert len(llm_service.calls) == 1
    assert llm_service.calls[0]["message_sets"] == [
        [{"role": "user", "content": "a"}],
        [{"role": "user", "content": "c"}],
    ]
    assert llm_service.calls[0]["usage_event_keys"] == ["usage_a", "usage_c"]
    assert llm_service.calls[0]["context"] is trusted_context
    assert results == [
        {"success": True, "result": "result-a", "error": None},
        {"success": False, "result": None, "error": "build_messages failed: cannot build"},
        {"success": True, "result": "result-c", "error": None},
    ]


async def test_process_batch_requires_usage_event_key_alignment():
    service = BatchLLMService(_RecordingLLMService())

    with pytest.raises(ValueError, match="usage_event_keys length"):
        await service.process_batch(
            items=["a", "b"],
            build_messages=lambda item: [{"role": "user", "content": item}],
            model="openai/gpt-5.4",
            usage_event_keys=["usage_a"],
        )


async def test_process_batch_returns_build_failures_without_provider_call_when_all_builds_fail(caplog):
    llm_service = _RecordingLLMService()
    service = BatchLLMService(llm_service)

    def build_messages(_item: str) -> list[dict[str, str]]:
        raise ValueError("missing prompt: api_key=private-builder-key")

    results = await service.process_batch(
        items=["a", "b"],
        build_messages=build_messages,
        model="openai/gpt-5.4",
    )

    assert llm_service.calls == []
    assert "private-builder-key" not in caplog.text
    assert results == [
        {"success": False, "result": None, "error": "build_messages failed: missing prompt: api_key=[REDACTED]"},
        {"success": False, "result": None, "error": "build_messages failed: missing prompt: api_key=[REDACTED]"},
    ]


async def test_process_batch_fails_on_provider_result_count_mismatch(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    llm_service = _RecordingLLMService(responses=[{"success": True, "content": "result-a"}])
    service = BatchLLMService(llm_service)
    metrics: list[tuple[str, list[str]]] = []

    def build_messages(item: str) -> list[dict[str, str]]:
        return [{"role": "user", "content": item}]

    def _record_metric(name: str, *, tags: list[str]) -> None:
        metrics.append((name, tags))

    monkeypatch.setattr("agentflow_core.observability.metrics.safe_increment", _record_metric)

    with pytest.raises(RuntimeError, match="LLM batch returned 1 result\\(s\\) for 2 submitted item\\(s\\)"):
        await service.process_batch(
            items=["a", "b"],
            build_messages=build_messages,
            model="openai/gpt-5.4",
        )

    mismatches = [
        record.data for record in caplog.records if getattr(record, "event", None) == "llm.batch.result_count_mismatch"
    ]
    assert mismatches == [
        {
            "expected": 2,
            "actual": 1,
            "model": "openai/gpt-5.4",
        }
    ]
    assert metrics == [("llm_batch_result_count_mismatch", ["model:openai/gpt-5.4"])]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('```json\n{"answer": "yes"}\n```', {"answer": "yes"}),
        ('```json\n{"answer": "yes"}\n```\nextra prose', {"answer": "yes"}),
        ('{"answer": "yes"}', {"answer": "yes"}),
    ],
)
async def test_process_batch_response_format_parses_supported_json_fence_shapes(
    content: str,
    expected: dict[str, str],
) -> None:
    llm_service = _RecordingLLMService(responses=[{"success": True, "content": content}])
    service = BatchLLMService(llm_service)

    results = await service.process_batch(
        items=["a"],
        build_messages=lambda item: [{"role": "user", "content": item}],
        model="openai/gpt-5.4",
        response_format={"type": "json_object"},
    )

    assert results == [{"success": True, "result": expected, "error": None}]


@pytest.mark.parametrize(
    "content",
    [
        'prefix ```json\n{"answer": "yes"}\n``` suffix',
        "not json at all",
    ],
)
async def test_process_batch_response_format_rejects_unsupported_json_fence_shapes(content: str) -> None:
    llm_service = _RecordingLLMService(responses=[{"success": True, "content": content}])
    service = BatchLLMService(llm_service)

    results = await service.process_batch(
        items=["a"],
        build_messages=lambda item: [{"role": "user", "content": item}],
        model="openai/gpt-5.4",
        response_format={"type": "json_object"},
    )

    assert results[0]["success"] is False
    assert results[0]["result"] is None
    assert str(results[0]["error"]).startswith("Invalid JSON response:")
