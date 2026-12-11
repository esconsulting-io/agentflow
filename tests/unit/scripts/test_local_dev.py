"""Local restarts must preserve the key that protects saved model and integration credentials."""

from dotenv import dotenv_values

from scripts import local_dev


def test_local_restart_preserves_encryption_key_and_user_provider_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(local_dev, "ROOT", tmp_path)
    path = tmp_path / ".env.local"
    path.write_text("OPENAI_API_KEY=local-test-placeholder\n")

    first = local_dev.local_environment()
    second = local_dev.local_environment()

    assert len(first["ENCRYPTION_KEY"]) == 64
    assert second["ENCRYPTION_KEY"] == first["ENCRYPTION_KEY"]
    assert dotenv_values(path)["ENCRYPTION_KEY"] == first["ENCRYPTION_KEY"]
    assert dotenv_values(path)["OPENAI_API_KEY"] == "local-test-placeholder"
    assert path.stat().st_mode & 0o777 == 0o600
