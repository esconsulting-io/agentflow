"""Metadata egress and availability cannot borrow another reset generation."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.evals.context import (
    EvalEnvironmentAttemptBinding,
    eval_attempt_binding_scope,
    eval_environment_prompt_catalog_scope,
    eval_environment_scope,
    guard_business_egress,
    verified_metadata_egress_scope,
)
from framework.exceptions import ToolError
from framework.extensions.eval_environments import (
    EvalEnvironmentAttemptRequest,
    EvalEnvironmentAttemptResources,
    EvalEnvironmentContribution,
    EvalEnvironmentError,
    eval_environment_registry,
)
from framework.integrations import availability, shared_grants
from framework.integrations.shared_provider import SharedIntegrationGrantRequirement, SharedIntegrationSubject

pytestmark = [pytest.mark.core, pytest.mark.mock_only]


@pytest.fixture
def binding(tmp_path, monkeypatch):
    root = tmp_path / "metadata_scope"
    root.mkdir()
    (root / "ENVIRONMENT.json").write_text("{}")
    monkeypatch.setattr(eval_environment_registry, "_environments", {})
    monkeypatch.setattr(eval_environment_registry, "_datasets", {})
    state = {"subject": SharedIntegrationSubject("business_namespace", "synthetic_actor")}

    async def resolve(request, resources):
        assert request.owner_user_id == "human_owner"
        assert resources.lease_id == "lease"
        return state["subject"]

    eval_environment_registry.register(
        EvalEnvironmentContribution(
            name="metadata_scope",
            environment_root=root,
            prepare_attempt=lambda _request: None,
            verify_attempt=AsyncMock(return_value=None),
            resolve_metadata_subject=resolve,
        )
    )
    attempt = EvalEnvironmentAttemptBinding(
        EvalEnvironmentAttemptRequest("metadata_scope", "tenant", "human_owner", "agent", "run", "attempt"),
        EvalEnvironmentAttemptResources((), "lease", 1),
    )
    return attempt, state


async def test_inherited_request_cache_does_not_reuse_prior_generation(binding, monkeypatch):
    attempt, _ = binding
    cache = {}
    monkeypatch.setattr(availability, "ensure_request_cache", lambda: cache)
    resolver = AsyncMock(side_effect=[True, False])
    with eval_attempt_binding_scope(attempt):
        assert await availability.resolve_request_cached_integration_availability(
            ("integration", "tenant", "provider"), resolver
        )
        assert await availability.resolve_request_cached_integration_availability(
            ("integration", "tenant", "provider"), resolver
        )
    next_attempt = replace(attempt, resources=replace(attempt.resources, generation=2))
    with eval_attempt_binding_scope(next_attempt):
        assert not await availability.resolve_request_cached_integration_availability(
            ("integration", "tenant", "provider"), resolver
        )
    assert resolver.await_count == 2


async def test_metadata_producer_projects_business_subject_without_changing_owner(binding, monkeypatch):
    attempt, _ = binding
    monkeypatch.setattr(shared_grants, "get_effective_user_subject", lambda: "human_owner")
    monkeypatch.setattr(shared_grants, "get_tenant_id", lambda: "tenant")
    provider = SimpleNamespace(resolve_grants=AsyncMock(return_value=SimpleNamespace(grants=())))
    monkeypatch.setattr(shared_grants, "require_shared_integration_provider", lambda: provider)
    requirement = (SharedIntegrationGrantRequirement("provider", ("read",)),)
    with eval_attempt_binding_scope(attempt):
        await shared_grants.resolve_shared_integration_grants(requirement)
        assert attempt.request.owner_user_id == "human_owner"
    assert provider.resolve_grants.call_args.args[0].subject == SharedIntegrationSubject(
        "business_namespace", "synthetic_actor"
    )
    await shared_grants.resolve_shared_integration_grants(requirement)
    assert provider.resolve_grants.call_args.args[0].subject == SharedIntegrationSubject("tenant", "human_owner")


async def test_invalid_private_metadata_subject_rejects_before_egress(binding, monkeypatch):
    attempt, state = binding
    state["subject"] = SharedIntegrationSubject(None, " actor ")
    monkeypatch.setattr(shared_grants, "get_effective_user_subject", lambda: "human_owner")
    provider = SimpleNamespace(resolve_grants=AsyncMock())
    monkeypatch.setattr(shared_grants, "require_shared_integration_provider", lambda: provider)
    with eval_attempt_binding_scope(attempt), pytest.raises(EvalEnvironmentError, match="exact tenant and user"):
        await shared_grants.resolve_shared_integration_grants(
            (SharedIntegrationGrantRequirement("provider", ("read",)),)
        )
    provider.resolve_grants.assert_not_called()


async def test_private_metadata_cannot_project_onto_unowned_rest_transport(binding, monkeypatch):
    attempt, _ = binding
    monkeypatch.setattr(shared_grants, "get_effective_user_subject", lambda: "human_owner")
    monkeypatch.setattr(shared_grants, "get_bearer_token", lambda: "fixture-token")
    transport = AsyncMock()
    monkeypatch.setattr(shared_grants, "execute_shared_integration_rest_json", transport)
    with eval_attempt_binding_scope(attempt), pytest.raises(EvalEnvironmentError, match="owned GraphQL"):
        await shared_grants.resolve_shared_integration_grants(
            (SharedIntegrationGrantRequirement("provider", ("read",)),), transport="rest"
        )
    transport.assert_not_called()


async def test_unbound_private_metadata_cannot_fall_back_to_human_subject(binding, monkeypatch):
    attempt, _ = binding
    monkeypatch.setattr(shared_grants, "get_effective_user_subject", lambda: "human_owner")
    provider = SimpleNamespace(resolve_grants=AsyncMock())
    monkeypatch.setattr(shared_grants, "require_shared_integration_provider", lambda: provider)
    with (
        eval_environment_scope(attempt.request.eval_environment),
        pytest.raises(EvalEnvironmentError, match="requires an active attempt binding"),
    ):
        await shared_grants.resolve_shared_integration_grants(
            (SharedIntegrationGrantRequirement("provider", ("read",)),)
        )
    provider.resolve_grants.assert_not_called()


async def test_verified_metadata_permission_is_exact_and_cannot_escape_its_binding(binding):
    attempt, _ = binding
    with eval_attempt_binding_scope(attempt), eval_environment_scope(attempt.request.eval_environment):
        with pytest.raises(ToolError, match="unmocked eval tool"):
            guard_business_egress(boundary="graphql_client", operation="GrantRead")
        async with verified_metadata_egress_scope(boundary="graphql_client", operation="GrantRead"):
            guard_business_egress(boundary="graphql_client", operation="GrantRead")
            for boundary, operation in [("graphql_client", "TaskWrite"), ("rest", "GrantRead")]:
                with pytest.raises(ToolError, match="unmocked eval tool"):
                    guard_business_egress(boundary=boundary, operation=operation)
            with (
                eval_environment_prompt_catalog_scope(attempt.request.eval_environment),
                pytest.raises(ToolError, match="unmocked eval tool"),
            ):
                guard_business_egress(boundary="graphql_client", operation="GrantRead")
            changed = replace(attempt, resources=replace(attempt.resources, generation=2))
            with eval_attempt_binding_scope(changed), pytest.raises(ToolError, match="unmocked eval tool"):
                guard_business_egress(boundary="graphql_client", operation="GrantRead")
            with (
                eval_attempt_binding_scope(None),
                eval_environment_scope(None),
                pytest.raises(ToolError, match="unmocked eval tool"),
            ):
                guard_business_egress(boundary="graphql_client", operation="GrantRead")
        with pytest.raises(ToolError, match="unmocked eval tool"):
            guard_business_egress(boundary="graphql_client", operation="GrantRead")


async def test_metadata_verification_failure_prevents_permission(binding):
    attempt, _ = binding
    contribution = eval_environment_registry.require(attempt.request.eval_environment)
    contribution.verify_attempt.side_effect = EvalEnvironmentError("stale generation")
    transport = AsyncMock()
    with eval_attempt_binding_scope(attempt), eval_environment_scope(attempt.request.eval_environment):
        with pytest.raises(EvalEnvironmentError, match="stale generation"):
            async with verified_metadata_egress_scope(boundary="graphql_client", operation="GrantRead"):
                await transport()
        with pytest.raises(ToolError, match="unmocked eval tool"):
            guard_business_egress(boundary="graphql_client", operation="GrantRead")
    transport.assert_not_called()
