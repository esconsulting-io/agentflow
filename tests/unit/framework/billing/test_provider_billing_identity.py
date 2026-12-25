from __future__ import annotations

import json
from unittest.mock import Mock
import uuid

import pytest

from agentflow_core.billing import provider_billing_identity as identities
from agentflow_core.billing.provider_billing_identity import (
    byo_billing_identity,
    platform_billing_identity,
)
from agentflow_core.security.fingerprints import credential_fingerprint


def test_platform_scope_survives_rotation_while_credential_version_changes() -> None:
    first = platform_billing_identity(
        tenant_id="a7c25862-630b-48d7-9af8-ed83afbcfb51",
        provider="openai",
        credential_components={"api_key": "sk-one"},
    )
    same_scope_rotated = platform_billing_identity(
        tenant_id="a7c25862-630b-48d7-9af8-ed83afbcfb51",
        provider="openai",
        credential_components={"api_key": "sk-two"},
    )

    assert first.billing_scope_id == same_scope_rotated.billing_scope_id
    assert first.credential_version_id != same_scope_rotated.credential_version_id


def test_platform_scope_changes_for_a_different_tenant_or_provider() -> None:
    common = {"credential_components": {"api_key": "same-key"}}
    first = platform_billing_identity(
        tenant_id="a7c25862-630b-48d7-9af8-ed83afbcfb51",
        provider="openai",
        **common,
    )
    other_tenant = platform_billing_identity(
        tenant_id="d10f7fb6-ce81-4cc1-a447-d4b6e6c517ae",
        provider="openai",
        **common,
    )
    other_provider = platform_billing_identity(
        tenant_id="a7c25862-630b-48d7-9af8-ed83afbcfb51",
        provider="anthropic",
        **common,
    )

    assert len({first.billing_scope_id, other_tenant.billing_scope_id, other_provider.billing_scope_id}) == 3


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


def test_platform_identity_requires_a_tenant_id() -> None:
    with pytest.raises(ValueError, match="Tenant"):
        platform_billing_identity(
            tenant_id="",
            provider="openai",
            credential_components={"api_key": "sk-key"},
        )


def test_repeated_resolution_reuses_derivation_without_changing_billing_identity(monkeypatch):
    tenant = str(uuid.uuid4())
    components = {"aws_access_key_id": str(uuid.uuid4()), "aws_session_token": str(uuid.uuid4())}
    derive = Mock(wraps=credential_fingerprint)
    monkeypatch.setattr(identities, "credential_fingerprint", derive)
    first = platform_billing_identity(tenant_id=tenant, provider="bedrock", credential_components=components)
    same = platform_billing_identity(tenant_id=tenant, provider="bedrock", credential_components=dict(components))
    assert first == same
    assert derive.call_count == 1
    # Existing persisted version IDs must survive the optimization unchanged.
    payload = json.dumps(
        {"billing_scope_id": first.billing_scope_id, "components": components},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    assert first.credential_version_id == "pcv_" + credential_fingerprint(payload)
    components["aws_session_token"] = str(uuid.uuid4())
    rotated = platform_billing_identity(tenant_id=tenant, provider="bedrock", credential_components=components)
    assert rotated.billing_scope_id == first.billing_scope_id
    assert rotated.credential_version_id != first.credential_version_id
    assert derive.call_count == 2


def test_version_derivation_cache_is_bounded_and_retains_no_credential_material(monkeypatch):
    # Read-only views of the process cache and its bound: the test fills the real cache past its limit.
    cache = identities._credential_version_cache
    bound = identities._CREDENTIAL_VERSION_CACHE_SIZE
    derive = Mock(wraps=credential_fingerprint)
    monkeypatch.setattr(identities, "credential_fingerprint", derive)
    tenant = str(uuid.uuid4())
    secrets = [str(uuid.uuid4()) for _ in range(bound + 1)]
    results = [
        platform_billing_identity(tenant_id=tenant, provider="openai", credential_components={"api_key": secret})
        for secret in secrets
    ]
    assert derive.call_count == bound + 1
    assert len(cache) == bound
    assert all(isinstance(key, bytes) for key in cache)
    cached = repr(cache)
    assert all(secret not in cached for secret in secrets)
    # The oldest version was evicted: asking again derives it again, with the same result.
    repeated = platform_billing_identity(
        tenant_id=tenant, provider="openai", credential_components={"api_key": secrets[0]}
    )
    assert repeated == results[0]
    assert derive.call_count == bound + 2
    # The newest version is still cached.
    newest = platform_billing_identity(
        tenant_id=tenant, provider="openai", credential_components={"api_key": secrets[-1]}
    )
    assert newest == results[-1]
    assert derive.call_count == bound + 2
