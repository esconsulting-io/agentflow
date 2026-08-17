from __future__ import annotations

import pytest

from framework.integrations.manifests import IntegrationManifest, IntegrationProbeBinding
from framework.integrations.probes import (
    INTEGRATION_PROBES,
    ProbeResult,
    register_integration_probe,
    validate_integration_probe_bindings,
)

pytestmark = pytest.mark.unit


async def _customer_probe(_credentials: dict[str, str]) -> ProbeResult:
    return ProbeResult(ok=True)


def test_customer_probe_registration_and_manifest_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    import framework.integrations.manifests as manifests_module
    import framework.integrations.probes as probes_module

    monkeypatch.setattr(probes_module, "INTEGRATION_PROBES", dict(INTEGRATION_PROBES))
    monkeypatch.setattr(manifests_module, "INTEGRATION_MANIFESTS", {})
    manifest = IntegrationManifest(
        provider_id="customer_service",
        display_name="Customer Service",
        category="support",
        description="Customer-owned service integration.",
        auth_scheme="key_pair",
        credential_mode="managed_key_pair",
        fields=(),
        docs_url="https://example.com/docs",
        probe=IntegrationProbeBinding(probe_id="customer_service"),
        capabilities=("tickets",),
    )
    manifests_module.INTEGRATION_MANIFESTS[manifest.provider_id] = manifest

    with pytest.raises(ValueError, match="unregistered probes"):
        validate_integration_probe_bindings()

    register_integration_probe("customer_service", _customer_probe)
    validate_integration_probe_bindings()

    with pytest.raises(ValueError, match="already registered"):
        register_integration_probe("customer_service", _customer_probe)


def test_customer_probe_rejects_noncanonical_identifier() -> None:
    with pytest.raises(ValueError, match="lowercase snake_case"):
        register_integration_probe("Customer Service", _customer_probe)
