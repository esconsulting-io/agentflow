import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from framework.context.tool_context import clear_context, current_tenant_id, set_auth_principal, set_tenant_context
from framework.llm.litellm_service import _BudgetReservationBundle
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials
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
def _patch_provider_dispatch_attempt():
    with patch(
        "framework.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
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
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
            new_callable=AsyncMock,
            return_value=credentials,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.capture_provider_charge_plan",
            new_callable=AsyncMock,
            return_value=charge_plan,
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
    reservations = _BudgetReservationBundle()
    dispatch_attempt = SimpleNamespace()
    arm_dispatch = AsyncMock(return_value=dispatch_attempt)

    async def provider_call(**_kwargs):
        arm_dispatch.assert_awaited_once()
        return response

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
            arm_dispatch,
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, side_effect=provider_call),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock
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
    assert payload["budget_reservations"] is reservations
    assert payload["provider_dispatch_attempt"] is dispatch_attempt
    assert payload["charge_plan"].billing_scope_id == "billing-scope-test"
    assert payload["credential_version_reference"] == "credential-version-test"


async def test_embed_documents_sends_the_tenant_selected_embedding_model():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small", dimensions=1536)
    response = SimpleNamespace(
        model="text-embedding-3-large-2026-08-01",
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(model="openai/text-embedding-3-large"),
        ) as resolve_model,
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response) as embedding_call,
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new_callable=AsyncMock,
        ) as usage_event,
    ):
        await embedder.embed_documents(["hello"])

    resolve_model.assert_awaited_once_with("usage-tenant", "openai/text-embedding-3-small")
    assert embedding_call.await_args.kwargs["model"] == "openai/text-embedding-3-large"
    assert embedding_call.await_args.kwargs["dimensions"] == 1536
    payload = usage_event.await_args.kwargs
    assert payload["model"] == "openai/text-embedding-3-large"
    assert payload["requested_model_name"] == "openai/text-embedding-3-small"
    assert payload["resolved_model_name"] == "openai/text-embedding-3-large"


async def test_embedding_failure_preserves_requested_and_resolved_model_identity():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    record_usage = AsyncMock(return_value=True)
    charge_plan = SimpleNamespace(provider="openai")

    with patch(
        "framework.knowledge.embedders.litellm_embedder.record_llm_usage_event",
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
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small", dimensions=1536)
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(model="openai/text-embedding-ada-002"),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response) as embedding_call,
        patch("framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock),
    ):
        await embedder.embed_documents(["hello"])

    assert embedding_call.await_args.kwargs["model"] == "openai/text-embedding-ada-002"
    assert "dimensions" not in embedding_call.await_args.kwargs


async def test_embed_documents_ignores_split_tool_context_user_id():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    set_tenant_context("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    reservations = _BudgetReservationBundle()
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=25, total_tokens=25),
    )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response),
        patch("framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock),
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


async def test_embed_documents_uses_one_rpm_admission_and_one_durable_budget_lease_per_batch():
    """Every provider batch owns its own crash-safe release while the logical request consumes one RPM slot."""
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    reservations = [_BudgetReservationBundle() for _ in range(3)]

    async def _fake_aembedding(**kwargs):
        return SimpleNamespace(
            data=[{"embedding": [float(index)]} for index, _ in enumerate(kwargs["input"])],
            usage=SimpleNamespace(prompt_tokens=0, total_tokens=0),
        )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations[0]),
        ) as budget,
        patch(
            "framework.knowledge.embedders.litellm_embedder.reserve_tenant_budget_capacity",
            new=AsyncMock(side_effect=reservations[1:]),
        ) as additional_budget,
        patch("litellm.aembedding", new_callable=AsyncMock, side_effect=_fake_aembedding) as aembedding,
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock
        ) as usage_event,
    ):
        result = await embedder.embed_documents(["one", "two", "three", "four", "five"], batch_size=2)

    # Sanity: the call really did split across multiple provider batches.
    assert aembedding.await_count == 3
    assert result == [[0.0], [1.0], [0.0], [1.0], [0.0]]
    budget.assert_awaited_once_with("usage-tenant")
    assert additional_budget.await_count == 2
    assert all(call.args == ("usage-tenant",) for call in additional_budget.await_args_list)
    assert usage_event.await_count == 3
    assert {id(call.kwargs["budget_reservations"]) for call in usage_event.await_args_list} == {
        id(reservation) for reservation in reservations
    }


async def test_embed_documents_waits_for_every_started_batch_before_raising_first_failure():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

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
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.reserve_tenant_budget_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("litellm.aembedding", new=AsyncMock(side_effect=_provider)),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(return_value=True),
        ),
        pytest.raises(RuntimeError, match="Failed to generate embeddings"),
    ):
        await embedder.embed_documents(["first", "second"], batch_size=1)

    assert second_finished is True


async def test_embed_documents_stops_admitting_queued_batches_after_first_failure():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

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
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.reserve_tenant_budget_capacity",
            new=AsyncMock(side_effect=lambda _tenant: _BudgetReservationBundle()),
        ),
        patch("litellm.aembedding", new=AsyncMock(side_effect=_provider)),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(return_value=True),
        ),
        pytest.raises(RuntimeError, match="Failed to generate embeddings"),
    ):
        await embedder.embed_documents([str(index) for index in range(7)], batch_size=1)

    assert set(started) == {"0", "1", "2", "3", "4"}


async def test_embed_query_cancellation_durably_parks_uncertain_provider_attempt():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    reservations = _BudgetReservationBundle()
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
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ),
        patch("litellm.aembedding", new=AsyncMock(side_effect=_provider)),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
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
    assert payload["budget_reservations"] is reservations
    request_id = provider_kwargs["extra_headers"]["X-Client-Request-Id"]
    assert request_id.startswith("agentflow-")
    assert payload["provider_request_id"] == request_id


async def test_embed_query_cancellation_after_provider_success_waits_for_exact_accounting():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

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
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("litellm.aembedding", new=AsyncMock(return_value=response)),
        patch("framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new=_record),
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
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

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
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.reserve_tenant_budget_capacity",
            new=AsyncMock(side_effect=lambda _tenant: _BudgetReservationBundle()),
        ),
        patch("litellm.aembedding", new=AsyncMock(side_effect=_provider)),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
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
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from framework.llm.litellm_service import LLMUsageAccountingError

    reservations = _BudgetReservationBundle()
    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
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
            budget_reservations=reservations,
            provider_outcome_uncertain=True,
        )

    assert reservations.accounting_failed is True


async def test_embed_query_blocks_unpriced_model_before_provider_dispatch():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from framework.llm.litellm_service import ModelPricingMissingError

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="custom/unpriced-embedder")

    dispatches = []
    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as budget,
        patch(
            "framework.knowledge.embedders.litellm_embedder._release_budget_reservation_bundle",
            new_callable=AsyncMock,
        ) as release,
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_llm_usage_event",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("litellm.aembedding", new_callable=AsyncMock) as aembedding,
        pytest.raises(ModelPricingMissingError),
    ):
        await embedder.embed_query("hello", on_provider_dispatch=lambda: dispatches.append(None))

    budget.assert_awaited_once_with("usage-tenant")
    release.assert_awaited_once()
    aembedding.assert_not_awaited()
    assert dispatches == []


async def test_embedding_usage_recorder_rejects_positive_usage_without_captured_charge_plan():
    from framework.llm.litellm_service import LLMUsageAccountingError, record_raw_embedding_usage

    response = SimpleNamespace(usage={"prompt_tokens": 25})

    with (
        patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as usage_event,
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
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=10, total_tokens=10),
    )
    reservations = _BudgetReservationBundle()

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ) as budget,
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage", new_callable=AsyncMock
        ) as usage_event,
    ):
        await embedder.embed_query("hello")
        await embedder.embed_query("hello")

    usage_event.assert_awaited_once()
    budget.assert_awaited_once_with("usage-tenant")


async def test_embed_query_releases_budget_when_api_key_resolution_fails():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from framework.llm.litellm_service import _BudgetReservationBundle

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    dispatches = []
    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as budget,
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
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
        await embedder.embed_query("hello", on_provider_dispatch=lambda: dispatches.append(None))

    budget.assert_awaited_once_with("usage-tenant")
    release.assert_awaited_once()
    aembedding.assert_not_awaited()
    usage_event.assert_awaited_once()
    assert usage_event.await_args.kwargs["success"] is False
    assert dispatches == []


async def test_embed_query_budget_rejection_does_not_report_provider_dispatch():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    dispatches = []

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(side_effect=RuntimeError("tenant budget exceeded")),
        ),
        patch("litellm.aembedding", new_callable=AsyncMock) as aembedding,
        pytest.raises(RuntimeError, match="tenant budget exceeded"),
    ):
        await embedder.embed_query("hello", on_provider_dispatch=lambda: dispatches.append(None))

    aembedding.assert_not_awaited()
    assert dispatches == []


async def test_embed_documents_fails_closed_when_successful_usage_cannot_be_recorded():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from framework.llm.litellm_service import LLMUsageAccountingError

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.1, 0.2, 0.3]}],
        usage=SimpleNamespace(prompt_tokens=10, total_tokens=10),
    )
    reservations = _BudgetReservationBundle()

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(side_effect=RuntimeError("outbox unavailable")),
        ) as usage_event,
        pytest.raises(LLMUsageAccountingError, match="durably recorded"),
    ):
        await embedder.embed_documents(["hello"])

    usage_event.assert_awaited_once()
    assert reservations.accounting_failed is True


async def test_embed_query_fails_closed_when_successful_usage_cannot_be_recorded():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from framework.llm.litellm_service import LLMUsageAccountingError

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    response = SimpleNamespace(
        data=[{"embedding": [0.4, 0.5, 0.6]}],
        usage=SimpleNamespace(prompt_tokens=8, total_tokens=8),
    )
    reservations = _BudgetReservationBundle()

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, return_value=response),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(side_effect=RuntimeError("outbox unavailable")),
        ) as usage_event,
        pytest.raises(LLMUsageAccountingError, match="durably recorded"),
    ):
        await embedder.embed_query("hello")

    usage_event.assert_awaited_once()
    assert reservations.accounting_failed is True


async def test_uncertain_embedding_failure_does_not_manufacture_spend():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    reservations = _BudgetReservationBundle()
    arm_dispatch = AsyncMock(return_value=None)
    dispatches = []

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/text-embedding-3-large")),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=reservations),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
            arm_dispatch,
        ),
        patch("litellm.aembedding", new=AsyncMock(side_effect=TimeoutError("provider timed out"))),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(return_value=True),
        ) as settlement,
        pytest.raises(RuntimeError, match="Failed to embed query"),
    ):
        await embedder.embed_query("hello", on_provider_dispatch=lambda: dispatches.append(None))

    payload = settlement.await_args.kwargs
    assert payload["operation"] == "embedding"
    assert payload["budget_reservations"] is reservations
    assert payload["billing_provider"] == "openai"
    assert payload["requested_model_name"] == "openai/text-embedding-3-small"
    assert payload["resolved_model_name"] == "openai/text-embedding-3-large"
    assert payload["served_model_name"] == "openai/text-embedding-3-large"
    assert "total_cost_usd" not in payload
    assert "input_tokens" not in payload
    dispatch_evidence = arm_dispatch.await_args.kwargs
    assert dispatch_evidence["requested_model_name"] == "openai/text-embedding-3-small"
    assert dispatch_evidence["resolved_model_name"] == "openai/text-embedding-3-large"
    assert dispatches == [None]


async def test_receipt_settled_document_embeddings_preserve_requested_batch_size():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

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
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.reserve_tenant_budget_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("litellm.aembedding", new=AsyncMock(side_effect=_response)) as provider_call,
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new_callable=AsyncMock,
        ) as usage_event,
    ):
        result = await embedder.embed_documents(documents, batch_size=1)

    assert provider_call.await_count == 3
    assert [call.kwargs["input"] for call in provider_call.await_args_list] == [[document] for document in documents]
    assert usage_event.await_count == 3
    assert result == [[0.0], [0.0], [0.0]]


async def test_openrouter_embedding_captures_raw_decimal_before_litellm_float_narrowing():
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("usage-tenant")
    exact_cost = "0.0000042000000007123456789"

    async def _provider(**kwargs):
        raw_response = httpx.Response(
            200,
            content=(
                '{"data":[{"embedding":[0.1],"index":0}],"usage":'
                f'{{"prompt_tokens":11,"total_tokens":11,"cost":{exact_cost}}}}}'
            ).encode(),
            request=httpx.Request("POST", "https://openrouter.ai/api/v1/embeddings"),
        )
        for hook in kwargs["client"].event_hooks["response"]:
            await hook(raw_response)
        return SimpleNamespace(
            id="embedding-response-1",
            data=[{"embedding": [0.1]}],
            usage=SimpleNamespace(prompt_tokens=11, total_tokens=11, cost=float(exact_cost)),
            _hidden_params={},
        )

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("litellm.aembedding", new=AsyncMock(side_effect=_provider)),
        patch("framework.llm.litellm_service.record_llm_usage_event", new=AsyncMock(return_value=True)) as usage,
    ):
        result = await LiteLLMEmbedder(model="openrouter/openai/text-embedding-3-small").embed_query("hello")

    assert result == [0.1]
    payload = usage.await_args.kwargs
    assert payload["total_cost_usd"] == Decimal(exact_cost)
    assert payload["pricing_basis"]["provider_reported_cost_source"] == "embedding_response.usage.cost"


async def test_production_embedding_rejects_tenantless_dispatch_before_provider(monkeypatch):
    from framework.knowledge.embedders import litellm_embedder
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
    from framework.llm import litellm_service

    monkeypatch.setattr(
        litellm_service.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    monkeypatch.setattr(litellm_embedder, "get_tenant_id", lambda: None)
    provider_call = AsyncMock()

    with (
        patch("litellm.aembedding", provider_call),
        pytest.raises(litellm_service.LLMUsageAccountingError, match="requires a tenant_id"),
    ):
        await LiteLLMEmbedder(model="openai/text-embedding-3-small").embed_query("hello")

    provider_call.assert_not_awaited()
