"""Non-secret identities for provider billing ownership and credential versions.

Billing scope identifies the durable owner of provider spend. Platform scopes
belong to one AgentFlow installation and provider. BYO scopes belong to one
tenant provider configuration. Credential rotation does not change the payer.

Credential version identifies the exact credential material observable during
resolution. Bedrock resolution includes the STS caller identity and frozen SDK
credential material, so account, role, key, and session changes alter the
version without exposing those values.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json

from framework.security.fingerprints import credential_fingerprint


@dataclass(frozen=True)
class ProviderBillingIdentity:
    """Opaque billing owner and effective credential version identifiers."""

    billing_scope_id: str
    credential_version_id: str


def _canonical_id(prefix: str, value: Mapping[str, str]) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"{prefix}_{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _credential_version_id(*, billing_scope_id: str, components: Mapping[str, str]) -> str:
    if not components:
        raise ValueError("Credential version components cannot be empty.")
    payload = json.dumps(
        {"billing_scope_id": billing_scope_id, "components": dict(components)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return f"pcv_{credential_fingerprint(payload)}"


def platform_billing_identity(
    *,
    installation_id: str,
    provider: str,
    credential_components: Mapping[str, str],
) -> ProviderBillingIdentity:
    """Identify one installation-owned provider account and credential version."""
    if not installation_id:
        raise RuntimeError("AGENTFLOW_INSTALLATION_ID is required to identify platform provider spend.")
    if not provider:
        raise ValueError("Provider is required for provider billing identity.")
    billing_scope_id = _canonical_id(
        "pbs",
        {
            "kind": "platform",
            "installation_id": installation_id,
            "provider": provider,
        },
    )
    return ProviderBillingIdentity(
        billing_scope_id=billing_scope_id,
        credential_version_id=_credential_version_id(
            billing_scope_id=billing_scope_id,
            components=credential_components,
        ),
    )


def byo_billing_identity(
    *,
    tenant_id: str,
    configuration_id: str,
    provider: str,
    credential_components: Mapping[str, str],
) -> ProviderBillingIdentity:
    """Identify one tenant-owned provider account and credential version."""
    billing_scope_id = byo_billing_scope_id(
        tenant_id=tenant_id,
        configuration_id=configuration_id,
        provider=provider,
    )
    return ProviderBillingIdentity(
        billing_scope_id=billing_scope_id,
        credential_version_id=_credential_version_id(
            billing_scope_id=billing_scope_id,
            components=credential_components,
        ),
    )


def byo_billing_scope_id(
    *,
    tenant_id: str,
    configuration_id: str,
    provider: str,
) -> str:
    """Return the stable non-secret scope id for a BYO provider configuration."""
    if not tenant_id:
        raise ValueError("Tenant is required for BYO provider billing identity.")
    if not configuration_id:
        raise ValueError("Configuration id is required for BYO provider billing identity.")
    if not provider:
        raise ValueError("Provider is required for provider billing identity.")
    components = {
        "kind": "byo",
        "tenant_id": tenant_id,
        "configuration_id": configuration_id,
        "provider": provider,
    }
    return _canonical_id("pbs", components)
