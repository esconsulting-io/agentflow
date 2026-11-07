"""Malformed/misattributed historical labels never become a person's identity."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from pydantic import ValidationError
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from framework.identity.display import ProfileObservation, authenticated_profile_observation
from framework.identity.display_backfill import backfill_profile_page
from framework.identity.principal import DelegatedActor, PrincipalRef
from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = pytest.mark.unit


async def test_ledger_actor_labels_are_not_accepted_as_identity_profile_evidence():
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: []))
    with pytest.raises(ValueError, match="Unsupported principal profile backfill source"):
        await backfill_profile_page(session, tenant_name="profiles", source="llm_usage_events")
    session.execute.assert_not_awaited()


def test_runtime_requests_cannot_reassert_an_old_snapshot_as_a_new_name():
    principal = authenticated_principal_fixture(
        user_id=str(uuid4()),
        tenant_name="profiles",
        name="Old Name",
        token_use="runtime_session",
    )
    assert (
        authenticated_profile_observation(
            principal,
            partition_key=None,
            observed_at=datetime.now(timezone.utc),
        )
        is None
    )


def test_delegated_service_labels_cannot_be_associated_with_the_effective_human():
    actor = PrincipalRef(provider="auth0", issuer="https://identity.example", subject="person", kind="human")
    principal = authenticated_principal_fixture(
        identity=actor,
        credential_identity=PrincipalRef(
            provider="auth0", issuer="https://identity.example", subject="service-client", kind="service"
        ),
        delegated_actor=DelegatedActor(identity=actor),
        tenant_name="profiles",
        name="service-client",
    )
    assert (
        authenticated_profile_observation(principal, partition_key=None, observed_at=datetime.now(timezone.utc)) is None
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"principal_id": "unqualified"},
        {"scope_partition_key": "account"},
        {"observed_at": "2026-01-01"},
        {"display_name": " padded "},
    ],
)
def test_profile_observations_reject_malformed_identity_scope_and_time(changes):
    principal = authenticated_principal_fixture(user_id=str(uuid4()), tenant_name="profiles")
    values = {
        "tenant_name": "profiles",
        "principal_id": principal.user_id,
        "scope_partition_key": canonical_scope_partition("profiles", []),
        "display_name": "Name",
        "source": "verified_auth",
        "observed_at": datetime.now(timezone.utc),
    }
    with pytest.raises(ValidationError):
        ProfileObservation(**{**values, **changes})
