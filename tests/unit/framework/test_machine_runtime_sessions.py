"""Trusted extension input rejects missing authority before any issuance."""

from pydantic import ValidationError
import pytest

from framework.extensions import MachineRuntimeSessionRequest, PrincipalRef
from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def machine_request(**changes):
    values = {
        "identity": PrincipalRef(
            provider="auth0", issuer="https://issuer.test", subject="client@clients", kind="service"
        ),
        "tenant_name": "runtime_tenant",
        "scope_path": ScopePath(
            segments=(
                ScopeOption(
                    ref=ScopeRef(provider="directory", scope_type="account", scope_id="one"), display_name="One"
                ),
            )
        ),
        "grants": ("agentflow:conversations",),
        "lifetime_seconds": 600,
        "client_id": "client",
    }
    values.update(changes)
    return MachineRuntimeSessionRequest(**values)


@pytest.mark.parametrize(
    "changes",
    [
        {"grants": ()},
        {"grants": (" ",)},
        {"grants": ("agentflow:conversations agentflow:admin",)},
        {"lifetime_seconds": 0},
        {"lifetime_seconds": -1},
        {"lifetime_seconds": True},
        {"scope_path": None},
        {"tenant_name": "../tenant"},
        {"tenant_name": "Runtime_Tenant"},
        {"identity": PrincipalRef(provider="auth0", issuer="https://issuer.test", subject="human", kind="human")},
    ],
)
def test_machine_input_rejects_missing_or_malformed_authority(changes):
    with pytest.raises(ValidationError):
        machine_request(**changes)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["partition", "tenant", "database", "config", "budget", "persistence"])
async def test_machine_issuance_fails_closed_before_signing(monkeypatch, failure):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, Mock

    from framework.budget.providers import tenant_budget_context
    from framework.extensions import RuntimeSessionError, issue_machine_runtime_session
    from framework.services import runtime_session_service as service
    from framework.services.scoped_config_effective_service import EffectiveScopedConfig

    request = machine_request()
    monkeypatch.setattr(service.config_settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", failure != "partition")
    config = EffectiveScopedConfig(
        provider="directory",
        path=(request.scope_path.leaf,),
        config={},
        sources=(),
        resource_bindings=(),
        effective_resource_bindings=(),
        resource_binding_sources=(),
    )
    monkeypatch.setattr(
        service.ScopedConfigEffectiveService,
        "get_effective_config",
        AsyncMock(return_value=None if failure == "config" else config),
    )

    @asynccontextmanager
    async def unavailable_tenant(_tenant):
        raise ConnectionError("tenant acquisition failed")
        yield  # pragma: no cover

    if failure == "tenant":
        monkeypatch.setattr(service, "tenant_context", unavailable_tenant)
    monkeypatch.setattr(
        service,
        "get_database",
        AsyncMock(side_effect=ConnectionError("database unavailable") if failure == "database" else None),
    )
    monkeypatch.setattr(service, "list_unbound_knowledge_base_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        service,
        "resolve_budget_context",
        AsyncMock(return_value=None if failure == "budget" else tenant_budget_context("runtime_tenant")),
    )
    persist = AsyncMock(side_effect=RuntimeError("storage unavailable"))
    monkeypatch.setattr(service, "_persist_runtime_snapshot", persist)
    encode = Mock(side_effect=AssertionError("must not issue a token"))
    monkeypatch.setattr(service.jwt, "encode", encode)
    expected = {
        "partition": "Machine sessions require active scope partition enforcement.",
        "tenant": "Runtime context resolution is temporarily unavailable.",
        "database": "Runtime scoped policy could not be resolved.",
        "config": "Runtime scoped policy could not be resolved.",
        "budget": "Runtime budget context could not be resolved.",
        "persistence": "Runtime session issuance is temporarily unavailable.",
    }
    with pytest.raises(RuntimeSessionError) as caught:
        await issue_machine_runtime_session(request)
    assert caught.value.status_code == 503
    assert caught.value.detail == expected[failure]
    encode.assert_not_called()
    assert persist.await_count == (1 if failure == "persistence" else 0)


@pytest.mark.parametrize("invalid", ["ancestry", "disabled", "provider_case"])
def test_machine_input_requires_canonical_authorized_scope_path(invalid):
    request = machine_request()
    ref = request.scope_path.leaf
    root = ScopeOption(ref=ScopeRef(provider=ref.provider, scope_type="root", scope_id="root"), display_name="Root")
    leaf = ScopeOption(ref=ref, display_name="Leaf", parent_ref=root.ref, disabled=invalid == "disabled")
    if invalid == "ancestry":
        leaf = leaf.model_copy(update={"parent_ref": None})
    if invalid == "provider_case":
        ref = ScopeRef(provider="DIRECTORY", scope_type="account", scope_id="one")
        path = ScopePath(segments=(ScopeOption(ref=ref, display_name="One"),))
    else:
        path = ScopePath(segments=(root, leaf))
    with pytest.raises(ValidationError):
        machine_request(scope_path=path)
