import ast
from collections import Counter
import contextlib
from dataclasses import dataclass
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.billing import provider_usage_pricing
from framework.billing.errors import ModelPricingMissingError
from framework.llm.capacity import ProviderCapacity

_REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class _PaidExit:
    """One provider-spend boundary that must admit a dispatch attempt before its transport."""

    surface: str
    path: str
    boundary: str
    transport: str | tuple[str, ...]
    admission: str
    count: int = 1
    # The transport is a branch of another exit's dispatch and reuses that exit's admitted attempt.
    shares_admission: bool = False


# A new paid surface must make an explicit admission decision instead of
# silently widening a source-pattern allowlist.
_PAID_EXITS = (
    _PaidExit(
        "Chat Completions adapters (stream and nonstream)",
        "framework/llm/litellm_service.py",
        "create_chat_completion",
        ("chat_adapter.open_stream", "chat_adapter.complete"),
        "prepare_chat_attempt",
        count=2,
    ),
    _PaidExit(
        "Responses API (stream and non-stream)",
        "framework/llm/litellm_service.py",
        "create_response",
        "send_response",
        "prepare_response_attempt",
        count=2,
    ),
    _PaidExit(
        "Document and query embedding",
        "framework/knowledge/embedders/litellm_embedder.py",
        "_dispatch_embedding",
        "aembedding_with_exact_provider_receipt",
        "arm_provider_dispatch_accounting",
    ),
    _PaidExit(
        "Rerank",
        "framework/knowledge/rerankers/litellm_reranker.py",
        "rerank",
        "send_rerank",
        "arm_provider_dispatch_accounting",
    ),
    _PaidExit(
        "xAI TTS segment",
        "framework/services/xai_tts_service.py",
        "synthesize_xai_tts_segment",
        "client.post",
        "arm_provider_dispatch_accounting",
    ),
    _PaidExit(
        "Native provider batch submission",
        "framework/batch/processor.py",
        "process_provider_batch_submission",
        "submit_provider_batch",
        "_admit_provider_batch_attempt",
    ),
)

# Every raw paid transport call in these modules, keyed by its enclosing function
# path. Adding one anywhere else fails until it gets an admission boundary above.
_RAW_PAID_TRANSPORT_OWNERS = {
    ("framework/llm/litellm_service.py", "chat_adapter.open_stream"): Counter(
        {"create_chat_completion/_open_chat_stream": 1}
    ),
    ("framework/llm/litellm_service.py", "chat_adapter.complete"): Counter({"create_chat_completion": 1}),
    ("framework/llm/providers/litellm_transport.py", "litellm.acompletion"): Counter({"_dispatch": 1}),
    ("framework/llm/providers/litellm_transport.py", "send"): Counter({"send_response": 1}),
    ("framework/llm/providers/litellm_transport.py", "litellm.arerank"): Counter({"send_rerank": 1}),
    ("framework/llm/litellm_service.py", "dispatch_admission.arm_provider_dispatch_accounting"): Counter(
        {
            "create_response/prepare_response_attempt": 1,
            "create_chat_completion/prepare_chat_attempt": 1,
        }
    ),
    ("framework/llm/litellm_service.py", "send_response"): Counter(
        {"create_response/_open_responses_stream": 1, "create_response": 1}
    ),
    # Guardrail evaluation and the settings probe dispatch only through the Chat Completions exit above.
    ("framework/guardrails/model_probe.py", "litellm.acompletion"): Counter(),
    ("framework/guardrails/llm_evaluator.py", "litellm.acompletion"): Counter(),
    ("framework/guardrails/model_probe.py", "call_guardrail_model"): Counter({"probe_guardrail_model": 1}),
    ("framework/guardrails/llm_evaluator.py", "llm_service.create_chat_completion"): Counter(
        {"call_guardrail_model": 1}
    ),
    ("framework/knowledge/embedders/litellm_embedder.py", "litellm.aembedding"): Counter(),
    ("framework/llm/providers/embeddings.py", "litellm.aembedding"): Counter(
        {"aembedding_with_exact_provider_receipt": 3}
    ),
    ("framework/knowledge/embedders/litellm_embedder.py", "aembedding_with_exact_provider_receipt"): Counter(
        {"_dispatch_embedding": 1}
    ),
    ("framework/knowledge/rerankers/litellm_reranker.py", "send_rerank"): Counter({"rerank": 1}),
    ("framework/services/xai_tts_service.py", "client.post"): Counter(
        {"synthesize_xai_tts_segment/_dispatch_and_settle": 1}
    ),
    ("framework/batch/processor.py", "submit_provider_batch"): Counter({"process_provider_batch_submission": 1}),
    ("framework/batch/processor.py", "arm_provider_dispatch_accounting"): Counter({"_admit_provider_batch_attempt": 1}),
    ("framework/batch/provider_batches.py", "litellm.acreate_batch"): Counter({"_submit_litellm_batch": 1}),
}


def _qualified_call_name(call: ast.Call) -> str | None:
    parts: list[str] = []
    node: ast.expr = call.func
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _parsed(path: str) -> ast.Module:
    source_path = _REPOSITORY_ROOT / path
    return ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))


def _call_lines(path: str, function_name: str) -> list[tuple[str, int]]:
    functions = [
        node
        for node in ast.walk(_parsed(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name
    ]
    assert len(functions) == 1, f"paid exit boundary {path}:{function_name} must resolve exactly once"
    return sorted(
        (name, node.lineno)
        for node in ast.walk(functions[0])
        if isinstance(node, ast.Call) and (name := _qualified_call_name(node)) is not None
    )


def _call_owners(path: str, call_name: str) -> Counter[str]:
    owners: Counter[str] = Counter()

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.functions: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.functions.append(node.name)
            self.generic_visit(node)
            self.functions.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node: ast.Call) -> None:
            if _qualified_call_name(node) == call_name:
                owners["/".join(self.functions) or "<module>"] += 1
            self.generic_visit(node)

    Visitor().visit(_parsed(path))
    return owners


def test_every_paid_provider_exit_admits_a_dispatch_attempt_before_its_transport() -> None:
    """Fail when a paid transport can move ahead of the attempt that freezes its price and hold."""
    for exit_ in _PAID_EXITS:
        calls = _call_lines(exit_.path, exit_.boundary)
        transport_names = (exit_.transport,) if isinstance(exit_.transport, str) else exit_.transport
        transports = sorted(line for name, line in calls if name in transport_names)
        admissions = [line for name, line in calls if name == exit_.admission]
        assert len(transports) == exit_.count, f"{exit_.surface}: transport inventory changed"
        if exit_.shares_admission:
            assert all(any(admission < transport for admission in admissions) for transport in transports), (
                f"{exit_.surface} can reach its provider before its dispatch attempt is admitted"
            )
            continue
        assert len(admissions) == exit_.count, f"{exit_.surface}: needs one {exit_.admission} per transport"
        assert all(admission < transport for admission, transport in zip(admissions, transports, strict=True)), (
            f"{exit_.surface} can reach its provider before its dispatch attempt is admitted"
        )

    for (path, transport), expected in _RAW_PAID_TRANSPORT_OWNERS.items():
        assert _call_owners(path, transport) == expected, (
            f"Raw paid transport inventory changed for {path}:{transport}; give it an admission boundary"
        )


def _resolved_credentials():
    return SimpleNamespace(
        params={},
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        billing_scope_kind="platform",
        pricing_authorization="standard_list",
    )


@pytest.fixture(autouse=True)
def isolate_provider_dispatch_intent():
    with (
        patch(
            "framework.billing.dispatch_admission.arm_provider_dispatch_accounting",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_resolved_credentials()),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
    ):
        yield


def test_redacted_provider_exc_info_sanitizes_observability_exception_value():
    from framework.llm import litellm_service

    secret = "provider-test-secret"

    try:
        raise RuntimeError(f"provider rejected request api_key={secret} authorization: Bearer abcdefghijklmnop")
    except RuntimeError as exc:
        exc_info = litellm_service._redacted_provider_exc_info(exc)
        original_traceback = exc.__traceback__

    assert exc_info[0] is litellm_service.RedactedProviderDiagnosticError
    assert isinstance(exc_info[1], litellm_service.RedactedProviderDiagnosticError)
    assert exc_info[2] is original_traceback
    message = str(exc_info[1])
    assert "RuntimeError:" in message
    assert secret not in message
    assert "abcdefghijklmnop" not in message
    assert "api_key=[REDACTED]" in message
    assert "authorization: [REDACTED]" in message


def test_extract_cache_tokens_rejects_malformed_present_values():
    from framework.llm.usage_helpers import extract_cache_tokens

    with pytest.raises(ValueError, match="cached_tokens"):
        extract_cache_tokens(SimpleNamespace(prompt_tokens_details={"cached_tokens": 1.5}))
    with pytest.raises(ValueError, match="prompt_tokens_details"):
        extract_cache_tokens(SimpleNamespace(prompt_tokens_details=[]))


@pytest.mark.parametrize("field", ["reasoning_tokens", "thinking_tokens"])
def test_extract_reasoning_tokens_rejects_malformed_present_values(field):
    from framework.llm.usage_helpers import extract_reasoning_tokens

    with pytest.raises(ValueError, match=field):
        extract_reasoning_tokens(SimpleNamespace(completion_tokens_details={field: -1}))
    with pytest.raises(ValueError, match="completion_tokens_details"):
        extract_reasoning_tokens(SimpleNamespace(completion_tokens_details=[]))


async def test_create_chat_completion_blocks_unpriced_models_before_provider_call():
    from framework.billing.errors import ModelPricingMissingError
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/unpriced-model"
    svc.request_timeout = 60

    async def _identity(_tenant_id, model, **_kwargs):
        return SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))

    dispatches = []
    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new_callable=AsyncMock,
            side_effect=_identity,
        ),
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="openai/unpriced-model",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            _on_provider_dispatch=lambda: dispatches.append(None),
        )

    # Pricing must be rejected before any provider traffic — the budget mock
    # is exercised first, but the LiteLLM call itself never fires.
    acompletion.assert_not_awaited()
    assert dispatches == []


async def test_create_chat_completion_blocks_unpriced_service_tier_before_provider_call():
    from framework.billing.errors import ModelPricingMissingError
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "gemini/gemini-3.1-pro-preview"
    svc.request_timeout = 60

    async def _identity(_tenant_id, model, **_kwargs):
        return SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))

    with (
        patch("framework.llm.litellm_service.resolve_tenant_model", new_callable=AsyncMock, side_effect=_identity),
        patch(
            "framework.billing.provider_charge_plan.capture_provider_charge_plan",
            new=AsyncMock(side_effect=ModelPricingMissingError("gemini/gemini-3.1-pro-preview")),
        ) as capture_charge_plan,
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="gemini/gemini-3.1-pro-preview",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            service_tier="priority",
        )

    capture_charge_plan.assert_awaited_once()
    acompletion.assert_not_awaited()


async def test_create_response_blocks_unpriced_service_tier_before_provider_call():
    from framework.billing.errors import ModelPricingMissingError
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.5"
    svc.request_timeout = 60
    svc._provider_capacity = ProviderCapacity(1)

    async def _identity(_tenant_id, model, **_kwargs):
        return SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))

    with (
        patch("framework.llm.litellm_service.resolve_tenant_model", new_callable=AsyncMock, side_effect=_identity),
        patch(
            "framework.billing.provider_charge_plan.capture_provider_charge_plan",
            new=AsyncMock(side_effect=ModelPricingMissingError("openai/gpt-5.5")),
        ) as capture_charge_plan,
        patch("framework.llm.providers.litellm_transport.litellm.aresponses", new_callable=AsyncMock) as aresponses,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_response(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.5",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            service_tier="priority",
        )

    capture_charge_plan.assert_awaited_once()
    aresponses.assert_not_awaited()


async def test_non_stream_provider_failure_exits_tracing_span_with_redacted_exception():
    from framework.llm import litellm_service
    from framework.llm.litellm_service import LiteLLMService

    class FakeSpanContext:
        def __init__(self):
            self.exit_args = None

        def __enter__(self):
            return SimpleNamespace(set_tag=lambda *_args, **_kwargs: None)

        def __exit__(self, *args):
            self.exit_args = args
            return False

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4-mini"
    svc.request_timeout = 60
    svc._provider_capacity = ProviderCapacity(1)
    secret = "provider-test-secret"
    span_context = FakeSpanContext()
    dispatches = []

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(
                return_value=SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))
            ),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_resolved_credentials()),
        ),
        patch("framework.llm.litellm_service.admit_llm_request", new=AsyncMock()),
        patch("framework.llm.providers.litellm_transport.install_shared_http_client"),
        patch("framework.llm.providers.litellm_transport.install_shared_responses_client"),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.observability.llmobs.build_prompt_metadata", return_value={}),
        patch("framework.observability.llmobs.build_input_data", return_value=[]),
        patch("framework.observability.llmobs.annotation_context", return_value=contextlib.nullcontext()),
        patch("framework.observability.llmobs.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
        patch("framework.observability.llmobs.finish_llm_span"),
        patch("framework.observability.llmobs.annotate_llmobs_span"),
        patch("framework.observability.tracing.start_span", return_value=span_context),
        patch("framework.billing.usage_recording.record_provider_attempt_failure", new=AsyncMock()) as failed_attempt,
        patch(
            "framework.llm.providers.litellm_transport.litellm.acompletion",
            new=AsyncMock(side_effect=RuntimeError(f"provider failed api_key={secret}")),
        ),
        pytest.raises(RuntimeError),
    ):
        await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4-mini",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            _on_provider_dispatch=lambda: dispatches.append(None),
        )

    assert span_context.exit_args is not None
    exc_type, exc_value, _traceback = span_context.exit_args
    assert exc_type is litellm_service.RedactedProviderDiagnosticError
    assert isinstance(exc_value, litellm_service.RedactedProviderDiagnosticError)
    assert secret not in str(exc_value)
    assert "api_key=[REDACTED]" in str(exc_value)
    payload = failed_attempt.await_args.kwargs
    assert payload["provider_started"] is True
    assert payload["error_type"] == "RuntimeError"
    assert dispatches == [None]


@pytest.mark.parametrize("failure_stage", ["credentials", "budget"])
async def test_chat_preflight_failures_do_not_report_provider_dispatch(failure_stage):
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4-mini"
    svc.request_timeout = 60
    svc._provider_capacity = ProviderCapacity(1)
    dispatches = []
    credential_result = AsyncMock(return_value=_resolved_credentials())
    capacity_result = AsyncMock(return_value=None)
    if failure_stage == "credentials":
        credential_result.side_effect = RuntimeError("tenant key missing")
    else:
        capacity_result.side_effect = RuntimeError("tenant budget exceeded")

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(
                return_value=SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))
            ),
        ),
        patch("framework.llm.litellm_service._resolve_dispatch_credentials", new=credential_result),
        patch("framework.llm.litellm_service.admit_llm_request", new=capacity_result),
        patch("framework.llm.providers.litellm_transport.install_shared_http_client"),
        patch("framework.llm.providers.litellm_transport.install_shared_responses_client"),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.observability.llmobs.build_prompt_metadata", return_value={}),
        patch("framework.observability.llmobs.build_input_data", return_value=[]),
        patch("framework.observability.llmobs.annotation_context", return_value=contextlib.nullcontext()),
        patch("framework.observability.llmobs.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
        patch("framework.observability.llmobs.finish_llm_span"),
        patch("framework.observability.llmobs.annotate_llmobs_span"),
        patch("framework.observability.tracing.start_span", return_value=contextlib.nullcontext(MagicMock())),
        patch("framework.llm.providers.litellm_transport.litellm.acompletion", new=AsyncMock()) as completion,
        pytest.raises(RuntimeError, match="tenant (key missing|budget exceeded)"),
    ):
        await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4-mini",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            _on_provider_dispatch=lambda: dispatches.append(None),
        )

    completion.assert_not_awaited()
    assert dispatches == []


async def test_stream_open_requests_usage_and_unstarted_close_parks_uncertain_spend():
    from framework.llm.litellm_service import LiteLLMService

    class FakeStream:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            self.closed = True

    class FakeSpanContext:
        def __init__(self):
            self.exited = False

        def __enter__(self):
            return SimpleNamespace(set_tag=lambda *_args, **_kwargs: None)

        def __exit__(self, *_args):
            self.exited = True
            return False

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4-mini"
    svc.request_timeout = 60
    svc._provider_capacity = ProviderCapacity(1)
    raw_stream = FakeStream()
    span_context = FakeSpanContext()
    finish_span = MagicMock()

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(
                return_value=SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))
            ),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_resolved_credentials()),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch("framework.billing.usage_recording.record_provider_attempt_failure", new=AsyncMock()) as failed_attempt,
        patch("framework.llm.providers.litellm_transport.install_shared_http_client"),
        patch("framework.llm.providers.litellm_transport.install_shared_responses_client"),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.observability.llmobs.build_prompt_metadata", return_value={}),
        patch("framework.observability.llmobs.build_input_data", return_value=[]),
        patch("framework.observability.llmobs.annotation_context", return_value=contextlib.nullcontext()),
        patch("framework.observability.llmobs.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
        patch("framework.observability.llmobs.finish_llm_span", finish_span),
        patch("framework.observability.llmobs.annotate_llmobs_span"),
        patch("framework.observability.tracing.start_span", return_value=span_context),
        patch(
            "framework.llm.providers.litellm_transport.litellm.acompletion",
            new=AsyncMock(return_value=raw_stream),
        ) as completion,
    ):
        stream = await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4-mini",
            temperature=0.7,
            stream=True,
            tenant_id="tenant-a",
        )
        assert completion.await_args.kwargs["stream_options"] == {"include_usage": True}

        await stream.aclose()

    payload = failed_attempt.await_args.kwargs
    assert payload["error_type"] == "StreamNotConsumed"
    assert payload["provider_started"] is True
    assert raw_stream.closed is True
    assert span_context.exited is True
    finish_span.assert_called_once()


async def test_chat_stream_unstarted_close_finishes_spans_when_settlement_fails():
    from framework.llm.litellm_service import LiteLLMService

    class FakeStream:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            self.closed = True

    class FakeSpanContext:
        def __init__(self):
            self.exited = False

        def __enter__(self):
            return SimpleNamespace(set_tag=lambda *_args, **_kwargs: None)

        def __exit__(self, *_args):
            self.exited = True
            return False

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4-mini"
    svc.request_timeout = 60
    svc._provider_capacity = ProviderCapacity(1)
    raw_stream = FakeStream()
    span_context = FakeSpanContext()
    finish_span = MagicMock()

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(
                return_value=SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))
            ),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_resolved_credentials()),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.billing.usage_recording.record_provider_attempt_failure",
            new=AsyncMock(side_effect=RuntimeError("settlement failed")),
        ),
        patch("framework.llm.providers.litellm_transport.install_shared_http_client"),
        patch("framework.llm.providers.litellm_transport.install_shared_responses_client"),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.observability.llmobs.build_prompt_metadata", return_value={}),
        patch("framework.observability.llmobs.build_input_data", return_value=[]),
        patch("framework.observability.llmobs.annotation_context", return_value=contextlib.nullcontext()),
        patch("framework.observability.llmobs.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
        patch("framework.observability.llmobs.finish_llm_span", finish_span),
        patch("framework.observability.llmobs.annotate_llmobs_span"),
        patch("framework.observability.tracing.start_span", return_value=span_context),
        patch("framework.llm.litellm_service.logger.error") as log_error,
        patch("framework.llm.providers.litellm_transport.litellm.acompletion", new=AsyncMock(return_value=raw_stream)),
    ):
        stream = await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4-mini",
            temperature=0.7,
            stream=True,
            tenant_id="tenant-a",
        )

        await stream.aclose()

    assert raw_stream.closed is True
    assert span_context.exited is True
    finish_span.assert_called_once()
    assert any(call.kwargs.get("event") == "llm.stream_unstarted_close.failed" for call in log_error.call_args_list)


async def test_responses_stream_unstarted_close_parks_uncertain_spend_and_finishes_spans():
    from framework.llm.litellm_service import LiteLLMService

    class FakeStream:
        def __init__(self):
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            self.closed = True

    class FakeSpanContext:
        def __init__(self):
            self.exited = False

        def __enter__(self):
            return SimpleNamespace(set_tag=lambda *_args, **_kwargs: None)

        def __exit__(self, *_args):
            self.exited = True
            return False

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc._provider_capacity = ProviderCapacity(1)
    raw_stream = FakeStream()
    span_context = FakeSpanContext()
    finish_span = MagicMock()

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(
                return_value=SimpleNamespace(model="openai/gpt-5.4", policy=SimpleNamespace(mode="platform"))
            ),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=_resolved_credentials()),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch("framework.billing.usage_recording.record_provider_attempt_failure", new=AsyncMock()) as failed_attempt,
        patch("framework.llm.providers.litellm_transport.install_shared_http_client"),
        patch("framework.llm.providers.litellm_transport.install_shared_responses_client"),
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.observability.llmobs.build_prompt_metadata", return_value={}),
        patch("framework.observability.llmobs.build_input_data", return_value=[]),
        patch("framework.observability.llmobs.annotation_context", return_value=contextlib.nullcontext()),
        patch("framework.observability.llmobs.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
        patch("framework.observability.llmobs.finish_llm_span", finish_span),
        patch("framework.observability.llmobs.annotate_llmobs_span"),
        patch("framework.observability.tracing.start_span", return_value=span_context),
        patch("framework.llm.litellm_service.get_model_context_window", return_value=128_000),
        patch("framework.llm.providers.litellm_transport.litellm.aresponses", new=AsyncMock(return_value=raw_stream)),
    ):
        stream = await svc.create_response(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
            tenant_id="tenant-a",
            response_metadata={},
        )

        await stream.aclose()

    payload = failed_attempt.await_args.kwargs
    assert payload["error_type"] == "StreamNotConsumed"
    assert payload["provider_started"] is True
    assert raw_stream.closed is True
    assert span_context.exited is True
    finish_span.assert_called_once()


async def test_managed_stream_logs_unstarted_close_failure():
    from framework.llm import litellm_service

    class FakeStream:
        def __init__(self):
            self.closed = False

        async def aclose(self):
            self.closed = True

    def _on_unstarted_close():
        raise RuntimeError("settlement failed")

    raw_stream = FakeStream()
    managed_stream = litellm_service._ManagedStream(
        raw_stream,
        cleanup=None,
        on_unstarted_close=_on_unstarted_close,
    )

    with patch("framework.llm.litellm_service.logger.error") as log_error:
        await managed_stream.aclose()

    assert raw_stream.closed is True
    log_error.assert_called_once()
    assert log_error.call_args.kwargs["event"] == "llm.stream_unstarted_close.failed"


def test_cost_breakdown_rejects_missing_request_time_charge_plan():

    with pytest.raises(ModelPricingMissingError):
        provider_usage_pricing.cost_breakdown_for_exact_model(
            model_name="openai/gpt-4o-drifted",
            requested_model_name="openai/gpt-4o",
            input_tokens=10,
            output_tokens=5,
            cached_tokens=0,
            cache_write_tokens=0,
            service_tier=None,
        )


async def test_create_chat_completion_blocks_byo_remap_to_unpriced_model():
    """BYO tenant policy can rewrite the requested model. The pricing guard
    must check the *resolved* model so a remap to an unpriced target is
    rejected at preflight, not after the provider call already spent money."""
    from framework.billing.errors import ModelPricingMissingError
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o-mini"
    svc.request_timeout = 60

    async def _byo_remap(_tenant_id, _model, **_kwargs):
        # Tenant policy rewrites a priced request to an unpriced BYO target.
        return SimpleNamespace(model="custom/byo-unpriced", policy=SimpleNamespace(mode="platform"))

    with (
        patch("framework.llm.litellm_service.admit_llm_request", new_callable=AsyncMock),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new_callable=AsyncMock,
            side_effect=_byo_remap,
        ),
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-4o-mini",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    acompletion.assert_not_awaited()


async def test_create_chat_completion_checks_pricing_for_pre_resolved_model():
    """Pre-resolved model policy skips the DB lookup, not the pricing guard."""
    from framework.billing.errors import ModelPricingMissingError
    from framework.llm.litellm_service import LiteLLMService
    from framework.services.tenant_llm_service import ResolvedTenantModel, TenantModelPolicy

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "custom/byo-unpriced"
    svc.request_timeout = 60
    resolved_model = ResolvedTenantModel(
        model="custom/byo-unpriced",
        policy=TenantModelPolicy("byo", frozenset({"custom"}), frozenset({"custom/byo-unpriced"})),
    )

    with (
        patch("framework.llm.litellm_service.admit_llm_request", new_callable=AsyncMock),
        patch("framework.llm.litellm_service.resolve_tenant_model", new_callable=AsyncMock) as resolve_model,
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="custom/byo-unpriced",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            _resolved_model=resolved_model,
        )

    resolve_model.assert_not_awaited()
    acompletion.assert_not_awaited()


async def test_create_response_checks_pricing_for_pre_resolved_model():
    """Agent-level model pre-resolution must not bypass Responses pricing."""
    from framework.billing.errors import ModelPricingMissingError
    from framework.llm.litellm_service import LiteLLMService
    from framework.services.tenant_llm_service import ResolvedTenantModel, TenantModelPolicy

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "custom/byo-unpriced"
    svc.request_timeout = 60
    resolved_model = ResolvedTenantModel(
        model="custom/byo-unpriced",
        policy=TenantModelPolicy("byo", frozenset({"custom"}), frozenset({"custom/byo-unpriced"})),
    )

    with (
        patch("framework.llm.litellm_service.resolve_tenant_model", new_callable=AsyncMock) as resolve_model,
        patch("framework.llm.providers.litellm_transport.litellm.aresponses", new_callable=AsyncMock) as aresponses,
        patch("litellm.acompletion", new_callable=AsyncMock) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_response(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model="custom/byo-unpriced",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
            _resolved_model=resolved_model,
        )

    resolve_model.assert_not_awaited()
    aresponses.assert_not_awaited()
    acompletion.assert_not_awaited()


async def test_create_chat_completion_blocks_tenant_allowed_unpriced_bedrock_model():
    from framework.billing.errors import ModelPricingMissingError
    from framework.llm.litellm_service import LiteLLMService
    from framework.services.tenant_llm_service import TenantModelPolicy

    model = "bedrock/amazon.nova-pro-v1:0"
    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = model
    svc.request_timeout = 60

    policy = TenantModelPolicy("byo", frozenset({"bedrock"}), frozenset({model}))

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model=model, policy=policy)),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    params={"aws_region_name": "us-east-1"},
                    billing_scope_id="billing-scope-test",
                    credential_version_id="credential-version-test",
                    billing_scope_kind="byo",
                    pricing_authorization="scope_bound",
                )
            ),
        ),
        patch("framework.llm.providers.litellm_transport.litellm.acompletion", new=AsyncMock()) as acompletion,
        pytest.raises(ModelPricingMissingError),
    ):
        await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model=model,
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    acompletion.assert_not_awaited()


async def test_create_chat_completion_rejects_missing_bedrock_region_before_network():
    from framework.llm.litellm_service import LiteLLMService, LLMUsageAccountingError
    from framework.services.tenant_llm_service import TenantModelPolicy

    model = "bedrock/anthropic.claude-sonnet-5-5"
    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = model
    svc.request_timeout = 60
    policy = TenantModelPolicy("platform", frozenset({"bedrock"}), frozenset({model}))
    capture_plan = AsyncMock()

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model=model, policy=policy)),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    params={},
                    billing_scope_id="billing-scope-test",
                    credential_version_id="credential-version-test",
                    billing_scope_kind="platform",
                    pricing_authorization="standard_list",
                )
            ),
        ),
        patch("framework.billing.provider_charge_plan.capture_provider_charge_plan", new=capture_plan),
        patch("framework.llm.providers.litellm_transport.litellm.acompletion", new=AsyncMock()) as acompletion,
        pytest.raises(LLMUsageAccountingError, match="source_region"),
    ):
        await svc.create_chat_completion(
            max_tokens=16384,
            messages=[{"role": "user", "content": "hello"}],
            model=model,
            temperature=0.7,
            stream=False,
            tenant_id="tenant-a",
        )

    capture_plan.assert_not_awaited()
    acompletion.assert_not_awaited()


@pytest.mark.parametrize("exact_charge", [None, "0.125"])
async def test_create_batch_completion_requires_exact_charge_and_preserves_mapping_usage(exact_charge):
    """A provider response without an exact execution charge must fail closed."""
    from decimal import Decimal

    from framework.llm.litellm_service import _LAST_EXECUTION_COST_USD, LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"

    drifted_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        model="gpt-4o-2024-08-06",  # versioned variant the local pricing table doesn't know
    )

    async def _create_chat_completion(**_kwargs):
        if exact_charge is not None:
            _LAST_EXECUTION_COST_USD.set(Decimal(exact_charge))
        return drifted_response

    with patch.object(svc, "create_chat_completion", side_effect=_create_chat_completion):
        results = await svc.create_batch_completion(
            message_sets=[[{"role": "user", "content": "hi"}]],
            model="openai/gpt-4o",
            temperature=0.7,
        )

    if exact_charge is not None:
        assert results == [
            {
                "success": True,
                "content": "ok",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "cost": Decimal(exact_charge),
                "model": "gpt-4o-2024-08-06",
                "error": None,
            }
        ]
        return
    assert results == [
        {
            "success": False,
            "content": None,
            "usage": None,
            "cost": None,
            "model": "openai/gpt-4o",
            "error": "Successful batch item omitted its exact execution charge",
        }
    ]


@pytest.mark.parametrize("max_concurrent", [0, -1, False, 1.5])
async def test_batch_rejects_invalid_concurrency_without_waiting_or_dispatching(max_concurrent, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from framework.llm.litellm_service import LiteLLMService

    service = LiteLLMService()
    dispatch = AsyncMock(side_effect=AssertionError("Invalid batch cannot reach provider work"))
    monkeypatch.setattr(service, "create_chat_completion", dispatch)
    with pytest.raises(ValueError, match="positive integer"):
        await asyncio.wait_for(
            service.create_batch_completion(
                message_sets=[[{"role": "user", "content": "local concurrency probe"}]],
                model="openai/gpt-5.4",
                max_concurrent=max_concurrent,
            ),
            timeout=0.1,
        )
    dispatch.assert_not_called()


@pytest.mark.parametrize("keys", [["a", "a"], ["valid", " padded "], ["valid", ""]])
async def test_batch_rejects_invalid_item_identity_before_any_paid_work(keys):
    from framework.llm.litellm_service import LiteLLMService

    service = LiteLLMService()
    with (
        patch.object(service, "create_chat_completion", new_callable=AsyncMock) as dispatch,
        pytest.raises(ValueError, match="usage_event_key"),
    ):
        await service.create_batch_completion(
            [[{"role": "user", "content": "first"}], [{"role": "user", "content": "second"}]],
            model="openai/gpt-5.4",
            usage_event_keys=keys,
        )
    dispatch.assert_not_awaited()


async def test_cancelled_fanout_item_preserves_cancellation_after_siblings_settle(monkeypatch):
    import asyncio

    from framework.llm.litellm_service import LiteLLMService

    service = LiteLLMService()
    settled = []

    async def complete(*, messages, **kwargs):
        if messages[0]["content"] == "cancel":
            raise asyncio.CancelledError()
        await asyncio.sleep(0)
        settled.append("completed")
        return {"content": "completed sibling", "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    monkeypatch.setattr(service, "create_chat_completion", complete)
    with pytest.raises(asyncio.CancelledError):
        await service.create_batch_completion(
            message_sets=[[{"role": "user", "content": value}] for value in ["cancel", "complete"]],
            model="openai/gpt-5.4",
            max_concurrent=2,
        )
    assert settled == ["completed"]


async def test_create_batch_completion_forwards_usage_event_keys_to_chat_calls():
    from decimal import Decimal

    from framework.llm.litellm_service import _LAST_EXECUTION_COST_USD, LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    calls = []

    async def _create_chat_completion(**kwargs):
        calls.append(kwargs)
        _LAST_EXECUTION_COST_USD.set(Decimal("0"))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0, total_tokens=0),
            model="openai/gpt-4o",
        )

    with patch.object(svc, "create_chat_completion", side_effect=_create_chat_completion):
        results = await svc.create_batch_completion(
            message_sets=[[{"role": "user", "content": "a"}], [{"role": "user", "content": "b"}]],
            model="openai/gpt-4o",
            temperature=0.7,
            usage_event_keys=["usage-a", "usage-b"],
        )

    assert [result["success"] for result in results] == [True, True]
    assert [call["usage_event_key"] for call in calls] == ["usage-a", "usage-b"]


async def test_stream_usage_diagnostic_includes_prompt_cache_tokens(stream_pricing_stub):
    from framework.llm import litellm_service
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    response_metadata = {
        "_provider_response_metadata": {},
        "_usage": {
            "input_tokens": 1000,
            "output_tokens": 25,
            "cache_read_tokens": 750,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 3,
        },
    }

    with (
        patch("framework.billing.usage_recording.record_llm_usage_event", new=AsyncMock()),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        await svc._record_stream_usage_accounting(
            response_metadata=response_metadata,
            last_chunk_usage=None,
            messages=[],
            collected_content=["ok"],
            collected_reasoning=[],
            tool_call_slots={},
            model="openai/gpt-5.4",
            observed_model="openai/gpt-5.4",
            context=None,
            reasoning_fields={"reasoning_mode": "effort", "reasoning_effort": "low", "reasoning_budget_tokens": None},
            requested_service_tier=None,
            provider_reported_service_tier=None,
            llmobs_operation="responses_api",
            tenant_id="tenant-a",
            completed=True,
            stream_error_type=None,
            stream_start=time.perf_counter(),
            first_token_time=None,
        )

    spans = response_metadata[litellm_service._TRACE_DIAGNOSTICS_KEY]["stream_model_response"]["spans"]
    usage_span = next(span for span in spans if span["name"] == "usage_cost_accounting")
    assert usage_span["result"]["input_tokens"] == 1000
    assert usage_span["result"]["cache_read_tokens"] == 750
    assert usage_span["result"]["cache_creation_tokens"] == 0
    assert usage_span["result"]["cache_hit_ratio"] == 0.75
    assert usage_span["result"]["reasoning_tokens"] == 3


async def test_create_batch_completion_redacts_provider_error_details():
    from framework.llm.litellm_service import LiteLLMService

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-4o"
    secret = "provider-test-secret"

    async def _create_chat_completion(**_kwargs):
        raise RuntimeError(f"provider rejected request api_key={secret} authorization: Bearer abcdefghijklmnop")

    with patch.object(svc, "create_chat_completion", side_effect=_create_chat_completion):
        results = await svc.create_batch_completion(
            message_sets=[[{"role": "user", "content": "hi"}]],
            model="openai/gpt-4o",
            temperature=0.7,
        )

    assert len(results) == 1
    error = results[0]["error"]
    assert results[0]["success"] is False
    assert secret not in error
    assert "abcdefghijklmnop" not in error
    assert "api_key=[REDACTED]" in error


def test_join_completion_text_counts_tool_call_name_once_and_arguments():
    """The token-count fallback reads the assigned slot name (counted once even
    when a bridge resent it per delta) plus the streamed argument fragments."""
    from framework.llm import litellm_service

    slots = {
        0: {
            "id": "call_1",
            "type": "function",
            # Name was resent on every delta; the accounting slot assigns it, so
            # ``function.name`` holds it exactly once (not ``search_websearch_web``).
            "function": {"name": "search_web", "arguments": ""},
            "_argument_parts": ['{"q":', '"hi"}'],
        }
    }

    text = litellm_service._join_completion_text(["answer "], ["reasoning"], slots)

    assert text == 'answer reasoningsearch_web{"q":"hi"}'
    assert text.count("search_web") == 1


@pytest.fixture(autouse=True)
def _isolate_accounting_admission_for_provider_protocol(monkeypatch):
    monkeypatch.setattr(
        "framework.billing.usage_recording.require_provider_execution_accounting", lambda **_kwargs: None
    )


pytestmark = pytest.mark.usefixtures("litellm_chat_transport")
