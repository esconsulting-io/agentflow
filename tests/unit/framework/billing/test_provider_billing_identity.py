from __future__ import annotations

import pytest

from framework.billing.provider_billing_identity import (
    byo_billing_identity,
    platform_billing_identity,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_platform_scope_survives_rotation_while_credential_version_changes() -> None:
    first = platform_billing_identity(
        installation_id="a7c25862-630b-48d7-9af8-ed83afbcfb51",
        provider="openai",
        credential_components={"api_key": "sk-one"},
    )
    same_scope_rotated = platform_billing_identity(
        installation_id="a7c25862-630b-48d7-9af8-ed83afbcfb51",
        provider="openai",
        credential_components={"api_key": "sk-two"},
    )

    assert first.billing_scope_id == same_scope_rotated.billing_scope_id
    assert first.credential_version_id != same_scope_rotated.credential_version_id


def test_platform_scope_changes_for_a_different_installation_or_provider() -> None:
    common = {"credential_components": {"api_key": "same-key"}}
    first = platform_billing_identity(
        installation_id="a7c25862-630b-48d7-9af8-ed83afbcfb51",
        provider="openai",
        **common,
    )
    other_installation = platform_billing_identity(
        installation_id="d10f7fb6-ce81-4cc1-a447-d4b6e6c517ae",
        provider="openai",
        **common,
    )
    other_provider = platform_billing_identity(
        installation_id="a7c25862-630b-48d7-9af8-ed83afbcfb51",
        provider="anthropic",
        **common,
    )

    assert len({first.billing_scope_id, other_installation.billing_scope_id, other_provider.billing_scope_id}) == 3


def test_byo_scope_changes_for_a_different_tenant_or_configuration() -> None:
    common = {
        "provider": "anthropic",
        "credential_components": {"api_key": "same-key"},
    }
    first = byo_billing_identity(tenant_id="tenant-a", configuration_id="config-a", **common)
    other_tenant = byo_billing_identity(tenant_id="tenant-b", configuration_id="config-a", **common)
    other_configuration = byo_billing_identity(tenant_id="tenant-a", configuration_id="config-b", **common)

    assert len({first.billing_scope_id, other_tenant.billing_scope_id, other_configuration.billing_scope_id}) == 3


def test_byo_scope_survives_credential_rotation_while_version_changes() -> None:
    common = {
        "tenant_id": "tenant-a",
        "configuration_id": "config-a",
        "provider": "openai",
    }

    first = byo_billing_identity(**common, credential_components={"api_key": "first-key"})
    rotated = byo_billing_identity(**common, credential_components={"api_key": "rotated-key"})

    assert rotated.billing_scope_id == first.billing_scope_id
    assert rotated.credential_version_id != first.credential_version_id


def test_identifiers_do_not_expose_identity_inputs_or_secrets() -> None:
    identity = byo_billing_identity(
        tenant_id="tenant-visible-name",
        configuration_id="configuration-visible-id",
        provider="bedrock",
        credential_components={
            "aws_access_key_id": "AKIAVISIBLE",
            "aws_secret_access_key": "secret-visible",
            "aws_session_token": "session-visible",
            "aws_region": "us-east-1",
        },
    )

    combined = f"{identity.billing_scope_id}:{identity.credential_version_id}"
    for raw_value in (
        "tenant-visible-name",
        "configuration-visible-id",
        "AKIAVISIBLE",
        "secret-visible",
        "session-visible",
        "us-east-1",
    ):
        assert raw_value not in combined


def test_platform_identity_requires_an_installation_id() -> None:
    with pytest.raises(RuntimeError, match="AGENTFLOW_INSTALLATION_ID"):
        platform_billing_identity(
            installation_id="",
            provider="openai",
            credential_components={"api_key": "sk-key"},
        )
