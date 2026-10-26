"""Regression: the KB-embedding subsystem must propagate typed litellm provider
exceptions unchanged.

Flattening a provider ``RateLimitError`` (or ``ServiceUnavailableError`` /
``Timeout`` / ``AuthenticationError``) into a bare ``RuntimeError`` makes
``retry_manager``'s ``retry_if_exception_type`` miss the transient-error types,
so backoff/retry never engages on the embedding path. These tests pin that the
original typed exception reaches the caller. Follow-up to PR #42, which applied
the same remediation on the chat path (``litellm_service.py``).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from litellm.exceptions import RateLimitError
import pytest

from framework.context.tool_context import clear_context, current_tenant_id
from framework.llm.litellm_service import _BudgetReservationBundle

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]


@pytest.fixture(autouse=True)
def _clear_context():
    clear_context()
    yield
    clear_context()


@pytest.fixture(autouse=True)
def _patch_resolve_tenant_model():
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
    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.capture_provider_charge_plan",
            new=AsyncMock(return_value=SimpleNamespace(rate_card=object())),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.arm_provider_dispatch_accounting",
            new=AsyncMock(return_value=None),
        ),
    ):
        yield


def _rate_limit_error() -> RateLimitError:
    return RateLimitError(
        message="rate limit exceeded",
        model="openai/text-embedding-3-small",
        llm_provider="openai",
    )


async def test_embed_documents_surfaces_typed_litellm_rate_limit_error(admitted_budget_context):
    """A provider rate-limit on the document-embedding path must propagate as
    the typed litellm ``RateLimitError`` (not a flattened ``RuntimeError``) so
    ``retry_manager`` backoff engages."""
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("error-typing-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(return_value=True),
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, side_effect=_rate_limit_error()),
        pytest.raises(RateLimitError) as exc_info,
    ):
        await embedder.embed_documents(["hello"])

    # Pin the regression: the old code re-raised a bare RuntimeError here.
    assert not isinstance(exc_info.value, RuntimeError)


async def test_embed_query_surfaces_typed_litellm_rate_limit_error(admitted_budget_context):
    """Same guarantee on the single-query embedding path (search hot path)."""
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("error-typing-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(return_value=True),
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, side_effect=_rate_limit_error()),
        pytest.raises(RateLimitError) as exc_info,
    ):
        await embedder.embed_query("hello")

    assert not isinstance(exc_info.value, RuntimeError)


async def test_embed_queries_surfaces_typed_litellm_rate_limit_error(admitted_budget_context):
    """Same guarantee on the batched query path introduced on main."""
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    current_tenant_id.set("error-typing-tenant")
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_provider_attempt_failure",
            new=AsyncMock(return_value=True),
        ),
        patch("litellm.aembedding", new_callable=AsyncMock, side_effect=_rate_limit_error()),
        pytest.raises(RateLimitError) as exc_info,
    ):
        await embedder.embed_queries(["hello", "world"])

    assert not isinstance(exc_info.value, RuntimeError)
