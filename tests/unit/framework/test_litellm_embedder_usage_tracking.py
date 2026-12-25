import asyncio
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agentflow_core.context.tool_context import clear_context, set_auth_principal, set_tenant_context
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.tenant_scope import current_tenant_id
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


@pytest.fixture(autouse=True)
def _clear_context():
    clear_context()
    set_auth_principal(
        authenticated_principal_fixture(user_id=canonical_test_user_id("auth0|alice"), tenant_name="usage-tenant")
    )
    yield
    clear_context()


@pytest.fixture(autouse=True)
def _allow_configured_tenant_embedding_model():
    """Replace tenant eligibility I/O while preserving the configured model selection."""

    with patch(
        "agentflow_core.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
        new_callable=AsyncMock,
        return_value=None,
    ):
        yield


@pytest.fixture(autouse=True)
def _patch_provider_dispatch_attempt():
    with patch(
        "agentflow_core.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
        new_callable=AsyncMock,
        return_value=None,
    ):
        yield


@pytest.fixture(autouse=True)
def _patch_provider_billing_identity():
    credentials = ResolvedLiteLLMCredentials(
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        billing_scope_kind="platform",
    )
    charge_plan = SimpleNamespace(
        installation_id="installation-test",
        billing_scope_id=credentials.billing_scope_id,
        credential_version_id=credentials.credential_version_id,
        provider="openai",
        operation="embedding",
        rate_card_id=None,
        rate_card=None,
    )
    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
            new_callable=AsyncMock,
            return_value=credentials,
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.capture_provider_charge_plan",
            new_callable=AsyncMock,
            return_value=charge_plan,
        ),
    ):
        yield


async def test_embed_documents_records_embedding_spend_and_usage_event():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )
    dispatch_attempt = SimpleNamespace()
    arm_dispatch = AsyncMock(return_value=dispatch_attempt)

    async def provider_call(**_kwargs):
        arm_dispatch.assert_awaited_once()
        return response

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
            arm_dispatch,
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
            side_effect=provider_call,
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock
        ) as usage_event,
    ):
        result = await embedder.embed_documents(["hello"])

    assert result == [[0.1, 0.2, 0.3]]
    usage_event.assert_awaited_once()
    payload = usage_event.await_args.kwargs
    assert payload["tenant_id"] == "usage-tenant"
    assert payload["model"] == "openai/text-embedding-3-small"
    assert payload["metadata"]["operation"] == "embedding"
    assert payload["metadata"]["embedding_input_count"] == 1
    assert payload["response"] is response
    assert payload["provider_dispatch_attempt"] is dispatch_attempt
    assert payload["charge_plan"].billing_scope_id == "billing-scope-test"


async def test_embed_documents_sends_its_own_model_after_the_tenant_policy_check():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-large", dimensions=1536)
    response = SimpleNamespace(
        model="text-embedding-3-large-2026-08-01",
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.validate_tenant_embedding_model",
            new_callable=AsyncMock,
            return_value=None,
        ) as validate_model,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
            return_value=response,
        ) as embedding_call,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new_callable=AsyncMock,
        ) as usage_event,
    ):
        await embedder.embed_documents(["hello"])

    validate_model.assert_awaited_once_with("usage-tenant", "openai/text-embedding-3-large")
    assert embedding_call.await_args.kwargs["model"] == "openai/text-embedding-3-large"
    assert embedding_call.await_args.kwargs["dimensions"] == 1536
    payload = usage_event.await_args.kwargs
    assert payload["model"] == "openai/text-embedding-3-large"
    assert payload["requested_model_name"] == "openai/text-embedding-3-large"
    assert payload["resolved_model_name"] == "openai/text-embedding-3-large"


async def test_embedding_failure_preserves_requested_and_resolved_model_identity():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    record_usage = AsyncMock(return_value=True)
    charge_plan = SimpleNamespace(provider="openai")

    with patch(
        "agentflow_core.knowledge.embedders.litellm_embedder.record_llm_usage_event",
        record_usage,
    ):
        await LiteLLMEmbedder(model="openai/embedding-latest")._record_embedding_usage(
            tenant_id="usage-tenant",
            requested_model="openai/embedding-latest",
            resolved_model="openai/text-embedding-3-small",
            response=None,
            input_count=1,
            input_type=None,
            duration_ms=12,
            success=False,
            error_type="AuthenticationError",
            charge_plan=charge_plan,
        )

    payload = record_usage.await_args.kwargs
    assert payload["model"] == "openai/text-embedding-3-small"
    assert payload["requested_model_name"] == "openai/embedding-latest"
    assert payload["resolved_model_name"] == "openai/text-embedding-3-small"
    assert payload["served_model_name"] == "openai/text-embedding-3-small"
    assert payload["billing_provider"] == "openai"


async def test_embed_documents_omits_dimensions_for_ada_embedding_model():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-ada-002", dimensions=1536)
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
            return_value=response,
        ) as embedding_call,
        patch("agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock),
    ):
        await embedder.embed_documents(["hello"])

    assert embedding_call.await_args.kwargs["model"] == "openai/text-embedding-ada-002"
    assert "dimensions" not in embedding_call.await_args.kwargs


async def test_embed_documents_ignores_split_tool_context_user_id():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    set_tenant_context("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
            return_value=response,
        ),
        patch("agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock),
    ):
        await embedder.embed_documents(["hello"])


async def test_embed_documents_empty_input_skips_budget_and_provider_call():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ) as budget,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
        ) as aembedding,
    ):
        result = await embedder.embed_documents([])

    assert result == []
    budget.assert_not_awaited()
    aembedding.assert_not_awaited()


async def test_embed_documents_uses_one_rpm_admission_per_logical_request():
    """A request split across provider batches consumes one RPM slot and records usage per batch."""
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    async def _fake_aembedding(**kwargs):
        return SimpleNamespace(
            data=[{"embedding": [float(index)]} for index, _ in enumerate(kwargs["input"])],
            usage=SimpleNamespace(prompt_tokens=0, total_tokens=0),
        )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ) as budget,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
            side_effect=_fake_aembedding,
        ) as aembedding,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock
        ) as usage_event,
    ):
        result = await embedder.embed_documents(["one", "two", "three", "four", "five"], batch_size=2)

    # Sanity: the call really did split across multiple provider batches.
    assert aembedding.await_count == 3
    assert result == [[0.0], [1.0], [0.0], [1.0], [0.0]]
    budget.assert_awaited_once_with("usage-tenant")
    assert usage_event.await_count == 3


async def test_embed_documents_waits_for_every_started_batch_before_raising_first_failure():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    second_started = asyncio.Event()
    second_finished = False

    async def _provider(**kwargs):
        nonlocal second_finished
        if kwargs["input"] == ["first"]:
            await second_started.wait()
            raise TimeoutError("first batch timed out")
        second_started.set()
        await asyncio.sleep(0.01)
        second_finished = True
        return SimpleNamespace(
            data=[{"embedding": [2.0]}],
            usage=SimpleNamespace(prompt_tokens=1, total_tokens=1),
        )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new=AsyncMock(side_effect=_provider),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(return_value=True),
        ),
        pytest.raises(RuntimeError, match="Failed to generate embeddings"),
    ):
        await embedder.embed_documents(["first", "second"], batch_size=1)

    assert second_finished is True


async def test_embed_documents_stops_admitting_queued_batches_after_first_failure():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    started: list[str] = []

    async def _provider(**kwargs):
        value = kwargs["input"][0]
        started.append(value)
        if value == "0":
            while len(started) < 5:
                await asyncio.sleep(0)
            raise TimeoutError("first batch timed out")
        await asyncio.sleep(0.01)
        return SimpleNamespace(
            data=[{"embedding": [float(value)]}],
            usage=SimpleNamespace(prompt_tokens=1, total_tokens=1),
        )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new=AsyncMock(side_effect=_provider),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(return_value=True),
        ),
        pytest.raises(RuntimeError, match="Failed to generate embeddings"),
    ):
        await embedder.embed_documents([str(index) for index in range(7)], batch_size=1)

    assert set(started) == {"0", "1", "2", "3", "4"}


async def test_embed_query_cancellation_durably_parks_uncertain_provider_attempt():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    provider_started = asyncio.Event()
    never_complete = asyncio.Event()
    settlement = AsyncMock(return_value=True)
    provider_kwargs: dict[str, object] = {}

    async def _provider(**kwargs):
        provider_kwargs.update(kwargs)
        provider_started.set()
        await never_complete.wait()

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new=AsyncMock(side_effect=_provider),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=settlement,
        ),
    ):
        task = asyncio.create_task(embedder.embed_query("cancel me"))
        await provider_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    payload = settlement.await_args.kwargs
    assert payload["error_type"] == "CancelledError"
    assert provider_kwargs["extra_headers"]["X-Client-Request-Id"].startswith("agentflow-")


async def test_embed_query_cancellation_after_provider_success_waits_for_exact_accounting():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    accounting_started = asyncio.Event()
    finish_accounting = asyncio.Event()
    accounting_finished = False

    async def _record(**_kwargs):
        nonlocal accounting_finished
        accounting_started.set()
        await finish_accounting.wait()
        accounting_finished = True

    response = SimpleNamespace(
        data=[{"embedding": [0.1]}],
        usage=SimpleNamespace(prompt_tokens=1, total_tokens=1),
    )
    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new=AsyncMock(return_value=response),
        ),
        patch("agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new=_record),
    ):
        task = asyncio.create_task(embedder.embed_query("cancel after response"))
        await accounting_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        finish_accounting.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert accounting_finished is True


async def test_embed_documents_cancellation_settles_active_batches_and_never_starts_queued_batches():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    started: list[str] = []
    all_active_started = asyncio.Event()
    never_complete = asyncio.Event()

    async def _provider(**kwargs):
        started.append(kwargs["input"][0])
        if len(started) == 5:
            all_active_started.set()
        await never_complete.wait()

    settlement = AsyncMock(return_value=True)
    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new=AsyncMock(side_effect=_provider),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=settlement,
        ),
    ):
        task = asyncio.create_task(embedder.embed_documents([str(index) for index in range(7)], batch_size=1))
        await all_active_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert set(started) == {"0", "1", "2", "3", "4"}
    assert settlement.await_count == 5
    assert all(call.kwargs["error_type"] == "CancelledError" for call in settlement.await_args_list)


async def test_uncertain_embedding_settlement_failure_is_fail_closed():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from agentflow_core.llm.litellm_service import LLMUsageAccountingError

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(side_effect=ValueError("outbox unavailable")),
        ),
        pytest.raises(LLMUsageAccountingError, match="could not be durably recorded"),
    ):
        await LiteLLMEmbedder()._safe_record_embedding_usage(
            tenant_id="usage-tenant",
            resolved_model="openai/text-embedding-3-small",
            response=None,
            input_count=1,
            input_type=None,
            duration_ms=12,
            success=False,
            error_type="TimeoutError",
            provider_outcome_uncertain=True,
        )


async def test_embed_query_blocks_unpriced_model_before_provider_dispatch():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from agentflow_core.llm.billing.errors import ModelPricingMissingError

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="custom/unpriced-embedder")

    dispatches = []
    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ) as budget,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_llm_usage_event",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
        ) as aembedding,
        pytest.raises(ModelPricingMissingError),
    ):
        await embedder.embed_query("hello", on_provider_dispatch=lambda: dispatches.append(None))

    budget.assert_awaited_once_with("usage-tenant")
    aembedding.assert_not_awaited()
    assert dispatches == []


async def test_embedding_usage_recorder_rejects_positive_usage_without_captured_charge_plan():
    from agentflow_core.llm.billing.errors import LLMUsageAccountingError
    from agentflow_core.llm.billing.provider_usage_recording import record_raw_embedding_usage

    response = SimpleNamespace(usage={"prompt_tokens": 25})

    with (
        patch(
            "agentflow_core.llm.billing.usage_recording.record_llm_usage_event", new_callable=AsyncMock
        ) as usage_event,
        pytest.raises(LLMUsageAccountingError, match="captured provider charge plan"),
    ):
        await record_raw_embedding_usage(
            tenant_id="usage-tenant",
            context=None,
            model="custom/unpriced-embedder",
            response=response,
            duration_ms=12,
        )

    usage_event.assert_not_awaited()


async def test_embed_query_cache_hit_does_not_record_duplicate_provider_spend():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=10, total_tokens=10),
    )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ) as budget,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
            return_value=response,
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock
        ) as usage_event,
    ):
        await embedder.embed_query("hello")
        await embedder.embed_query("hello")

    usage_event.assert_awaited_once()
    budget.assert_awaited_once_with("usage-tenant")


async def test_query_credential_resolution_failure_does_not_admit_or_record_provider_spend():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    dispatches = []
    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ) as budget,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
            new_callable=AsyncMock,
            side_effect=RuntimeError("tenant key missing"),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
        ) as aembedding,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_llm_usage_event", new_callable=AsyncMock
        ) as usage_event,
        pytest.raises(RuntimeError, match="tenant key missing"),
    ):
        await embedder.embed_query("hello", on_provider_dispatch=lambda: dispatches.append(None))

    budget.assert_not_awaited()
    aembedding.assert_not_awaited()
    usage_event.assert_not_awaited()
    assert dispatches == []


async def test_embed_query_budget_rejection_does_not_report_provider_dispatch():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    dispatches = []

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(side_effect=RuntimeError("tenant budget exceeded")),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
        ) as aembedding,
        pytest.raises(RuntimeError, match="tenant budget exceeded"),
    ):
        await embedder.embed_query("hello", on_provider_dispatch=lambda: dispatches.append(None))

    aembedding.assert_not_awaited()
    assert dispatches == []


async def test_embed_documents_fails_closed_when_successful_usage_cannot_be_recorded():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from agentflow_core.llm.litellm_service import LLMUsageAccountingError

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=10, total_tokens=10),
    )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
            return_value=response,
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(side_effect=RuntimeError("outbox unavailable")),
        ) as usage_event,
        pytest.raises(LLMUsageAccountingError, match="durably recorded"),
    ):
        await embedder.embed_documents(["hello"])

    usage_event.assert_awaited_once()


async def test_embed_query_fails_closed_when_successful_usage_cannot_be_recorded():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from agentflow_core.llm.litellm_service import LLMUsageAccountingError

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.4, 0.5, 0.6]}],
        usage=SimpleNamespace(prompt_tokens=8, total_tokens=8),
    )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new_callable=AsyncMock,
            return_value=response,
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(side_effect=RuntimeError("outbox unavailable")),
        ) as usage_event,
        pytest.raises(LLMUsageAccountingError, match="durably recorded"),
    ):
        await embedder.embed_query("hello")

    usage_event.assert_awaited_once()


async def test_uncertain_embedding_failure_does_not_manufacture_spend():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-large")
    arm_dispatch = AsyncMock(return_value=None)
    dispatches = []

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
            arm_dispatch,
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new=AsyncMock(side_effect=TimeoutError("provider timed out")),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(return_value=True),
        ) as settlement,
        pytest.raises(RuntimeError, match="Failed to embed query"),
    ):
        await embedder.embed_query("hello", on_provider_dispatch=lambda: dispatches.append(None))

    payload = settlement.await_args.kwargs
    assert payload["operation"] == "embedding"
    assert payload["billing_provider"] == "openai"
    assert payload["requested_model_name"] == "openai/text-embedding-3-large"
    assert payload["resolved_model_name"] == "openai/text-embedding-3-large"
    assert payload["served_model_name"] == "openai/text-embedding-3-large"
    assert "total_cost_usd" not in payload
    assert "input_tokens" not in payload
    dispatch_evidence = arm_dispatch.await_args.kwargs
    assert dispatch_evidence["requested_model_name"] == "openai/text-embedding-3-large"
    assert dispatch_evidence["resolved_model_name"] == "openai/text-embedding-3-large"
    assert dispatches == [None]


async def test_receipt_settled_document_embeddings_preserve_requested_batch_size():
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openrouter/openai/text-embedding-3-small")
    documents = ["one", "two", "three"]

    async def _response(**kwargs):
        return SimpleNamespace(
            data=[{"embedding": [float(index)]} for index, _ in enumerate(kwargs["input"])],
            usage=SimpleNamespace(prompt_tokens=4, total_tokens=4, cost="0.0000014"),
        )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt",
            new=AsyncMock(side_effect=_response),
        ) as provider_call,
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new_callable=AsyncMock,
        ) as usage_event,
    ):
        result = await embedder.embed_documents(documents, batch_size=1)

    assert provider_call.await_count == 3
    assert [call.kwargs["input"] for call in provider_call.await_args_list] == [[document] for document in documents]
    assert usage_event.await_count == 3
    assert result == [[0.0], [0.0], [0.0]]


@pytest.mark.parametrize(
    ("request_timeout_seconds", "rows", "expected"),
    [
        (None, [{"embedding": [0.2], "index": 1}, {"embedding": [0.1], "index": 0}], [[0.1], [0.2]]),
        (10.0, [{"embedding": "AACAPw==", "index": 0}, {"embedding": "AAAAQA==", "index": 1}], [[1.0], [2.0]]),
        (10.0, [{"embedding": [0.2], "index": 1}, {"embedding": [0.3], "index": 1}], None),
    ],
)
async def test_openrouter_embedding_settles_the_raw_decimal_charge(request_timeout_seconds, rows, expected):
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    exact_cost = "0.0000042000000007123456789"

    def _provider(request):
        assert request.url.path == "/api/v1/embeddings"
        assert request.headers["Authorization"] == "Bearer embedding-test"
        assert json.loads(request.content)["model"] == "openai/text-embedding-3-small"
        return httpx.Response(
            200,
            content=(
                '{"data":' + json.dumps(rows) + ',"usage":'
                f'{{"prompt_tokens":11,"total_tokens":11,"cost":{exact_cost}}}}}'
            ).encode(),
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/embeddings"),
        )

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "agentflow_core.llm.providers.openrouter.get_shared_http_client",
            return_value=httpx.AsyncClient(transport=httpx.MockTransport(_provider)),
        ),
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=ResolvedLiteLLMCredentials(params={"api_key": "embedding-test"})),
        ),
        patch(
            "agentflow_core.llm.billing.usage_recording.record_llm_usage_event", new=AsyncMock(return_value=True)
        ) as usage,
    ):
        embedder = LiteLLMEmbedder(
            model="openrouter/openai/text-embedding-3-small",
            request_timeout_seconds=request_timeout_seconds,
            encoding_format="base64" if isinstance(rows[0]["embedding"], str) else "float",
        )
        if expected is None:
            with pytest.raises(RuntimeError, match="invalid embedding index"):
                await embedder.embed_documents(["one", "two"])
        else:
            assert await embedder.embed_documents(["one", "two"]) == expected
    usage.assert_awaited_once()
    payload = usage.await_args.kwargs
    assert payload["total_cost_usd"] == Decimal(exact_cost)
    assert payload["pricing_basis"]["provider_reported_cost_source"] == "embedding_response.usage.cost"


async def test_production_embedding_rejects_tenantless_dispatch_before_provider(monkeypatch):
    from agentflow_core.knowledge.embedders import litellm_embedder
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from agentflow_core.llm import litellm_service

    monkeypatch.setattr(litellm_embedder, "get_tenant_id", lambda: None)
    provider_call = AsyncMock()

    with (
        patch(
            "agentflow_core.knowledge.embedders.litellm_embedder.aembedding_with_exact_provider_receipt", provider_call
        ),
        pytest.raises(litellm_service.LLMUsageAccountingError, match="requires a tenant_id"),
    ):
        await LiteLLMEmbedder(model="openai/text-embedding-3-small").embed_query("hello")

    provider_call.assert_not_awaited()
