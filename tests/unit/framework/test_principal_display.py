"""Malformed/misattributed historical labels never become a person's identity."""

from datetime import datetime, timezone
from uuid import uuid4

from pydantic import ValidationError
import pytest

from agentflow_core.identity.display import ProfileObservation, authenticated_profile_observation
from agentflow_core.identity.principal import DelegatedActor
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture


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
