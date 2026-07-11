import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context, set_auth_principal
from framework.llm import litellm_service
from framework.llm.litellm_service import (
    LLMRateLimitExceeded,
    TenantBudgetExceeded,
    UserBudgetExceeded,
    check_and_reserve_tenant_capacity,
    check_llm_rate_limit,
    release_budget_reservation,
    settle_tenant_budget_reservation,
    settle_user_budget_reservation,
    suppress_budget_reservation_settlement,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

_ALICE = canonical_test_user_id("auth0|alice")


@pytest.fixture(autouse=True)
def _isolate_rate_limit_state(monkeypatch):
    clear_context()
    _set_user(_ALICE)
    litellm_service._rate_limit_counts.clear()
    litellm_service._budget_locks.clear()
    litellm_service._budget_reservation_leases.clear()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: None)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 0)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 0)
    yield
    clear_context()
    litellm_service._rate_limit_counts.clear()
    litellm_service._budget_locks.clear()
    litellm_service._budget_reservation_leases.clear()


def test_budget_reservation_keys_use_a_versioned_namespace() -> None:
    tenant_key = litellm_service._budget_key("tenant-a")
    user_key = litellm_service._user_budget_key("tenant-a", "user-a")

    assert tenant_key.startswith("budget_reservation:v2:tenant-a:")
    assert user_key.startswith("budget_reservation:v2:user:tenant-a:user-a:")


def _set_user(user_id: str) -> None:
    set_auth_principal(authenticated_principal_fixture(user_id=user_id, tenant_name="tenant-a"))


class _FailingRedisAdjustmentClient:
    async def eval(self, *_args):
        raise TimeoutError("redis adjustment result unknown")


def _patch_recorded_spend(monkeypatch, spends: dict[tuple[str, str | None], float]) -> None:
    async def _fake_recorded_spend(tenant_id: str | None, user_id: str | None = None) -> float:
        if not tenant_id:
            return 0.0
        return spends.get((tenant_id, user_id), 0.0)

    async def _fake_recorded_spends(tenant_id: str | None, user_id: str | None) -> tuple[float, float]:
        if not tenant_id:
            return 0.0, 0.0
        tenant_spend = spends.get((tenant_id, None), 0.0)
        user_spend = spends.get((tenant_id, user_id), 0.0) if user_id is not None else 0.0
        return tenant_spend, user_spend

    monkeypatch.setattr(litellm_service, "_recorded_monthly_usage_spend", _fake_recorded_spend)
    monkeypatch.setattr(litellm_service, "_recorded_monthly_usage_spends", _fake_recorded_spends)


async def test_budget_preflight_uses_same_authenticated_user_id_as_usage_writer(monkeypatch):
    captured: dict[str, str | None] = {}

    async def _fake_reserve(tenant_id: str, user_id: str | None, **_kwargs) -> None:
        captured["tenant_budget_user_id"] = user_id

    async def _fake_rate_limit(tenant_id: str | None, user_id: str | None, context=None) -> None:  # noqa: ARG001
        captured["rate_limit_user_id"] = user_id

    context = SimpleNamespace(user_id="stale-call-context-user")
    _set_user(canonical_test_user_id("auth0|subject-user"))
    monkeypatch.setattr(litellm_service, "_reserve_tenant_and_user_budget", _fake_reserve)
    monkeypatch.setattr(litellm_service, "_check_llm_rate_limit_for_user", _fake_rate_limit)

    await check_and_reserve_tenant_capacity("tenant-a", context=context)

    assert litellm_service.resolve_usage_user_id(context) == canonical_test_user_id("auth0|subject-user")
    assert captured == {
        "tenant_budget_user_id": canonical_test_user_id("auth0|subject-user"),
        "rate_limit_user_id": canonical_test_user_id("auth0|subject-user"),
    }


def test_resolve_usage_user_id_does_not_trust_call_context_user_id():
    assert litellm_service.resolve_usage_user_id(
        SimpleNamespace(user_id=canonical_test_user_id("auth0|context-user"))
    ) == canonical_test_user_id("auth0|alice")


def test_resolve_usage_user_id_does_not_trust_split_tool_user_context():
    from framework.context.tool_context import set_tenant_context

    set_tenant_context("tenant-a")
    assert litellm_service.resolve_usage_user_id(SimpleNamespace()) == _ALICE


async def test_tenant_rate_limit_blocks_after_configured_limit(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 1)

    await check_llm_rate_limit("tenant-a")

    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_llm_rate_limit("tenant-a")

    assert exc_info.value.scope == "tenant"
    assert exc_info.value.limit == 1
    assert exc_info.value.retry_after_seconds > 0


async def test_user_rate_limit_is_scoped_under_tenant(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 1)

    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id=_ALICE))
    _set_user(canonical_test_user_id("auth0|bob"))
    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id=canonical_test_user_id("auth0|bob")))

    _set_user(_ALICE)
    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id=_ALICE))

    assert exc_info.value.scope == "user"
    assert exc_info.value.user_id == _ALICE


async def test_user_rate_limit_rejections_do_not_consume_tenant_capacity(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 2)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 1)

    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id=_ALICE))

    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id=_ALICE))

    assert exc_info.value.scope == "user"
    _set_user(canonical_test_user_id("auth0|bob"))
    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id=canonical_test_user_id("auth0|bob")))


async def test_tenant_rate_limit_rejections_roll_back_user_reservation(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 1)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 2)

    await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id=_ALICE))

    _set_user(canonical_test_user_id("auth0|bob"))
    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await check_llm_rate_limit("tenant-a", context=SimpleNamespace(user_id=canonical_test_user_id("auth0|bob")))

    assert exc_info.value.scope == "tenant"
    bob_key = litellm_service._rate_limit_key(
        scope="user", tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|bob")
    )
    assert bob_key not in litellm_service._rate_limit_counts


async def test_tenant_budget_rejection_does_not_consume_rate_limit(monkeypatch):
    """Budget-exceeded preflight must not reserve RPM capacity.

    Otherwise a budget-exhausted user looping retries silently drains the
    tenant's shared rate-limit allocation away from in-budget peers.
    """
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 5)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 5)

    _patch_recorded_spend(monkeypatch, {("tenant-a", None): 50.0})

    async def _fake_cap(_tenant_id: str) -> float:
        return 10.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)

    with pytest.raises(TenantBudgetExceeded):
        await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id=_ALICE))

    tenant_key = litellm_service._rate_limit_key(scope="tenant", tenant_id="tenant-a")
    user_key = litellm_service._rate_limit_key(scope="user", tenant_id="tenant-a", user_id=_ALICE)
    assert tenant_key not in litellm_service._rate_limit_counts
    assert user_key not in litellm_service._rate_limit_counts


async def test_user_budget_rejection_does_not_consume_rate_limit(monkeypatch):
    """Per-user budget rejection must also leave shared RPM untouched."""
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 5)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 5)

    reservations: dict[str, float] = {}
    _patch_recorded_spend(monkeypatch, {("tenant-a", _ALICE): 50.0})
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", reservations)

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 1.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)
    with pytest.raises(UserBudgetExceeded):
        await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id=_ALICE))

    assert reservations.get(litellm_service._budget_key("tenant-a"), 0.0) == pytest.approx(0.0)
    tenant_key = litellm_service._rate_limit_key(scope="tenant", tenant_id="tenant-a")
    user_key = litellm_service._rate_limit_key(scope="user", tenant_id="tenant-a", user_id=_ALICE)
    assert tenant_key not in litellm_service._rate_limit_counts
    assert user_key not in litellm_service._rate_limit_counts


async def test_configured_zero_user_budget_cap_is_enforced(monkeypatch):
    reservations: dict[str, float] = {}
    _patch_recorded_spend(monkeypatch, {})
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", reservations)

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 0.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)

    with pytest.raises(UserBudgetExceeded) as excinfo:
        await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id=_ALICE))

    assert excinfo.value.limit == pytest.approx(0.0)
    assert reservations.get(litellm_service._budget_key("tenant-a"), 0.0) == pytest.approx(0.0)


async def test_none_user_budget_cap_skips_user_enforcement(monkeypatch):
    reservations: dict[str, float] = {}
    _patch_recorded_spend(monkeypatch, {("tenant-a", _ALICE): 1_000.0})
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", reservations)

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 10_000.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return None

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)

    bundle = await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id=_ALICE))

    assert bundle.tenant is not None
    assert bundle.user is None
    assert litellm_service._user_budget_key("tenant-a", _ALICE) not in reservations

    await litellm_service._release_budget_reservation_bundle(bundle)


async def test_governance_preflight_releases_budget_when_credentials_fail(monkeypatch):
    budget = AsyncMock(return_value=litellm_service._BudgetReservationBundle())
    credentials_error = RuntimeError("credential lookup failed")
    credentials = AsyncMock(side_effect=credentials_error)
    release = AsyncMock(return_value=None)
    monkeypatch.setattr(litellm_service, "check_and_reserve_tenant_capacity", budget)
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", credentials)
    monkeypatch.setattr(litellm_service, "release_budget_reservation", release)

    context = SimpleNamespace(user_id=canonical_test_user_id("auth0|alice"))
    with pytest.raises(RuntimeError, match="credential lookup failed"):
        await litellm_service._resolve_litellm_credentials_with_governance(
            "tenant-a",
            context=context,
            target_model="openai/gpt-5.4",
        )

    budget.assert_awaited_once_with("tenant-a", context=context, response_metadata=None)
    credentials.assert_awaited_once_with("tenant-a", "openai/gpt-5.4")
    release.assert_awaited_once_with("tenant-a", canonical_test_user_id("auth0|alice"))


async def test_governance_preflight_preserves_budget_failure_precedence(monkeypatch):
    budget_error = TenantBudgetExceeded(tenant_id="tenant-a", current_spend=5.0, limit=1.0)
    budget = AsyncMock(side_effect=budget_error)
    credentials = AsyncMock(side_effect=RuntimeError("credential lookup failed"))
    release = AsyncMock(return_value=None)
    monkeypatch.setattr(litellm_service, "check_and_reserve_tenant_capacity", budget)
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", credentials)
    monkeypatch.setattr(litellm_service, "release_budget_reservation", release)

    with pytest.raises(TenantBudgetExceeded):
        await litellm_service._resolve_litellm_credentials_with_governance(
            "tenant-a",
            context=SimpleNamespace(user_id=canonical_test_user_id("auth0|alice")),
            target_model="openai/gpt-5.4",
        )

    release.assert_not_awaited()


async def test_governance_preflight_records_split_diagnostics(monkeypatch):
    budget = AsyncMock(return_value=None)
    rate_limit = AsyncMock(return_value=None)
    credentials = AsyncMock(return_value=SimpleNamespace(params={"api_key": "secret"}))
    monkeypatch.setattr(litellm_service, "_reserve_tenant_and_user_budget", budget)
    monkeypatch.setattr(litellm_service, "_check_llm_rate_limit_for_user", rate_limit)
    monkeypatch.setattr(litellm_service, "resolve_tenant_litellm_credentials", credentials)

    context = SimpleNamespace(user_id=canonical_test_user_id("auth0|alice"))
    response_metadata: dict[str, object] = {}
    await litellm_service._resolve_litellm_credentials_with_governance(
        "tenant-a",
        context=context,
        target_model="openai/gpt-5.4",
        response_metadata=response_metadata,
    )

    rate_limit.assert_awaited_once_with("tenant-a", canonical_test_user_id("auth0|alice"))
    spans = response_metadata["_trace_diagnostics"]["open_model_stream"]["spans"]  # type: ignore[index]
    span_names = {span["name"] for span in spans}
    assert {"credential_lookup", "budget_reservation", "rate_limit_reservation"} <= span_names


async def test_budget_reservation_records_policy_and_counter_diagnostics(monkeypatch):
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)
    _patch_recorded_spend(monkeypatch, {})

    async def _tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _user_cap(_tenant_id: str, _user_id: str) -> float:
        return 10.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _user_cap)

    response_metadata: dict[str, object] = {}
    await check_and_reserve_tenant_capacity(
        "tenant-a",
        context=SimpleNamespace(user_id=canonical_test_user_id("auth0|alice")),
        response_metadata=response_metadata,
    )
    await release_budget_reservation("tenant-a", canonical_test_user_id("auth0|alice"))

    spans = response_metadata["_trace_diagnostics"]["open_model_stream"]["spans"]  # type: ignore[index]
    spans_by_name = {span["name"]: span for span in spans}
    assert {"budget_reservation", "budget_policy_read", "budget_counter_reservation"} <= set(spans_by_name)
    assert spans_by_name["budget_policy_read"]["result"] == {
        "has_user_id": True,
        "tenant_cap_configured": True,
        "user_cap_configured": True,
        "user_cap_read_failed": False,
    }
    assert spans_by_name["budget_counter_reservation"]["result"] == {
        "tenant_cap_configured": True,
        "user_cap_configured": True,
        "counter_path": "individual",
        "reserved": True,
    }


async def test_governance_preflight_keeps_budget_reservation_in_caller_context(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)
    _patch_recorded_spend(monkeypatch, {})

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)
    monkeypatch.setattr(
        litellm_service,
        "resolve_tenant_litellm_credentials",
        AsyncMock(return_value=SimpleNamespace(params={})),
    )

    await litellm_service._resolve_litellm_credentials_with_governance(
        "tenant-a",
        context=None,
        target_model="openai/gpt-5.4",
    )
    await settle_tenant_budget_reservation("tenant-a")

    assert spend[litellm_service._budget_key("tenant-a")] == pytest.approx(0.0)


async def test_suppressed_reservations_do_not_double_settle_child_tasks(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)
    _patch_recorded_spend(monkeypatch, {})

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)

    tenant_id = "tenant-a"
    key = litellm_service._budget_key(tenant_id)
    await check_and_reserve_tenant_capacity(tenant_id)
    assert spend[key] == pytest.approx(1.0)

    async def child_record() -> None:
        await settle_tenant_budget_reservation(tenant_id)

    with suppress_budget_reservation_settlement():
        await asyncio.gather(child_record(), child_record())

    assert spend[key] == pytest.approx(1.0)
    await release_budget_reservation(tenant_id)
    assert spend[key] == pytest.approx(0.0)


async def test_stream_reservation_handles_settle_after_wait_for_task_boundary(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)
    _patch_recorded_spend(monkeypatch, {})

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 10.0

    async def _stream():
        yield "chunk"

    async def _open_stream():
        reservations = await check_and_reserve_tenant_capacity(
            "tenant-a",
            context=SimpleNamespace(user_id=_ALICE),
        )
        child_tenant_reservations = litellm_service._tenant_budget_reservations.get()
        child_user_reservations = litellm_service._user_budget_reservations.get()
        return _stream(), reservations, child_tenant_reservations, child_user_reservations

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)

    # wait_for runs the coroutine in a child task with a copied ContextVar context; the parent task must settle
    # the returned explicit reservation handles because it cannot see reservations left in that child context.
    stream, reservations, child_tenant_reservations, child_user_reservations = await asyncio.wait_for(
        _open_stream(),
        timeout=1.0,
    )
    assert child_tenant_reservations == (reservations.tenant,)
    assert child_user_reservations == (reservations.user,)
    assert litellm_service._tenant_budget_reservations.get() == ()
    assert litellm_service._user_budget_reservations.get() == ()

    async def _probe_contextvars() -> tuple[tuple[object, ...], tuple[object, ...]]:
        return litellm_service._tenant_budget_reservations.get(), litellm_service._user_budget_reservations.get()

    assert await asyncio.create_task(_probe_contextvars()) == ((), ())
    assert spend[litellm_service._budget_key("tenant-a")] == pytest.approx(1.0)
    assert spend[litellm_service._user_budget_key("tenant-a", _ALICE)] == pytest.approx(1.0)

    chunks = [chunk async for chunk in stream]
    assert chunks == ["chunk"]

    await litellm_service.settle_budget_reservations_after_usage(
        tenant_id="tenant-a",
        user_id=_ALICE,
        cost=0.01,
        model="openai/gpt-5.4",
        operation="chat_completion",
        reservations=reservations,
    )

    assert litellm_service._tenant_budget_reservations.get() == ()
    assert litellm_service._user_budget_reservations.get() == ()
    assert spend[litellm_service._budget_key("tenant-a")] == pytest.approx(0.0)
    assert spend[litellm_service._user_budget_key("tenant-a", _ALICE)] == pytest.approx(0.0)


async def test_bundle_settlement_pops_same_task_contextvars_and_prevents_later_release(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)
    _patch_recorded_spend(monkeypatch, {})

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 10.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)

    reservations = await check_and_reserve_tenant_capacity(
        "tenant-a",
        context=SimpleNamespace(user_id=_ALICE),
    )
    assert litellm_service._tenant_budget_reservations.get() == (reservations.tenant,)
    assert litellm_service._user_budget_reservations.get() == (reservations.user,)

    await litellm_service.settle_budget_reservations_after_usage(
        tenant_id="tenant-a",
        user_id=_ALICE,
        cost=0.01,
        model="openai/gpt-5.4",
        operation="chat_completion",
        reservations=reservations,
    )

    assert litellm_service._tenant_budget_reservations.get() == ()
    assert litellm_service._user_budget_reservations.get() == ()
    assert spend[litellm_service._budget_key("tenant-a")] == pytest.approx(0.0)
    assert spend[litellm_service._user_budget_key("tenant-a", _ALICE)] == pytest.approx(0.0)

    await release_budget_reservation("tenant-a", _ALICE)
    assert spend[litellm_service._budget_key("tenant-a")] == pytest.approx(0.0)
    assert spend[litellm_service._user_budget_key("tenant-a", _ALICE)] == pytest.approx(0.0)


async def test_bundle_settlement_only_pops_the_same_contextvar_reservation_object(monkeypatch):
    tenant_key = litellm_service._budget_key("tenant-a")
    context_reservation = litellm_service._BudgetReservation(key=tenant_key, amount=1.0)
    bundle_reservation = litellm_service._BudgetReservation(key=tenant_key, amount=1.0)
    bundle = litellm_service._BudgetReservationBundle(tenant=bundle_reservation)
    token = litellm_service._tenant_budget_reservations.set((context_reservation,))
    attempts: list[litellm_service._BudgetReservation] = []

    async def _release_budget_lease(reservation) -> bool:
        attempts.append(reservation)
        return True

    try:
        monkeypatch.setattr(litellm_service, "_release_budget_lease", _release_budget_lease)

        await litellm_service._release_budget_reservation_bundle(
            bundle,
            model="openai/gpt-5.4",
            operation="chat_completion",
        )

        assert litellm_service._tenant_budget_reservations.get() == (context_reservation,)
    finally:
        litellm_service._tenant_budget_reservations.reset(token)

    assert attempts == [bundle_reservation]


async def test_bundle_settlement_pops_successful_release_when_later_release_fails(monkeypatch):
    tenant_key = litellm_service._budget_key("tenant-a")
    user_key = litellm_service._user_budget_key("tenant-a", _ALICE)
    tenant_reservation = litellm_service._BudgetReservation(key=tenant_key, amount=1.0)
    user_reservation = litellm_service._BudgetReservation(key=user_key, amount=1.0)
    bundle = litellm_service._BudgetReservationBundle(tenant=tenant_reservation, user=user_reservation)
    tenant_token = litellm_service._tenant_budget_reservations.set((tenant_reservation,))
    user_token = litellm_service._user_budget_reservations.set((user_reservation,))
    attempts: list[litellm_service._BudgetReservation] = []

    async def _release_budget_lease(reservation) -> bool:
        attempts.append(reservation)
        if reservation.key == user_key:
            raise RuntimeError("redis down")
        return True

    try:
        monkeypatch.setattr(litellm_service, "_release_budget_lease", _release_budget_lease)

        released = await litellm_service._release_budget_reservation_bundle(
            bundle,
            model="openai/gpt-5.4",
            operation="chat_completion",
            raise_on_exhaustion=False,
        )

        assert released is False
        assert litellm_service._tenant_budget_reservations.get() == ()
        assert litellm_service._user_budget_reservations.get() == (user_reservation,)
    finally:
        litellm_service._tenant_budget_reservations.reset(tenant_token)
        litellm_service._user_budget_reservations.reset(user_token)

    assert attempts == [tenant_reservation, user_reservation, user_reservation, user_reservation]


async def test_budget_reservation_settles_original_month_key(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)

    old_key = "budget_reservation:v2:tenant-a:2099-01"
    reservation = litellm_service._BudgetReservation(key=old_key, amount=1.0)
    spend[old_key] = 1.0
    litellm_service._budget_reservation_leases[old_key] = {reservation.reservation_id: reservation.amount}
    token = litellm_service._tenant_budget_reservations.set((reservation,))
    try:
        await settle_tenant_budget_reservation("tenant-a")
    finally:
        litellm_service._tenant_budget_reservations.reset(token)

    assert spend[old_key] == pytest.approx(0.0)


async def test_budget_reservation_release_retries_transient_adjustment_failure(monkeypatch):
    tenant_key = litellm_service._budget_key("tenant-a")
    token = litellm_service._tenant_budget_reservations.set(
        (litellm_service._BudgetReservation(key=tenant_key, amount=1.0),)
    )
    attempts: list[litellm_service._BudgetReservation] = []

    async def _release_budget_lease(reservation) -> bool:
        attempts.append(reservation)
        if len(attempts) == 1:
            raise RuntimeError("redis blip")
        return True

    try:
        monkeypatch.setattr(litellm_service, "_release_budget_lease", _release_budget_lease)

        await settle_tenant_budget_reservation("tenant-a", model="openai/gpt-5.4", operation="chat_completion")
    finally:
        litellm_service._tenant_budget_reservations.reset(token)

    assert len(attempts) == 2
    assert all(attempt.key == tenant_key for attempt in attempts)
    assert attempts[0] is attempts[1]


async def test_budget_reservation_release_retries_missing_lease(monkeypatch):
    reservation = litellm_service._BudgetReservation(
        key=litellm_service._budget_key("tenant-a"),
        amount=1.0,
    )
    release = AsyncMock(return_value=False)
    monkeypatch.setattr(litellm_service, "_release_budget_lease", release)

    released = await litellm_service._adjust_budget_counter_with_retry(reservation, attempts=3)

    assert released is False
    assert release.await_count == 3


async def test_post_usage_bundle_release_failure_is_nonfatal(monkeypatch):
    tenant_key = litellm_service._budget_key("tenant-a")
    bundle = litellm_service._BudgetReservationBundle(
        tenant=litellm_service._BudgetReservation(key=tenant_key, amount=1.0)
    )

    attempts: list[litellm_service._BudgetReservation] = []

    async def _release_budget_lease(reservation) -> bool:
        attempts.append(reservation)
        raise RuntimeError("redis down")

    monkeypatch.setattr(litellm_service, "_release_budget_lease", _release_budget_lease)

    await litellm_service.settle_budget_reservations_after_usage(
        tenant_id="tenant-a",
        user_id=None,
        cost=0.01,
        model="openai/gpt-5.4",
        operation="chat_completion",
        reservations=bundle,
    )

    assert len(attempts) == 3
    assert all(attempt is bundle.tenant for attempt in attempts)


async def test_redis_budget_mutation_failures_do_not_fall_back_to_memory(monkeypatch):
    class _FailingRedis:
        async def eval(self, *_args):
            raise TimeoutError("redis mutation result unknown")

    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _FailingRedis())
    _patch_recorded_spend(monkeypatch, {})

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_cap)

    with pytest.raises(RuntimeError, match="Redis budget reservation failed"):
        await check_and_reserve_tenant_capacity("tenant-a")

    assert spend == {}


class _StatefulBudgetRedis:
    """In-memory fake that mirrors the reservation/release Lua scripts.

    Rather than returning canned values, ``eval`` faithfully runs the same
    GET/SET/INCRBYFLOAT/DEL semantics the Lua scripts execute inside Redis
    against ``self.store``. This actually exercises the idempotency branch — a
    replay against an existing lease key returns the recorded amount WITHOUT
    re-incrementing the counter — instead of asserting it by construction. Set
    ``fail_after_mutation_once`` to simulate a lost response: the first ``eval``
    applies its mutation and then raises, so the retry replays against real
    state.
    """

    # Each marker is unique to its script: only reserve sets a lease to the
    # reserved amount; only release stamps the 'released' tombstone.
    _RESERVE_MARKER = "redis.call('SET', lease_key, amount, 'EX', ttl)"
    _RELEASE_MARKER = "redis.call('SET', lease_key, 'released'"

    def __init__(self, store: dict[str, str] | None = None) -> None:
        self.store: dict[str, str] = dict(store or {})
        self.calls: list[tuple[object, ...]] = []
        self.fail_after_mutation_once = False
        # Counter keys whose reserve evals always lose their response: every
        # attempt applies its mutation then raises, so retries exhaust while
        # the first attempt's commit survives server-side.
        self.lose_reserve_responses_for: set[str] = set()

    async def eval(self, script, numkeys, *args):
        self.calls.append(args)
        keys = args[:numkeys]
        argv = args[numkeys:]
        is_reserve = self._RESERVE_MARKER in script
        is_release = self._RELEASE_MARKER in script
        if is_reserve == is_release:
            raise ValueError(f"Budget script matches {'both' if is_reserve else 'neither'} known marker: {script!r}")
        result = self._reserve(keys, argv) if is_reserve else self._release(keys, argv)
        if self.fail_after_mutation_once:
            self.fail_after_mutation_once = False
            raise TimeoutError("mutation applied but response was lost")
        if is_reserve and keys[0] in self.lose_reserve_responses_for:
            raise TimeoutError("mutation applied but response was lost")
        return result

    def _reserve(self, keys, argv):
        key, lease_key = keys
        recorded, cap, desired = float(argv[0]), float(argv[1]), float(argv[2])
        existing = self.store.get(lease_key)
        if existing is not None:
            reservation_current = float(self.store.get(key, "0"))
            if existing == "released":
                return [0, str(recorded + reservation_current), "0"]
            return [1, str(recorded + reservation_current), existing]
        reservation_current = float(self.store.get(key, "0"))
        current = recorded + reservation_current
        if current >= cap:
            return [0, str(current), "0"]
        amount = desired
        remaining = cap - current
        if amount > remaining:
            amount = remaining
        if amount < 0:
            amount = 0
        if amount > 0:
            self.store[lease_key] = str(amount)
            reservation_current += amount
            self.store[key] = str(reservation_current)
            current = recorded + reservation_current
        return [1, str(current), str(amount)]

    def _release(self, keys, argv):
        key, lease_key = keys
        amount = self.store.get(lease_key)
        if amount is None:
            return 0
        if amount == "released":
            return 1
        current = float(self.store.get(key, "0")) - float(amount)
        if current <= 0:
            self.store.pop(key, None)
        else:
            self.store[key] = str(current)
        self.store[lease_key] = "released"
        return 1


async def test_redis_reservation_retries_same_lease_after_lost_response(monkeypatch):
    redis = _StatefulBudgetRedis()
    redis.fail_after_mutation_once = True
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)

    key = litellm_service._budget_key("tenant-a")
    lease_key = f"{key}:lease:request-1"

    reserved, current, amount = await litellm_service._reserve_budget_amount(
        key,
        cap=100.0,
        recorded_spend=0.0,
        reservation_id="request-1",
    )

    assert (reserved, current, amount) == (True, 1.0, 1.0)
    # First eval applied the reservation then lost its response; the retry hit
    # the "lease exists" branch and returned without touching the counter.
    assert len(redis.calls) == 2
    assert redis.calls[0][1] == redis.calls[1][1] == lease_key
    # The counter reflects exactly one increment despite the retry.
    assert float(redis.store[key]) == 1.0
    assert redis.store[lease_key] == "1.0"


async def test_redis_release_retries_idempotency_tombstone_after_lost_response(monkeypatch):
    reservation = litellm_service._BudgetReservation(
        key=litellm_service._budget_key("tenant-a"),
        amount=1.0,
        reservation_id="request-1",
    )
    redis = _StatefulBudgetRedis({reservation.key: "2.0", reservation.lease_key: "1.0"})
    redis.fail_after_mutation_once = True
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)

    released = await litellm_service._adjust_budget_counter_with_retry(reservation)

    assert released is True
    # First eval released the lease then lost its response; the retry hit the
    # 'released' tombstone branch and returned without decrementing again.
    assert len(redis.calls) == 2
    assert redis.calls[0][1] == redis.calls[1][1] == reservation.lease_key
    # The counter dropped by exactly one lease amount (2.0 -> 1.0), not twice.
    assert float(redis.store[reservation.key]) == 1.0
    assert redis.store[reservation.lease_key] == "released"


async def test_user_reserve_retry_exhaustion_releases_both_committed_leases(monkeypatch):
    redis = _StatefulBudgetRedis()
    tenant_key = litellm_service._budget_key("tenant-a")
    user_key = litellm_service._user_budget_key("tenant-a", _ALICE)
    redis.lose_reserve_responses_for.add(user_key)
    tenant_token = litellm_service._tenant_budget_reservations.set(())
    user_token = litellm_service._user_budget_reservations.set(())
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 25.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)
    _patch_recorded_spend(monkeypatch, {})
    try:
        with pytest.raises(RuntimeError, match="Redis budget reservation failed"):
            await check_and_reserve_tenant_capacity("tenant-a", context=SimpleNamespace(user_id=_ALICE))

        # The user reserve committed on its first attempt (lease set, counter
        # incremented) but every response was lost, so retries exhausted. The
        # rollback must release BOTH sides: counters return to zero (deleted)
        # and both leases carry the 'released' tombstone.
        assert tenant_key not in redis.store
        assert user_key not in redis.store
        tenant_leases = {k: v for k, v in redis.store.items() if k.startswith(f"{tenant_key}:lease:")}
        user_leases = {k: v for k, v in redis.store.items() if k.startswith(f"{user_key}:lease:")}
        assert list(tenant_leases.values()) == ["released"]
        assert list(user_leases.values()) == ["released"]
        assert litellm_service._tenant_budget_reservations.get() == ()
        assert litellm_service._user_budget_reservations.get() == ()
    finally:
        litellm_service._user_budget_reservations.reset(user_token)
        litellm_service._tenant_budget_reservations.reset(tenant_token)


async def test_redis_tenant_and_user_reservations_share_one_request_id(monkeypatch):
    class _Redis:
        def __init__(self) -> None:
            self.calls: list[tuple[int, tuple[object, ...]]] = []

        async def eval(self, _script, numkeys, *args):
            self.calls.append((numkeys, args))
            assert numkeys == 2
            return [1, "1.0", "1.0"]

    redis = _Redis()
    tenant_token = litellm_service._tenant_budget_reservations.set(())
    user_token = litellm_service._user_budget_reservations.set(())
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service, "LLM_BUDGET_RESERVATION_USD", 1.0)

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 25.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)
    _patch_recorded_spend(monkeypatch, {})
    try:
        await check_and_reserve_tenant_capacity(
            "tenant-a", context=SimpleNamespace(user_id=canonical_test_user_id("auth0|alice"))
        )

        assert len(redis.calls) == 2
        tenant_call, user_call = redis.calls
        assert tenant_call[0] == user_call[0] == 2
        assert tenant_call[1][0] == litellm_service._budget_key("tenant-a")
        assert user_call[1][0] == litellm_service._user_budget_key("tenant-a", _ALICE)
        tenant_reservation = litellm_service._tenant_budget_reservations.get()[0]
        user_reservation = litellm_service._user_budget_reservations.get()[0]
        assert tenant_reservation.reservation_id == user_reservation.reservation_id
        assert tenant_call[1][1] == tenant_reservation.lease_key
        assert user_call[1][1] == user_reservation.lease_key
    finally:
        litellm_service._user_budget_reservations.reset(user_token)
        litellm_service._tenant_budget_reservations.reset(tenant_token)


async def test_redis_combined_budget_reservation_user_rejection_does_not_reserve_tenant(monkeypatch):
    class _Redis:
        def __init__(self) -> None:
            self.release_calls = 0

        async def eval(self, script, numkeys, *args):
            assert numkeys == 2
            if "local amount = redis.call('GET', lease_key)" in script:
                self.release_calls += 1
                return 1
            if args[0] == litellm_service._user_budget_key("tenant-a", _ALICE):
                return [0, "25.0", "0"]
            return [1, "7.5", "1.0"]

    redis = _Redis()
    tenant_token = litellm_service._tenant_budget_reservations.set(())
    user_token = litellm_service._user_budget_reservations.set(())
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)

    async def _fake_tenant_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_user_cap(_tenant_id: str, _user_id: str) -> float | None:
        return 25.0

    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _fake_tenant_cap)
    monkeypatch.setattr(litellm_service, "_effective_user_budget_cap", _fake_user_cap)
    _patch_recorded_spend(monkeypatch, {})
    try:
        with pytest.raises(UserBudgetExceeded):
            await check_and_reserve_tenant_capacity(
                "tenant-a", context=SimpleNamespace(user_id=canonical_test_user_id("auth0|alice"))
            )

        assert litellm_service._tenant_budget_reservations.get() == ()
        assert litellm_service._user_budget_reservations.get() == ()
        assert redis.release_calls == 1
    finally:
        litellm_service._user_budget_reservations.reset(user_token)
        litellm_service._tenant_budget_reservations.reset(tenant_token)


async def test_redis_tenant_reservation_release_failure_does_not_fall_back_to_memory(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _FailingRedisAdjustmentClient())
    token = litellm_service._tenant_budget_reservations.set(
        (litellm_service._BudgetReservation(key=litellm_service._budget_key("tenant-a"), amount=1.0),)
    )

    try:
        with pytest.raises(RuntimeError, match="Budget reservation release retry exhausted"):
            await settle_tenant_budget_reservation("tenant-a")
    finally:
        litellm_service._tenant_budget_reservations.reset(token)

    assert spend == {}


async def test_redis_user_reservation_release_failure_does_not_fall_back_to_memory(monkeypatch):
    spend: dict[str, float] = {}
    monkeypatch.setattr(litellm_service, "_budget_reservation_balances", spend)
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: _FailingRedisAdjustmentClient())
    token = litellm_service._user_budget_reservations.set(
        (
            litellm_service._BudgetReservation(
                key=litellm_service._user_budget_key("tenant-a", canonical_test_user_id("auth0|alice")),
                amount=1.0,
            ),
        )
    )

    try:
        with pytest.raises(RuntimeError, match="Budget reservation release retry exhausted"):
            await settle_user_budget_reservation("tenant-a", _ALICE)
    finally:
        litellm_service._user_budget_reservations.reset(token)

    assert spend == {}


async def test_redis_ttl_failure_does_not_double_count_in_memory(monkeypatch):
    """Bugbot regression: a Redis `incr` that succeeds followed by an
    `expire`/`ttl` failure must NOT fall through to the in-memory counter.
    Falling through would commit two increments for one request and
    `_decrement_rate_limit_counter` only rolls back Redis, leaving the
    in-memory counter inflated until the window expired."""

    class _PartialRedis:
        def __init__(self) -> None:
            self.counts: dict[str, int] = {}

        async def incr(self, key: str) -> int:
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key]

        async def expire(self, _key: str, _ttl: int) -> None:
            raise RuntimeError("redis blip")

        async def ttl(self, _key: str) -> int:
            raise RuntimeError("redis blip")

        async def decr(self, key: str) -> int:
            self.counts[key] = self.counts.get(key, 0) - 1
            return self.counts[key]

        async def delete(self, key: str) -> None:
            self.counts.pop(key, None)

    redis = _PartialRedis()
    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: redis)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 10)

    await check_llm_rate_limit("tenant-a")

    tenant_key = litellm_service._rate_limit_key(scope="tenant", tenant_id="tenant-a")
    assert redis.counts[tenant_key] == 1
    # Crucial: the in-memory counter must NOT have been incremented.
    assert tenant_key not in litellm_service._rate_limit_counts


def test_budget_lock_prunes_unlocked_prior_month_keys():
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    old_key = "budget_reservation:tenant-a:2000-01"
    current_key = f"budget_reservation:tenant-a:{current_month}"
    litellm_service._budget_locks[old_key] = asyncio.Lock()

    current_lock = litellm_service._budget_lock(current_key)

    assert old_key not in litellm_service._budget_locks
    assert litellm_service._budget_locks[current_key] is current_lock


async def test_budget_lock_prune_keeps_locked_prior_month_keys():
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    old_key = "budget_reservation:tenant-a:2000-01"
    current_key = f"budget_reservation:tenant-a:{current_month}"
    old_lock = asyncio.Lock()
    await old_lock.acquire()
    litellm_service._budget_locks[old_key] = old_lock
    try:
        litellm_service._budget_lock(current_key)
    finally:
        old_lock.release()

    assert litellm_service._budget_locks[old_key] is old_lock


def test_budget_lock_map_is_bounded_by_lru(monkeypatch):
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    monkeypatch.setattr(litellm_service, "_BUDGET_LOCK_MAX_KEYS", 2)

    for index in range(3):
        litellm_service._budget_lock(f"budget_reservation:tenant-{index}:{current_month}")

    assert len(litellm_service._budget_locks) == 2
    assert f"budget_reservation:tenant-0:{current_month}" not in litellm_service._budget_locks
