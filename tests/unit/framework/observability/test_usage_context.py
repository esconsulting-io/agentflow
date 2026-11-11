"""Tests for usage attribution through the canonical principal ContextVar."""

from __future__ import annotations

import asyncio

import pytest

from framework.context.tool_context import current_auth_principal
from framework.identity.principal import AuthenticatedPrincipal, PrincipalRef, parse_canonical_principal_id
from framework.observability.usage_context import get_usage_principal_id, get_usage_principal_type
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _principal(user_id: str, *, kind: str = "human") -> AuthenticatedPrincipal:
    if user_id.startswith("afp:v1:"):
        identity = parse_canonical_principal_id(user_id)
    else:
        identity = PrincipalRef(
            provider="agentflow-test",
            issuer="https://identity.agentflow.test",
            subject=user_id,
            kind=kind,  # type: ignore[arg-type]
        )
    return authenticated_principal_fixture(identity=identity, credential_identity=identity, tenant_name="tenant-a")


def test_defaults_are_system_with_no_user() -> None:
    token = current_auth_principal.set(None)
    try:
        assert get_usage_principal_id() is None
        assert get_usage_principal_type() == "system"
    finally:
        current_auth_principal.reset(token)


def test_set_and_reset_restore_defaults() -> None:
    token = current_auth_principal.set(_principal(canonical_test_user_id("auth0|user-1")))
    assert get_usage_principal_id() == canonical_test_user_id("auth0|user-1")
    assert get_usage_principal_type() == "human"

    current_auth_principal.reset(token)
    assert get_usage_principal_id() is None
    assert get_usage_principal_type() == "system"


@pytest.mark.asyncio
async def test_isolation_between_concurrent_requests() -> None:
    observed: dict[str, tuple[str | None, str]] = {}

    async def simulate_request(
        name: str,
        principal: AuthenticatedPrincipal | None,
        start: asyncio.Event,
        finish: asyncio.Event,
    ) -> None:
        current_auth_principal.set(principal)
        start.set()
        await finish.wait()
        observed[name] = (get_usage_principal_id(), get_usage_principal_type())

    parent_token = current_auth_principal.set(None)
    try:
        start_a = asyncio.Event()
        start_b = asyncio.Event()
        finish = asyncio.Event()
        task_a = asyncio.create_task(
            simulate_request("a", _principal(canonical_test_user_id("auth0|user-A")), start_a, finish)
        )
        task_b = asyncio.create_task(simulate_request("b", _principal("svc-a", kind="service"), start_b, finish))

        await start_a.wait()
        await start_b.wait()
        finish.set()
        await asyncio.gather(task_a, task_b)

        assert observed["a"] == (canonical_test_user_id("auth0|user-A"), "human")
        assert observed["b"] == (canonical_test_user_id("svc-a", kind="service"), "service")
        assert get_usage_principal_id() is None
        assert get_usage_principal_type() == "system"
    finally:
        current_auth_principal.reset(parent_token)


@pytest.mark.asyncio
async def test_child_task_inherits_parent_snapshot_but_edits_are_local() -> None:
    token = current_auth_principal.set(_principal(canonical_test_user_id("auth0|parent")))

    async def child() -> tuple[str | None, str]:
        inherited = (get_usage_principal_id(), get_usage_principal_type())
        current_auth_principal.set(_principal("svc-child", kind="service"))
        return inherited

    try:
        inherited = await asyncio.create_task(child())
        assert inherited == (canonical_test_user_id("auth0|parent"), "human")
        assert get_usage_principal_id() == canonical_test_user_id("auth0|parent")
        assert get_usage_principal_type() == "human"
    finally:
        current_auth_principal.reset(token)


@pytest.mark.parametrize("provider", ["slack", "teams"])
def test_captured_bot_payer_survives_queue_reload_and_cannot_cross_tenants(provider):
    from datetime import datetime, timezone
    from uuid import uuid4

    from framework.billing.attempt_funding import AttemptFundingEvidence
    from framework.budget.context import budget_context_scope
    from framework.budget.providers import tenant_budget_context
    from framework.execution.runtime_budget_snapshot import require_runtime_budget_context
    from framework.slack.identity import slack_bot_identity
    from framework.teams.identity import teams_bot_identity

    make_identity = slack_bot_identity if provider == "slack" else teams_bot_identity
    bot = make_identity("tenant-a", uuid4()).user_id
    other_bot = make_identity("tenant-a", uuid4()).user_id
    context = tenant_budget_context("tenant-a").model_copy(update={"charged_principal_id": bot})
    restored = require_runtime_budget_context(
        {"budget_context": context.model_dump(mode="json", by_alias=True)}, owner="Slack job"
    )
    actor = _principal(canonical_test_user_id("requester"))
    token = current_auth_principal.set(actor)
    try:
        with budget_context_scope(context.model_copy(update={"charged_principal_id": other_bot})):
            assert get_usage_principal_id(budget_context=restored) == bot
            assert get_usage_principal_type(budget_context=restored) == "service"
            assert current_auth_principal.get().user_id == actor.user_id
        evidence = {
            "tenant_id": "tenant-a",
            "captured_at": datetime.now(timezone.utc),
            "context": restored,
            "user_id": bot,
            "principal_type": "service",
        }
        assert AttemptFundingEvidence(**evidence).user_id == bot
        for changes in ({"tenant_id": "tenant-b"}, {"user_id": other_bot}, {"principal_type": "human"}):
            with pytest.raises(ValueError, match="Charged chat bot identity"):
                AttemptFundingEvidence(**(evidence | changes))
    finally:
        current_auth_principal.reset(token)
