"""Tenant-owned probes must use the configured funder before paid dispatch."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from framework.budget import funder_first_use, funder_runtime
from framework.budget.context import BudgetContext, BudgetSubject, budget_context_scope
from framework.budget.funder_authority import AuthorityUnavailable
from framework.budget.providers import tenant_budget_context
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.extensions import budget_context as contributions
from framework.extensions.contributions import ExtensionContributionError
from framework.guardrails import model_probe
from framework.guardrails.definitions import load_guardrail_definitions
from framework.llm import litellm_service as paid
from framework.observability.usage_context import LLMUsageContext
from framework.services import tenant_config_service
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials

pytestmark = pytest.mark.component
TENANT = "probe-funding-tenant"
MODEL = "openai/gpt-5.4-mini"


def _extension_context(subject_type: str) -> BudgetContext:
    subject = BudgetSubject(provider="extension", subject_type=subject_type, subject_id=TENANT)
    return BudgetContext(
        provider="extension",
        funder_subject=subject,
        attribution_subject=subject,
        policy_template_id=f"extension-{subject_type}",
        enabled_guardrail_kinds=(),
    )


@pytest.fixture
def probe_boundary(monkeypatch: pytest.MonkeyPatch):
    previous_tenant = get_current_tenant()
    set_current_tenant(TENANT)
    snapshot = contributions.snapshot_budget_contributions()
    contributions.budget_primary_context_provider_registry.restore(None)
    credentials = AsyncMock(return_value=ResolvedLiteLLMCredentials({}))
    completion = AsyncMock()
    failure = AsyncMock(return_value=True)
    fence = AsyncMock(side_effect=AuthorityUnavailable("offline funding fence stopped before external I/O"))
    capacity = AsyncMock(wraps=paid.check_and_reserve_tenant_capacity)
    release = AsyncMock(wraps=paid._release_budget_reservation_bundle)
    monkeypatch.setattr(
        model_probe, "get_tenant_llm_service", lambda: SimpleNamespace(resolve_litellm_credentials=credentials)
    )
    monkeypatch.setattr(model_probe, "install_shared_http_client", lambda _litellm: None)
    monkeypatch.setattr(model_probe.litellm, "acompletion", completion)
    monkeypatch.setattr(model_probe, "record_provider_attempt_failure", failure)
    monkeypatch.setattr(model_probe, "check_and_reserve_tenant_capacity", capacity)
    monkeypatch.setattr(model_probe, "_release_budget_reservation_bundle", release)
    monkeypatch.setattr(paid, "_check_llm_rate_limit_for_user", AsyncMock())
    monkeypatch.setattr(funder_first_use, "ensure_runtime_fence", fence)
    monkeypatch.setattr(
        model_probe,
        "capture_provider_charge_plan",
        AsyncMock(
            return_value=paid.ProviderChargePlan(
                installation_id="probe-installation",
                billing_scope_id="probe-billing-scope",
                credential_version_id="probe-credential-version",
                provider="openai",
                operation="chat_completion",
                effective_at=datetime(2026, 10, 29, tzinfo=timezone.utc),
                request_dimensions={},
            )
        ),
    )
    monkeypatch.setattr(funder_runtime, "runtime_authority", lambda: object())
    monkeypatch.setattr(funder_runtime, "recover_runtime_authority", AsyncMock(return_value=object()))
    try:
        yield SimpleNamespace(
            credentials=credentials,
            completion=completion,
            failure=failure,
            capacity=capacity,
            release=release,
            fence=fence,
        )
    finally:
        contributions.restore_budget_contributions(snapshot)
        set_current_tenant(previous_tenant)


async def _probe() -> None:
    await model_probe.probe_guardrail_model(
        guardrail_id="pii_detection", model=MODEL, tenant=TENANT, policy="Synthetic guardrail policy."
    )


@pytest.mark.parametrize("ambient_kind", ["none", "tenant", "account", "core_only"])
async def test_probe_resolves_tenant_funder_at_real_paid_fence(probe_boundary, ambient_kind: str) -> None:
    expected = tenant_budget_context(TENANT) if ambient_kind == "core_only" else _extension_context("tenant")

    async def resolve(*, principal, tenant_name, scope_path):
        assert principal.principal_type == "service"
        assert principal.tenant_name == tenant_name == TENANT
        assert principal.asserted_scope is None
        assert scope_path is None  # This work belongs to the tenant, never the selected account.
        return expected

    resolver = AsyncMock(side_effect=resolve)
    if ambient_kind != "core_only":
        contributions.register_budget_primary_context_provider(resolver)
    ambient = (
        None if ambient_kind == "none" else _extension_context("tenant" if ambient_kind == "tenant" else "account")
    )
    with (
        budget_context_scope(ambient),
        pytest.raises(paid.BudgetEnforcementUnavailable, match="offline funding fence stopped"),
    ):
        await _probe()
    assert resolver.await_count == (0 if ambient_kind == "core_only" else 1)
    probe_boundary.fence.assert_awaited_once()
    actual = probe_boundary.fence.await_args.kwargs["context"]
    assert actual == expected
    if ambient_kind != "core_only":
        assert actual is expected
    assert actual.funder_subject.subject_type == "tenant"
    assert probe_boundary.capacity.await_args.kwargs["context"].budget_context is actual
    assert probe_boundary.failure.await_args.kwargs["context"].budget_context is actual
    assert probe_boundary.failure.await_args.kwargs["provider_started"] is False
    probe_boundary.completion.assert_not_awaited()
    probe_boundary.release.assert_awaited_once()
    assert probe_boundary.release.await_args.args[0] is probe_boundary.failure.await_args.kwargs["budget_reservations"]
    # The focused correction must not strip sealed foreground funding globally.
    sealed = _extension_context("account")
    with budget_context_scope(expected):
        assert paid._budget_context_for_provider_attempt(LLMUsageContext(budget_context=sealed)) is sealed


@pytest.mark.parametrize("result", ["error", "none"])
async def test_probe_resolver_failure_stops_before_paid_work(probe_boundary, result: str) -> None:
    resolver = AsyncMock(
        side_effect=RuntimeError("configured funding resolver unavailable") if result == "error" else None,
        return_value=None,
    )
    contributions.register_budget_primary_context_provider(resolver)
    expected_error = RuntimeError if result == "error" else ExtensionContributionError
    message = "configured funding resolver unavailable" if result == "error" else "did not resolve a context"
    with budget_context_scope(_extension_context("account")), pytest.raises(expected_error, match=message):
        await _probe()
    resolver.assert_awaited_once()
    probe_boundary.credentials.assert_not_awaited()
    probe_boundary.capacity.assert_not_awaited()
    probe_boundary.fence.assert_not_awaited()
    probe_boundary.completion.assert_not_awaited()
    probe_boundary.failure.assert_not_awaited()
    probe_boundary.release.assert_not_awaited()


@pytest.mark.parametrize("provider_failure", [False, True])
async def test_extension_priced_probe_keeps_funding_and_prices_through_settlement(
    monkeypatch: pytest.MonkeyPatch, probe_boundary, provider_failure: bool
) -> None:
    # Relocated/strengthened existing pricing regression: settlement is the
    # additional boundary, not a second assertion of the paid-fence selector.
    expected = _extension_context("tenant")
    contributions.register_budget_primary_context_provider(AsyncMock(return_value=expected))
    charge_plan = paid.ProviderChargePlan(
        installation_id="probe-installation",
        billing_scope_id="probe-billing-scope",
        credential_version_id="probe-credential-version",
        provider="bedrock",
        operation="chat_completion",
        effective_at=datetime(2026, 10, 29, tzinfo=timezone.utc),
        request_dimensions={},
        pricing_authority="extension_model_spec",
        requires_price_snapshot=True,
    )
    capture = AsyncMock(return_value=charge_plan)
    arm = AsyncMock(return_value=SimpleNamespace())
    success = AsyncMock(return_value=True)
    monkeypatch.setattr(model_probe, "capture_provider_charge_plan", capture)
    monkeypatch.setattr(model_probe, "arm_provider_dispatch_accounting", arm)
    monkeypatch.setattr(model_probe, "record_raw_chat_completion_usage", success)
    probe_boundary.credentials.return_value = ResolvedLiteLLMCredentials(
        {"aws_region_name": "us-west-2", "aws_access_key_id": "AKIATEST", "aws_secret_access_key": "secret-test"}
    )
    probe_boundary.completion.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content='{"state":0,"label":"","evidence":"","triggered_guardrail_ids":[]}')
            )
        ]
    )
    if provider_failure:
        probe_boundary.completion.side_effect = RuntimeError("synthetic provider failure")

    async def run():
        await model_probe.probe_guardrail_model(
            guardrail_id="pii_detection",
            model="bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
            tenant=TENANT,
            policy="Synthetic policy.",
        )

    with budget_context_scope(_extension_context("account")):
        if provider_failure:
            with pytest.raises(RuntimeError, match="synthetic provider failure"):
                await run()
            accounting = probe_boundary.failure
            success.assert_not_awaited()
        else:
            await run()
            accounting = success
            probe_boundary.failure.assert_not_awaited()
    assert capture.await_args.kwargs["tenant_id"] == TENANT
    # The probe places no cache_control marker, so no TTL is attributed.
    assert capture.await_args.kwargs["requested_cache_write_ttl"] is None
    assert "reservation_amount" not in probe_boundary.capacity.await_args.kwargs
    assert arm.await_args.kwargs["charge_plan"] is charge_plan
    assert probe_boundary.capacity.await_args.kwargs["context"].budget_context is expected
    assert arm.await_args.kwargs["context"].budget_context is expected
    accounting.assert_awaited_once()
    assert accounting.await_args.kwargs["context"] is arm.await_args.kwargs["context"]
    assert accounting.await_args.kwargs["provider_dispatch_attempt"] is arm.return_value
    probe_boundary.release.assert_awaited_once()
    assert probe_boundary.release.await_args.args[0] is arm.await_args.kwargs["budget_reservations"]
    probe_boundary.completion.assert_awaited_once()
    probe_boundary.fence.assert_not_awaited()  # This case isolates settlement; the case above owns real admission.


@pytest.mark.parametrize("target", ["tenant", "agent"])
@pytest.mark.parametrize("changed", [False, True])
async def test_settings_save_only_resolves_probe_funding_for_changed_model_or_policy(
    monkeypatch: pytest.MonkeyPatch, probe_boundary, target: str, changed: bool
) -> None:
    definition = next(item for item in load_guardrail_definitions() if item.slug == "pii_detection")
    row = {
        key: getattr(definition, key)
        for key in ("label", "description", "stage", "execution_mode", "evaluator_type", "cadence")
    }
    row.update(
        id=str(uuid4()),
        slug=definition.slug,
        guardrail_slug=definition.slug,
        instance_id=uuid4(),
        model=MODEL,
        default_model=MODEL,
        policy=definition.default_policy,
        default_policy=definition.default_policy,
        config=definition.default_config,
        default_config=definition.default_config,
        replacement_message=definition.default_replacement_message,
        default_replacement_message=definition.default_replacement_message,
        enabled=True,
        default_enabled=True,
        available_in_catalog=True,
        is_custom=False,
        created_at=None,
        updated_at=None,
    )
    write = AsyncMock(return_value=SimpleNamespace(fetchone=lambda: SimpleNamespace(_mapping=row)))
    commit = AsyncMock()

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(execute=write, commit=commit)

    update = AsyncMock(return_value=row)
    db = SimpleNamespace(
        get_db_guardrail=AsyncMock(return_value=row),
        get_agent_guardrail_instance=AsyncMock(return_value=row),
        update_agent_guardrail_instance=update,
        assign_guardrail=AsyncMock(return_value=True),
        async_session_factory=session,
    )
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(tenant_config_service, "_get_available_guardrail_models", AsyncMock(return_value=(MODEL,)))
    resolver = AsyncMock(side_effect=RuntimeError("configured funding resolver unavailable"))
    contributions.register_budget_primary_context_provider(resolver)
    settings = tenant_config_service.GuardrailInstanceSettings(
        policy=definition.default_policy + (" Changed policy." if changed else ""),
        model=MODEL,
        config=definition.default_config,
        cadence=definition.cadence,
        replacement_message=definition.default_replacement_message,
    )

    async def save():
        if target == "tenant":
            return await tenant_config_service.set_guardrail_setting(
                definition.slug,
                policy=settings.policy,
                model=settings.model,
                config=settings.config,
                cadence=settings.cadence,
                replacement_message=settings.replacement_message,
                updated_by="probe-test-actor",
            )
        return await tenant_config_service.assign_agent_guardrail(
            str(uuid4()), definition.slug, settings=settings, updated_by="probe-test-actor"
        )

    if changed:
        with pytest.raises(RuntimeError, match="configured funding resolver unavailable"):
            await save()
        resolver.assert_awaited_once()
        write.assert_not_awaited()
        update.assert_not_awaited()
        commit.assert_not_awaited()
    else:
        saved = await save()
        if target == "tenant":
            assert saved is not None
            assert saved["policy"] == definition.default_policy
            assert saved["model"] == MODEL
        resolver.assert_not_awaited()
        if target == "tenant":
            write.assert_awaited_once()
            commit.assert_awaited_once()
            update.assert_not_awaited()
        else:
            update.assert_awaited_once()
            write.assert_not_awaited()
    probe_boundary.credentials.assert_not_awaited()
    probe_boundary.capacity.assert_not_awaited()
    probe_boundary.completion.assert_not_awaited()
