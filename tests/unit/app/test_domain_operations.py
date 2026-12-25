"""Expected service failures retain their public status without framework HTTP errors."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agentflow_core.agent_chat_error_classifier import enrich_error_info
from agentflow_core.app import agent_lab_job_admission
from agentflow_core.domain_errors import DomainOperationError
from agentflow_core.workers import agent_lab_dispatch_jobs
from tests.fixtures.principals import authenticated_principal_fixture


async def test_lab_capacity_and_conflicting_intake_keep_http_contract_without_claiming(monkeypatch):
    principal = authenticated_principal_fixture(user_id="domain-lab", tenant_name="domain-tenant")
    session = object()
    claim = AsyncMock()
    monkeypatch.setattr(agent_lab_dispatch_jobs, "claim_job_in_session", claim)
    monkeypatch.setattr(
        agent_lab_dispatch_jobs,
        "get_batch_job_background_capacity",
        lambda: SimpleNamespace(
            try_acquire=lambda **_kwargs: None,
        ),
    )
    with pytest.raises(HTTPException) as capacity:
        await agent_lab_job_admission.claim_lane_in_session(
            session, tenant_id=principal.tenant_name, job_id="pending", request_claims=[]
        )
    assert (capacity.value.status_code, capacity.value.detail) == (
        429,
        "Agent Lab is at execution capacity. Retry the action shortly.",
    )
    denial = capacity.value.__cause__
    assert isinstance(denial, DomainOperationError) and denial.reason == "capacity"
    info = denial.to_error_info().model_dump()
    assert enrich_error_info(info)["error_category"] == "agent_rate_limit"
    assert enrich_error_info(info)["retryable"] is True
    claim.assert_not_awaited()
    create = AsyncMock(return_value={"metadata": {"config": {"session_id": "another-session"}}, "status": "queued"})
    monkeypatch.setattr(agent_lab_dispatch_jobs, "create_job_in_session", create)
    with pytest.raises(HTTPException) as conflict:
        await agent_lab_job_admission.enqueue_lane_in_session(
            session,
            principal=principal,
            session_id="owned",
            summary_id="summary",
            candidate_id="candidate",
            conversation_id="lane",
            message_id="message",
            dispatch_fingerprint="fingerprint",
            request_claims=[],
        )
    assert (conflict.value.status_code, conflict.value.detail) == (
        409,
        "Existing Lab dispatch belongs to a different recorded configuration",
    )
    assert conflict.value.__cause__.reason == "conflict"
    claim.assert_not_awaited()


async def test_teams_profile_authority_failure_keeps_http_503_without_provider_diagnostics(monkeypatch):
    import httpx

    from agentflow_core.app.teams_operations import current_user_email
    from agentflow_core.teams import identity
    from agentflow_core.utils.principal_ref import PrincipalRef

    principal_identity = PrincipalRef(
        provider="auth0", issuer="https://identity.example.test/", subject="member", kind="human"
    )
    principal = authenticated_principal_fixture(identity=principal_identity, tenant_name="domain-tenant")
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        identity,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: real_client(
                **kwargs,
                transport=httpx.MockTransport(lambda _request: httpx.Response(503, text="private-provider-diagnostic")),
            ),
            HTTPError=httpx.HTTPError,
        ),
    )
    with pytest.raises(HTTPException) as unavailable:
        await current_user_email(principal, "synthetic-bearer-never-transmitted")
    assert (unavailable.value.status_code, unavailable.value.detail) == (
        503,
        "Your account email could not be verified. Please try connecting again.",
    )
    assert unavailable.value.__cause__.reason == "unavailable"
    info = unavailable.value.__cause__.to_error_info().model_dump()
    assert enrich_error_info(info)["retryable"] is True
    assert "private-provider-diagnostic" not in str(info)
