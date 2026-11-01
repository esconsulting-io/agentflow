from __future__ import annotations

import importlib

import pytest

from framework.identity.principal import PrincipalRef

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _migration():
    return importlib.reload(importlib.import_module("migrations.versions.0271_slack_user_self_linking"))


def test_slack_link_migration_canonical_format_matches_runtime() -> None:
    migration = _migration()

    migrated = migration._canonical_human_id(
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
    assert migration._parse_human_principal_id(migrated) == (
        "auth0",
        "https://tenant.auth0.test",
        "auth0|alice",
    )


def test_slack_link_migration_requires_exact_facts_for_legacy_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    monkeypatch.delenv(migration._FORWARD_MAP_ENV, raising=False)

    with pytest.raises(RuntimeError, match="requires an exact"):
        migration._forward_mapping({"auth0|alice"})


def test_slack_link_migration_rejects_non_human_target(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    monkeypatch.setenv(
        migration._FORWARD_MAP_ENV,
        '{"legacy":{"provider":"auth0","issuer":"https://issuer","subject":"svc","kind":"service"}}',
    )

    with pytest.raises(RuntimeError, match="human principals"):
        migration._forward_mapping({"legacy"})


def test_slack_link_migration_rejects_ambiguous_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    monkeypatch.setenv(
        migration._FORWARD_MAP_ENV,
        """{
          "legacy-a":{"provider":"auth0","issuer":"https://issuer","subject":"same","kind":"human"},
          "legacy-b":{"provider":"auth0","issuer":"https://issuer","subject":"same","kind":"human"}
        }""",
    )

    with pytest.raises(RuntimeError, match="same canonical principal"):
        migration._forward_mapping({"legacy-a", "legacy-b"})


def test_slack_link_migration_accepts_existing_exact_canonical_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = _migration()
    monkeypatch.delenv(migration._FORWARD_MAP_ENV, raising=False)
    principal_id = PrincipalRef(
        provider="oidc",
        issuer="https://identity.example",
        subject="alice",
        kind="human",
    ).user_id

    assert migration._forward_mapping({principal_id}) == {principal_id: principal_id}
