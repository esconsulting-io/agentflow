"""Budget scope is snapshotted with queued work, and legacy work fails closed."""

import pytest

from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.context.tool_context import build_internal_proxy_principal
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.utils.principal_ref import canonical_principal_id


def test_queued_job_requires_a_valid_budget_snapshot() -> None:
    context = tenant_budget_context("tenant-a")

    assert (
        require_runtime_budget_context(
            {"budget_context": context.model_dump(mode="json", by_alias=True)}, owner="test job"
        )
        == context
    )
    with pytest.raises(ValueError, match="legacy queued work cannot run safely"):
        require_runtime_budget_context({}, owner="test job")
    with pytest.raises(ValueError, match="no valid trusted budget_context"):
        require_runtime_budget_context({"budget_context": {"provider": "tenant"}}, owner="test job")


def test_internal_proxy_principal_keeps_the_queued_funding_scope() -> None:
    context = tenant_budget_context("funding-tenant")

    principal = build_internal_proxy_principal(
        tenant_id="tenant-a",
        user_id=canonical_principal_id(
            provider="auth0",
            issuer="https://tenant.auth0.test",
            subject="user-a",
            kind="human",
        ),
        runtime_budget_context=context,
    )

    assert principal.runtime_budget_context is context
    assert principal.runtime_budget_context.funder_subject.subject_id == context.funder_subject.subject_id
