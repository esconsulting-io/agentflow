"""Non-secret identities for provider billing ownership and credential versions.

Billing scope identifies the durable owner of provider spend. Platform scopes
identify the tenant provider configuration. BYO scopes belong to one
tenant provider configuration. Credential rotation does not change the payer.

Credential version identifies the exact credential material observable during
resolution. Bedrock resolution includes the STS caller identity and frozen SDK
credential material, so account, role, key, and session changes alter the
version without exposing those values.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import secrets
from threading import Lock

from agentflow_core.security.fingerprints import credential_fingerprint

# These are immutable derivation results, never authorization decisions or
# credentials. Key the bounded cache with a process-private digest so neither
# credential material nor its unsalted digest remains in cache keys.
_CREDENTIAL_VERSION_CACHE_SIZE = 256
# allow[ASYNC-3/module-global-state:locked-bounded-cache]: _credential_version_cache_lock; 256 max
_credential_version_cache: OrderedDict[bytes, str] = OrderedDict()
_credential_version_cache_key = secrets.token_bytes(32)
_credential_version_cache_lock = Lock()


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
    cache_key = hashlib.blake2b(payload.encode("utf-8"), key=_credential_version_cache_key).digest()
    with _credential_version_cache_lock:
        cached = _credential_version_cache.get(cache_key)
        if cached is not None:
            _credential_version_cache.move_to_end(cache_key)
            return cached
    # Preserve the persisted version algorithm. Rotation, tenant, provider,
    # account, role and session changes all produce a different canonical input.
    version = f"pcv_{credential_fingerprint(payload)}"
    with _credential_version_cache_lock:
        _credential_version_cache[cache_key] = version
        _credential_version_cache.move_to_end(cache_key)
        while len(_credential_version_cache) > _CREDENTIAL_VERSION_CACHE_SIZE:
            _credential_version_cache.popitem(last=False)
    return version


def platform_billing_identity(
    *,
    tenant_id: str | None,
    provider: str,
    credential_components: Mapping[str, str],
) -> ProviderBillingIdentity:
    """Identify one tenant platform-provider configuration and credential version."""
    if not tenant_id:
        raise ValueError("Tenant is required for platform provider billing identity.")
    if not provider:
        raise ValueError("Provider is required for provider billing identity.")
    billing_scope_id = _canonical_id(
        "pbs",
        {
            "kind": "platform",
            "tenant_id": tenant_id,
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
