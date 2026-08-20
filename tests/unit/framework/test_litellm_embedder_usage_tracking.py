from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.budget.context import budget_context_scope
from framework.budget.providers import tenant_budget_context
from framework.context.tool_context import clear_context, current_tenant_id, set_auth_principal, set_tenant_context
from framework.llm.litellm_service import _BudgetReservationBundle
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
def _patch_resolve_tenant_model():
    """Default tenant-model resolution to identity so the embedder doesn't
    hit the tenant DB during unit tests. Individual tests can override."""

    async def _identity(_tenant_id, model, **_kwargs):
        return SimpleNamespace(model=model)

    with patch(
        "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
        new_callable=AsyncMock,
        side_effect=_identity,
    ):
        yield


@pytest.fixture(autouse=True)
def _isolate_canonical_budget_gate():
    with (
        budget_context_scope(tenant_budget_context("usage-tenant")),
        patch(
            "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
            new=AsyncMock(return_value=SimpleNamespace()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.mark_provider_budget_attempt_started",
            new=AsyncMock(),
        ),
    ):
        yield


async def test_embed_documents_records_embedding_spend_and_usage_event():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_llm_usage_event", new_callable=AsyncMock
        ) as usage_event,
    ):
        result = await embedder.embed_documents(["hello"])

    expected_cost = 25 * 2e-08
    assert result == [[0.1, 0.2, 0.3]]
    usage_event.assert_awaited_once()
    payload = usage_event.await_args.kwargs
    assert payload["tenant_id"] == "usage-tenant"
    assert payload["model"] == "openai/text-embedding-3-small"
    assert payload["input_tokens"] == 25
    assert payload["total_cost_usd"] == pytest.approx(expected_cost)
    assert payload["pricing_basis"]["pricing_source"] == "litellm.model_cost"
    assert payload["pricing_basis"]["rate_key"] == "input_cost_per_token"
    assert payload["pricing_basis"]["billable_units"] == 25
    assert payload["metadata"]["operation"] == "embedding"


async def test_trusted_embedding_uses_one_escrow_attempt_per_provider_call():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )
    attempt = SimpleNamespace()

    with (
        budget_context_scope(tenant_budget_context("usage-tenant")),
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(),
        ) as legacy_budget,
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_llm_rate_limit",
            new=AsyncMock(),
        ) as rate_limit,
        patch(
            "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
            new=AsyncMock(return_value=attempt),
        ) as prepare,
        patch(
            "framework.knowledge.embedders.litellm_embedder.mark_provider_budget_attempt_started",
            new=AsyncMock(),
        ) as mark_started,
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
            new=AsyncMock(return_value=None),
        ),
        patch("litellm.aembedding", new=AsyncMock(return_value=response)) as provider,
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_llm_usage_event",
            new=AsyncMock(return_value=True),
        ) as usage_event,
    ):
        result = await embedder.embed_documents(["hello"])

    assert result == [[0.1, 0.2, 0.3]]
    legacy_budget.assert_not_awaited()
    rate_limit.assert_awaited_once_with("usage-tenant")
    prepare.assert_awaited_once()
    assert prepare.await_args.kwargs["reservation_usd"] > 0
    mark_started.assert_awaited_once_with(attempt)
    assert provider.await_args.kwargs["num_retries"] == 0
    assert usage_event.await_args.kwargs["provider_budget_attempt"] is attempt
    assert usage_event.await_args.kwargs["usage_event_key"] == prepare.await_args.kwargs["event_key"]


async def test_embed_documents_ignores_split_tool_context_user_id():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    set_tenant_context("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response),
        patch("framework.knowledge.embedders.litellm_embedder.record_llm_usage_event", new_callable=AsyncMock),
    ):
        await embedder.embed_documents(["hello"])


async def test_embed_documents_empty_input_skips_budget_and_provider_call():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as budget,
        patch("litellm.aembedding", new_callable=AsyncMock) as aembedding,
    ):
        result = await embedder.embed_documents([])

    assert result == []
    budget.assert_not_awaited()
    aembedding.assert_not_awaited()


async def test_embed_documents_rate_limits_once_and_admits_each_provider_batch():
    """One logical request consumes one RPM slot and one budget attempt per provider call."""
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    async def _fake_aembedding(**kwargs):
        return SimpleNamespace(
            data=[{"embedding": [float(index)]} for index, _ in enumerate(kwargs["input"])],
            usage=SimpleNamespace(prompt_tokens=0, total_tokens=0),
        )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as legacy_budget,
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_llm_rate_limit",
            new=AsyncMock(),
        ) as rate_limit,
        patch(
            "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
            new=AsyncMock(return_value=SimpleNamespace()),
        ) as prepare,
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, side_effect=_fake_aembedding) as aembedding,
        patch("framework.knowledge.embedders.litellm_embedder.record_llm_usage_event", new_callable=AsyncMock),
    ):
        result = await embedder.embed_documents(["one", "two", "three", "four", "five"], batch_size=2)

    # Sanity: the call really did split across multiple provider batches.
    assert aembedding.await_count == 3
    assert result == [[0.0], [1.0], [0.0], [1.0], [0.0]]
    legacy_budget.assert_not_awaited()
    rate_limit.assert_awaited_once_with("usage-tenant")
    assert prepare.await_count == 3


async def test_embed_query_blocks_unpriced_model_before_budget_or_provider_call():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from framework.llm.litellm_service import ModelPricingMissingError

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="custom/unpriced-embedder")

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as legacy_budget,
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_llm_rate_limit",
            new=AsyncMock(),
        ) as rate_limit,
        patch(
            "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
            new=AsyncMock(return_value=SimpleNamespace()),
        ) as prepare,
        patch("litellm.aembedding", new_callable=AsyncMock) as aembedding,
        pytest.raises(ModelPricingMissingError),
    ):
        await embedder.embed_query("hello")

    legacy_budget.assert_not_awaited()
    rate_limit.assert_not_awaited()
    prepare.assert_not_awaited()
    aembedding.assert_not_awaited()


async def test_embedding_usage_recorder_rejects_positive_usage_without_pricing():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from framework.llm.litellm_service import ModelPricingMissingError

    embedder = LiteLLMEmbedder(model="custom/unpriced-embedder")
    response = SimpleNamespace(usage={"prompt_tokens": 25})

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_llm_usage_event", new_callable=AsyncMock
        ) as usage_event,
        pytest.raises(ModelPricingMissingError),
    ):
        await embedder._record_embedding_usage(
            tenant_id="usage-tenant",
            resolved_model="custom/unpriced-embedder",
            response=response,
            input_count=1,
            input_type=None,
            duration_ms=12,
            success=True,
        )

    usage_event.assert_not_awaited()


async def test_embed_query_cache_hit_does_not_record_duplicate_provider_spend():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=10, total_tokens=10),
    )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as legacy_budget,
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_llm_rate_limit",
            new=AsyncMock(),
        ) as rate_limit,
        patch(
            "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
            new=AsyncMock(return_value=SimpleNamespace()),
        ) as prepare,
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_llm_usage_event", new_callable=AsyncMock
        ) as usage_event,
    ):
        await embedder.embed_query("hello")
        await embedder.embed_query("hello")

    usage_event.assert_awaited_once()
    legacy_budget.assert_not_awaited()
    rate_limit.assert_awaited_once_with("usage-tenant")
    prepare.assert_awaited_once()


async def test_embed_query_does_not_admit_provider_attempt_when_api_key_resolution_fails():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from framework.llm.litellm_service import _BudgetReservationBundle

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as legacy_budget,
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_llm_rate_limit",
            new=AsyncMock(),
        ) as rate_limit,
        patch(
            "framework.knowledge.embedders.litellm_embedder.prepare_provider_budget_attempt_with_reservation",
            new=AsyncMock(return_value=SimpleNamespace()),
        ) as prepare,
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
            new_callable=AsyncMock,
            side_effect=RuntimeError("tenant key missing"),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder._release_budget_reservation_bundle",
            new_callable=AsyncMock,
        ) as release,
        patch("litellm.aembedding", new_callable=AsyncMock) as aembedding,
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_llm_usage_event", new_callable=AsyncMock
        ) as usage_event,
        pytest.raises(RuntimeError, match="tenant key missing"),
    ):
        await embedder.embed_query("hello")

    legacy_budget.assert_not_awaited()
    rate_limit.assert_awaited_once_with("usage-tenant")
    prepare.assert_not_awaited()
    release.assert_awaited_once()
    aembedding.assert_not_awaited()
    usage_event.assert_awaited_once()
    assert usage_event.await_args.kwargs["success"] is False


async def test_embed_documents_returns_result_when_usage_recording_fails():
    """A transient spend/Redis failure during post-success usage recording
    must not discard the embedding result. The chat-completion path
    swallows usage errors; mirror that behavior here."""
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=10, total_tokens=10),
    )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_llm_usage_event", new_callable=AsyncMock
        ) as usage_event,
    ):
        result = await embedder.embed_documents(["hello"])

    assert result == [[0.1, 0.2, 0.3]]
    usage_event.assert_awaited_once()
    assert usage_event.await_args.kwargs["success"] is True


async def test_embed_query_returns_result_when_usage_recording_fails():
    """Same guarantee as `_embed_batch` for the per-query path."""
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.4, 0.5, 0.6]}],
        usage=SimpleNamespace(prompt_tokens=8, total_tokens=8),
    )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_api_key",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_llm_usage_event", new_callable=AsyncMock
        ) as usage_event,
    ):
        result = await embedder.embed_query("hello")

    assert result == [0.4, 0.5, 0.6]
    usage_event.assert_awaited_once()
    assert usage_event.await_args.kwargs["success"] is True
