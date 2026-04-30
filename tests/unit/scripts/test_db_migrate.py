from scripts import db_migrate


def test_run_migrations_fails_when_database_url_missing(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AGENTFLOW_ALLOW_NO_DATABASE", raising=False)

    assert db_migrate.run_migrations() is False


def test_run_migrations_can_skip_database_only_when_explicit(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("AGENTFLOW_ALLOW_NO_DATABASE", "true")

    assert db_migrate.run_migrations() is True
