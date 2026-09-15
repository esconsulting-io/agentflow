from __future__ import annotations

import pytest

from scripts import migrate_model_catalog


def test_control_catalog_migration_loads_extensions_before_reconciling_persisted_snapshot(monkeypatch) -> None:
    calls: list[str] = []

    async def ensure_control_database_identity() -> None:
        calls.append("identity")

    async def reconcile_persisted_provider_rate_cards() -> None:
        calls.append("rate-cards")

    async def run_extension_shutdown_hooks(*, timeout_seconds: float) -> tuple[object, ...]:
        assert timeout_seconds == 10.0
        calls.append("shutdown")
        return ()

    monkeypatch.setenv("AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://catalog.invalid/agentflow_control")
    monkeypatch.setenv("AGENTFLOW_INSTALLATION_ID", "11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(migrate_model_catalog.command, "upgrade", lambda *_args: calls.append("schema"))
    monkeypatch.setattr(
        "framework.extensions.load_configured_extensions",
        lambda: calls.append("extensions"),
    )
    monkeypatch.setattr(
        "framework.llm.model_catalog.reconcile_persisted_provider_rate_cards",
        reconcile_persisted_provider_rate_cards,
    )
    monkeypatch.setattr(
        "framework.llm.model_catalog_store.ensure_control_database_identity",
        ensure_control_database_identity,
    )
    monkeypatch.setattr(
        "framework.extensions.shutdown.run_extension_shutdown_hooks",
        run_extension_shutdown_hooks,
    )

    assert migrate_model_catalog.main() == 0
    assert calls == ["schema", "extensions", "identity", "rate-cards", "shutdown"]


def test_control_catalog_migration_runs_extension_shutdown_hooks_after_reconciliation_failure(monkeypatch) -> None:
    calls: list[str] = []

    async def ensure_control_database_identity() -> None:
        return None

    async def reconcile_persisted_provider_rate_cards() -> None:
        calls.append("rate-cards")
        raise RuntimeError("snapshot mismatch")

    async def run_extension_shutdown_hooks(*, timeout_seconds: float) -> tuple[object, ...]:
        assert timeout_seconds == 10.0
        calls.append("shutdown")
        return ()

    monkeypatch.setenv("AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://catalog.invalid/agentflow_control")
    monkeypatch.setenv("AGENTFLOW_INSTALLATION_ID", "11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(migrate_model_catalog.command, "upgrade", lambda *_args: None)
    monkeypatch.setattr("framework.extensions.load_configured_extensions", lambda: None)
    monkeypatch.setattr(
        "framework.llm.model_catalog.reconcile_persisted_provider_rate_cards",
        reconcile_persisted_provider_rate_cards,
    )
    monkeypatch.setattr(
        "framework.llm.model_catalog_store.ensure_control_database_identity",
        ensure_control_database_identity,
    )
    monkeypatch.setattr(
        "framework.extensions.shutdown.run_extension_shutdown_hooks",
        run_extension_shutdown_hooks,
    )

    with pytest.raises(RuntimeError, match="snapshot mismatch"):
        migrate_model_catalog.main()
    assert calls == ["rate-cards", "shutdown"]


def test_control_catalog_migration_runs_extension_shutdown_hooks_after_loading_failure(monkeypatch) -> None:
    calls: list[str] = []

    def load_configured_extensions() -> None:
        calls.append("extensions")
        raise RuntimeError("extension setup failed")

    async def run_extension_shutdown_hooks(*, timeout_seconds: float) -> tuple[object, ...]:
        assert timeout_seconds == 10.0
        calls.append("shutdown")
        return ()

    monkeypatch.setenv("AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://catalog.invalid/agentflow_control")
    monkeypatch.setenv("AGENTFLOW_INSTALLATION_ID", "11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(migrate_model_catalog.command, "upgrade", lambda *_args: None)
    monkeypatch.setattr("framework.extensions.load_configured_extensions", load_configured_extensions)
    monkeypatch.setattr(
        "framework.extensions.shutdown.run_extension_shutdown_hooks",
        run_extension_shutdown_hooks,
    )

    with pytest.raises(RuntimeError, match="extension setup failed"):
        migrate_model_catalog.main()
    assert calls == ["extensions", "shutdown"]
