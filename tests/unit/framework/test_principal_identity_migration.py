from __future__ import annotations

import importlib

import pytest

from framework.identity.principal import PrincipalRef

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _migration():
    return importlib.reload(importlib.import_module("migrations.versions.0123_scheduled_wakeup_principal_identity"))


def test_principal_migration_canonical_format_matches_runtime() -> None:
    migration = _migration()

    migrated = migration._canonical_id(
        provider="auth0",
        issuer="https://tenant.auth0.test/",
        subject="auth0|alice",
        kind="human",
    )

    assert (
        migrated
        == PrincipalRef(
            provider="auth0",
            issuer="https://tenant.auth0.test",
            subject="auth0|alice",
            kind="human",
        ).user_id
    )


def test_principal_migration_requires_verified_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    for name in (
        migration._MAPPING_ENV,
        migration._DEFAULT_PROVIDER_ENV,
        migration._DEFAULT_ISSUER_ENV,
        migration._DEFAULT_KIND_ENV,
    ):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(RuntimeError, match="no verified migration mapping"):
        migration._resolved_mapping({"auth0|alice"})


def test_principal_migration_rejects_ambiguous_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    monkeypatch.setenv(
        migration._MAPPING_ENV,
        """{
          "legacy-a": {"provider":"auth0","issuer":"https://issuer","subject":"same","kind":"human"},
          "legacy-b": {"provider":"auth0","issuer":"https://issuer","subject":"same","kind":"human"}
        }""",
    )

    with pytest.raises(RuntimeError, match="multiple legacy principal IDs"):
        migration._resolved_mapping({"legacy-a", "legacy-b"})


def test_principal_migration_rejects_exact_and_homogeneous_mapping_mix(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    monkeypatch.setenv(
        migration._MAPPING_ENV,
        '{"auth0|alice":{"provider":"auth0","issuer":"https://issuer","subject":"auth0|alice","kind":"human"}}',
    )
    monkeypatch.setenv(migration._DEFAULT_PROVIDER_ENV, "auth0")

    with pytest.raises(RuntimeError, match="cannot be combined"):
        migration._mapping_config()


def test_principal_migration_rejects_empty_exact_mapping_value(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    monkeypatch.setenv(migration._MAPPING_ENV, "")

    with pytest.raises(RuntimeError, match="valid JSON object"):
        migration._mapping_config()


def test_principal_migration_rejects_non_exact_identity_object(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    monkeypatch.setenv(
        migration._MAPPING_ENV,
        '{"unused":{"provider":"auth0","issuer":"https://issuer","subject":"alice","kind":"human",'
        '"display_name":"Alice"}}',
    )

    with pytest.raises(RuntimeError, match="must contain exactly"):
        migration._mapping_config()


def test_principal_migration_rejects_invalid_homogeneous_facts_without_legacy_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = _migration()
    monkeypatch.setenv(migration._DEFAULT_PROVIDER_ENV, "")
    monkeypatch.setenv(migration._DEFAULT_ISSUER_ENV, "https://issuer")
    monkeypatch.setenv(migration._DEFAULT_KIND_ENV, "human")

    with pytest.raises(RuntimeError, match="non-empty exact strings"):
        migration._mapping_config()


def test_principal_migration_rejects_empty_normalized_issuer() -> None:
    migration = _migration()

    with pytest.raises(RuntimeError, match="issuer"):
        migration._canonical_id(provider="auth0", issuer="///", subject="user", kind="human")


def test_principal_migration_inventory_covers_access_and_accounting_state() -> None:
    migration = _migration()
    columns = {(table, column) for table, column, _predicate in migration._PRINCIPAL_COLUMNS}

    assert {
        ("conversations", "owner_user_id"),
        ("conversation_grants", "grantee_id"),
        ("conversation_user_state", "user_id"),
        ("conversation_runs", "user_id"),
        ("goal_runs", "created_by_user_id"),
        ("memories", "owner_user_id"),
        ("user_settings", "user_id"),
        ("user_budget_config", "user_id"),
        ("llm_usage_events", "user_id"),
        ("batch_jobs", "created_by_user_id"),
    } <= columns
    jsonb_paths = set(migration._PRINCIPAL_JSONB_PATHS)
    assert ("persistence_outbox", "payload", ("user_id",)) in jsonb_paths
    assert ("conversation_parts", "extra_metadata", ("triggered_by_user_id",)) in jsonb_paths
    grant_collision = next(item for item in migration._COLLISION_KEYS if item[0] == "conversation_grants")
    assert "revoked_at" not in (grant_collision[3] or "")


def test_scheduled_wakeup_migration_keeps_old_writer_default() -> None:
    source = importlib.import_module("migrations.versions.0123_scheduled_wakeup_principal_identity")
    text = source.__loader__.get_source(source.__name__)

    assert 'server_default="system"' in text
    assert 'alter_column("scheduled_wakeups", "funding_policy", server_default=None)' not in text


def test_principal_identity_migration_downgrade_refuses_irreversible_rewrite() -> None:
    migration = _migration()

    with pytest.raises(RuntimeError, match="irreversible"):
        migration.downgrade()
