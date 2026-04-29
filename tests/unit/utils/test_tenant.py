"""Parity tests for framework.utils.tenant against the API's TS helpers.

The Snowflake DB names produced by these helpers must match the names the API
provisions (`api/src/utils/tenant.ts`); a drift between the two would mean
agentflow connects to a different DB than the one that actually exists for
that tenant. These cases were sampled directly from the TS regex/sha256
behavior.
"""

from __future__ import annotations

import hashlib

import pytest

from framework.utils.tenant import (
    build_tenant_database_name,
    normalize_env_for_snowflake,
    normalize_tenant_identifier,
)


class TestNormalizeEnvForSnowflake:
    def test_strips_hyphen_suffix(self) -> None:
        assert normalize_env_for_snowflake("DEV-NEXT") == "DEV"

    def test_lowercase_passthrough(self) -> None:
        assert normalize_env_for_snowflake("dev-next") == "dev"

    def test_no_hyphen_unchanged(self) -> None:
        assert normalize_env_for_snowflake("PROD") == "PROD"

    def test_empty_string(self) -> None:
        assert normalize_env_for_snowflake("") == ""


class TestNormalizeTenantIdentifier:
    def test_short_tenant_unchanged(self) -> None:
        assert normalize_tenant_identifier("acme") == "acme"

    def test_exactly_20_chars_unchanged(self) -> None:
        slug = "a" * 20
        assert normalize_tenant_identifier(slug) == slug

    def test_21_chars_triggers_hash(self) -> None:
        slug = "a" * 21
        result = normalize_tenant_identifier(slug)
        assert len(result) == 15
        # 5-char prefix from cleaned alphanumerics + first 10 hex of sha256(original)
        expected_hash = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:10]
        assert result == "aaaaa" + expected_hash

    def test_long_tenant_with_hyphens(self) -> None:
        original = "this-is-a-very-long-tenant-name"
        result = normalize_tenant_identifier(original)
        # cleaned = "thisisaverylongtenantname", prefix = "thisi"
        expected_hash = hashlib.sha256(original.encode("utf-8")).hexdigest()[:10]
        assert result == "thisi" + expected_hash

    def test_short_clean_prefix_padded(self) -> None:
        # Long original whose cleaned form is shorter than 5 chars after
        # stripping non-alphanumerics → prefix must be right-padded with `0`.
        original = "a@!#$" + "-" * 16  # 21 chars; cleaned form = "a"
        result = normalize_tenant_identifier(original)
        expected_hash = hashlib.sha256(original.encode("utf-8")).hexdigest()[:10]
        assert result == "a0000" + expected_hash

    def test_empty_input(self) -> None:
        assert normalize_tenant_identifier("") == ""

    def test_none_safe(self) -> None:
        # Mirrors the TS `tenant || ''` fallback.
        assert normalize_tenant_identifier(None) == ""  # type: ignore[arg-type]


class TestBuildTenantDatabaseName:
    def test_short_tenant_dev(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ENVIRONMENT", "dev")
        assert build_tenant_database_name("acme") == "ACME_DEV_DB"

    def test_short_tenant_dev_next_collapses_to_dev(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ENVIRONMENT", "dev-next")
        assert build_tenant_database_name("acme") == "ACME_DEV_DB"

    def test_long_tenant_prod(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ENVIRONMENT", "prod")
        original = "this-is-a-very-long-tenant-name"
        expected_normalized = ("thisi" + hashlib.sha256(original.encode("utf-8")).hexdigest()[:10]).upper()
        assert build_tenant_database_name(original) == f"{expected_normalized}_PROD_DB"

    def test_default_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        assert build_tenant_database_name("acme") == "ACME_DEV_DB"
