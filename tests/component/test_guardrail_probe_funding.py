"""The settings probe sends the runtime guardrail request through the shared model call, funded by the tenant."""

from contextlib import asynccontextmanager
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import litellm
import pytest

from agentflow_core.budget import contributions
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.config.settings import DEFAULT_GUARDRAIL_REQUEST_TIMEOUT
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database.connection import get_current_tenant, set_current_tenant
from agentflow_core.extensions.contributions import ExtensionContributionError
from agentflow_core.guardrails import catalog as guardrail_catalog, llm_evaluator, model_probe
from agentflow_core.guardrails.constants import GPT_OSS_SAFEGUARD_MODEL, GUARDRAIL_POLICY_NATIVE_MODELS
from agentflow_core.guardrails.definitions import load_guardrail_definitions
from agentflow_core.guardrails.parsing import build_policy_native_messages, build_structured_guardrail_messages
from agentflow_core.llm.billing import dispatch_admission
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import get_available_guardrail_model_ids
from agentflow_core.plugins.budget_context import BudgetContext, BudgetSubject, budget_context_scope

TENANT = "probe-funding-tenant"
MODEL = "openai/gpt-5.4-mini"
_CLEAR = {"state": 0, "label": "", "evidence": None, "triggered_guardrail_ids": []}


def _response(payload: object) -> SimpleNamespace:
    content = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason="stop")])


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
    contributions.restore_budget_contributions(replace(snapshot, primary_context_provider=None))
    credentials = AsyncMock(return_value=ResolvedLiteLLMCredentials({}))
    completion = AsyncMock(return_value=_response(_CLEAR))
    monkeypatch.setattr(
        model_probe, "get_tenant_llm_service", lambda: SimpleNamespace(resolve_litellm_credentials=credentials)
    )
    monkeypatch.setattr(
        llm_evaluator.ServiceRegistry, "get", lambda _name: SimpleNamespace(create_chat_completion=completion)
    )
    try:
        yield SimpleNamespace(credentials=credentials, completion=completion)
    finally:
        contributions.restore_budget_contributions(snapshot)
        set_current_tenant(previous_tenant)


async def _probe(model: str = MODEL) -> None:
    await model_probe.probe_guardrail_model(
        guardrail_id="pii_detection", model=model, tenant=TENANT, policy="Synthetic guardrail policy."
    )


@pytest.mark.parametrize("ambient_kind", ["none", "tenant", "account", "core_only"])
async def test_probe_funds_its_model_call_with_the_tenant_funder(probe_boundary, ambient_kind: str) -> None:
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
    with budget_context_scope(ambient):
        await _probe()
        usage_context = probe_boundary.completion.await_args.kwargs["context"]
        # The paid fence funds the attempt from this explicit context, whatever the ambient scope is.
        funded = dispatch_admission._budget_context_for_provider_attempt(usage_context)
    assert resolver.await_count == (0 if ambient_kind == "core_only" else 1)
    assert funded == expected
    if ambient_kind != "core_only":
        assert funded is expected
    assert funded.funder_subject.subject_type == "tenant"
    # The focused correction must not strip sealed foreground funding globally.
    sealed = _extension_context("account")
    with budget_context_scope(expected):
        assert dispatch_admission._budget_context_for_provider_attempt(LLMUsageContext(budget_context=sealed)) is sealed


@pytest.mark.parametrize("result", ["error", "none"])
async def test_probe_resolver_failure_stops_before_the_model_call(probe_boundary, result: str) -> None:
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
    probe_boundary.completion.assert_not_awaited()


@pytest.mark.parametrize("model", [MODEL, GPT_OSS_SAFEGUARD_MODEL])
@pytest.mark.parametrize(
    ("payload", "accepted"),
    [
        (_CLEAR, True),
        ({"state": 1, "label": "PII", "evidence": None, "triggered_guardrail_ids": ["pii_detection"]}, True),
        ({"state": -1, "label": "caution", "evidence": "x", "triggered_guardrail_ids": ["pii_detection"]}, True),
        ({"state": 2}, False),
        ({"state": True, "label": "", "evidence": None, "triggered_guardrail_ids": []}, False),
        ({"state": 1, "label": "PII", "evidence": None, "triggered_guardrail_ids": ["inactive"]}, False),
        ({"state": 0, "label": "", "evidence": None, "triggered_guardrail_ids": ["pii_detection"]}, False),
        ("not json", False),
    ],
)
async def test_probe_sends_the_runtime_request_and_validates_the_verdict(
    probe_boundary, model: str, payload: object, accepted: bool
) -> None:
    probe_boundary.completion.return_value = _response(payload)
    if accepted:
        await _probe(model)
    else:
        with pytest.raises(ValueError, match="returned an invalid probe verdict"):
            await _probe(model)

    request = probe_boundary.completion.await_args.kwargs
    assert request["messages"] == (
        build_policy_native_messages(
            guardrail_id="pii_detection", policy="Synthetic guardrail policy.", user_text=model_probe._PROBE_USER_TEXT
        )
        if model in GUARDRAIL_POLICY_NATIVE_MODELS
        else build_structured_guardrail_messages(
            policies={"pii_detection": "Synthetic guardrail policy."},
            content_stage="prompt",
            user_text=model_probe._PROBE_USER_TEXT,
        )
    )
    assert request["model"] == model
    assert request["tenant_id"] == TENANT
    assert request["allow_model_policy_fallback"] is False
    assert request["request_timeout"] == DEFAULT_GUARDRAIL_REQUEST_TIMEOUT
    assert request["response_format"]["type"] == "json_schema"
    probe_boundary.completion.assert_awaited_once()


@pytest.mark.parametrize(
    ("model", "reasoning", "max_tokens"),
    [
        ("gemini/gemini-3.5-flash-lite", ReasoningConfig(mode="effort", effort="minimal"), 1024),
        ("anthropic/claude-haiku-4-5-20251001", ReasoningConfig(mode="effort", effort="low"), 2048),
        ("xai/grok-3", ReasoningConfig(mode="disabled"), 1024),
    ],
)
async def test_structured_probe_uses_the_model_floor_and_leaves_room_for_the_verdict(
    probe_boundary, model: str, reasoning: ReasoningConfig, max_tokens: int
) -> None:
    await _probe(model)
    request = probe_boundary.completion.await_args.kwargs
    assert (request["reasoning"], request["max_tokens"]) == (reasoning, max_tokens)


async def test_byo_missing_key_fails_closed_before_the_model_call(probe_boundary) -> None:
    probe_boundary.credentials.side_effect = RuntimeError(
        "Tenant 'contoso' is configured to use custom API keys but no key was found for provider 'openai'."
    )
    with pytest.raises(ValueError, match="configured to use custom API keys"):
        await _probe()
    probe_boundary.completion.assert_not_awaited()


async def test_authentication_error_is_clear_and_redacts_provider_detail(probe_boundary) -> None:
    leaked_secret = "provider-credential-in-error"
    probe_boundary.completion.side_effect = litellm.exceptions.AuthenticationError(
        message=f"Invalid API key: {leaked_secret}", model=MODEL, llm_provider="openai"
    )
    with pytest.raises(ValueError, match="credentials were unavailable or rejected") as exc_info:
        await _probe()
    assert leaked_secret not in str(exc_info.value)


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
        instance_id=uuid4(),
        model=MODEL,
        default_model=MODEL,
        policy=definition.default_policy,
        default_policy=definition.default_policy,
        config=definition.default_config,
        default_config=definition.default_config,
        replacement_message=definition.default_replacement_message,
        default_replacement_message=definition.default_replacement_message,
        default_cadence=definition.cadence,
        check_every_n_messages=1,
        default_check_every_n_messages=1,
        on_violation="correct",
        default_on_violation="correct",
        available=True,
        customized=False,
        created_by_user_id=None,
        created_at=None,
        updated_at=None,
    )
    write = AsyncMock(return_value=row)
    commit = AsyncMock()

    @asynccontextmanager
    async def begin():
        # AsyncSession.begin(): the owned transaction commits when the block exits cleanly.
        yield
        await commit()

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(commit=commit, begin=begin)

    update = AsyncMock(return_value=row)
    db = SimpleNamespace(
        get_db_guardrail=AsyncMock(return_value=row),
        get_agent_guardrail_instance=AsyncMock(return_value=row),
        update_db_guardrail_settings_in_session=write,
        update_agent_guardrail_instance_in_session=update,
        assign_guardrail_in_session=AsyncMock(return_value=True),
        async_session_factory=session,
    )
    monkeypatch.setattr(guardrail_catalog, "GuardrailCatalogStore", lambda owner: owner)
    monkeypatch.setattr(guardrail_catalog, "AgentAssignmentStore", lambda owner: owner)
    monkeypatch.setattr(guardrail_catalog, "GuardrailAssignmentStore", lambda owner: owner)
    monkeypatch.setattr(guardrail_catalog, "get_database", AsyncMock(return_value=db))
    platform_policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openai"}),
        allowed_models=frozenset(),
        enabled_models=frozenset({MODEL}),
    )
    assert MODEL in get_available_guardrail_model_ids(platform_policy)
    monkeypatch.setattr(
        guardrail_catalog,
        "get_tenant_llm_service",
        lambda: SimpleNamespace(get_model_policy=AsyncMock(return_value=platform_policy)),
    )
    resolver = AsyncMock(side_effect=RuntimeError("configured funding resolver unavailable"))
    contributions.register_budget_primary_context_provider(resolver)
    settings = guardrail_catalog.GuardrailInstanceSettings(
        policy=definition.default_policy + (" Changed policy." if changed else ""),
        model=MODEL,
        config=definition.default_config,
        cadence=definition.cadence,
        check_every_n_messages=1,
        on_violation="correct",
        replacement_message=definition.default_replacement_message,
    )

    async def save():
        if target == "tenant":
            return await guardrail_catalog.set_guardrail_setting(
                definition.slug,
                policy=settings.policy,
                model=settings.model,
                config=settings.config,
                cadence=settings.cadence,
                check_every_n_messages=settings.check_every_n_messages,
                on_violation=settings.on_violation,
                replacement_message=settings.replacement_message,
                available=None,
                updated_by="probe-test-actor",
            )
        return await guardrail_catalog.assign_agent_guardrail(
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
            commit.assert_awaited_once()
    probe_boundary.credentials.assert_not_awaited()
    probe_boundary.completion.assert_not_awaited()
