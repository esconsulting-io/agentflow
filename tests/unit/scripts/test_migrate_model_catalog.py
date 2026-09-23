from scripts import migrate_model_catalog


def test_control_migration_preserves_schema_without_pricing_reconciliation(monkeypatch):
    calls = []
    monkeypatch.setenv("AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://catalog.invalid/agentflow_control")
    monkeypatch.setenv("AGENTFLOW_INSTALLATION_ID", "11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(migrate_model_catalog.command, "upgrade", lambda *_args: calls.append("schema"))
    monkeypatch.setattr(
        "framework.llm.model_catalog.reconcile_persisted_provider_rate_cards",
        lambda: calls.append("unexpected-pricing"),
    )
    assert migrate_model_catalog.main() == 0
    assert calls == ["schema"]
