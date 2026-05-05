"""Tests for `framework.utils.tenant`.

The connector relies on a single helper now (the secret-path normalizer);
parity with the API provisioner's `normalizeTenantForSecret` is what keeps
the two sides resolving the same Secrets Manager entry.
"""

from __future__ import annotations

from framework.utils.tenant import normalize_tenant_for_secret_path


class TestNormalizeTenantForSecretPath:
    """Mirrors `normalizeTenantForSecret` in the API; the connector must
    produce byte-for-byte the same path segment as the provisioner so the
    same Secrets Manager entry resolves on both sides."""

    def test_lowercases_input(self) -> None:
        assert normalize_tenant_for_secret_path("ACME") == "acme"

    def test_replaces_hyphens_with_underscore(self) -> None:
        assert normalize_tenant_for_secret_path("acme-co") == "acme_co"

    def test_replaces_arbitrary_punctuation_with_underscore(self) -> None:
        assert normalize_tenant_for_secret_path("a.b c!d") == "a_b_c_d"

    def test_preserves_existing_underscores(self) -> None:
        assert normalize_tenant_for_secret_path("acme_co") == "acme_co"

    def test_empty_input(self) -> None:
        assert normalize_tenant_for_secret_path("") == ""

    def test_none_safe(self) -> None:
        assert normalize_tenant_for_secret_path(None) == ""  # type: ignore[arg-type]
