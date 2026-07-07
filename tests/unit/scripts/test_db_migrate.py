from scripts import db_migrate


def test_run_migrations_fails_when_database_url_missing(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AGENTFLOW_ALLOW_NO_DATABASE", raising=False)

    assert db_migrate.run_migrations() is False


def test_run_migrations_can_skip_database_only_when_explicit(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("AGENTFLOW_ALLOW_NO_DATABASE", "true")

    assert db_migrate.run_migrations() is True


def test_run_code_sync_uses_deploy_safe_catalog_command(monkeypatch):
    calls: list[list[str]] = []

    def check_call(command, *, cwd, env):
        calls.append(command)
        assert cwd == str(db_migrate.project_root)
        assert env["TENANT"] == "syncly"

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/syncly")
    monkeypatch.delenv("TENANT", raising=False)
    monkeypatch.delenv("SKIP_SEEDING", raising=False)
    monkeypatch.delenv("SKIP_CODE_SYNC", raising=False)
    monkeypatch.setattr(db_migrate.subprocess, "check_call", check_call)

    assert db_migrate.run_code_sync() is True
    assert calls == [[db_migrate.sys.executable, "scripts/sync_system_catalog.py"]]
