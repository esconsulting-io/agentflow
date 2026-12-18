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


def test_extensions_load_only_when_env_local_opts_in(tmp_path, monkeypatch):
    monkeypatch.setattr(local_dev, "ROOT", tmp_path)
    monkeypatch.setenv("AGENTFLOW_EXTENSION_MODULES", "hosted_customer.extension")
    monkeypatch.setenv("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", "true")
    path = tmp_path / ".env.local"
    path.write_text("OPENAI_API_KEY=local-test-placeholder\n")

    fresh = local_dev.local_environment()

    assert (fresh["AGENTFLOW_EXTENSION_MODULES"], fresh["AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED"]) == ("", "false")

    with path.open("a") as stream:
        stream.write(
            "AGENTFLOW_EXTENSION_MODULES=hello_extension.extension\n"
            "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED=true\n"
            "PYTHONPATH=examples/hello_extension\n"
        )
    opted_in = local_dev.local_environment()

    assert opted_in["AGENTFLOW_EXTENSION_MODULES"] == "hello_extension.extension"
    assert opted_in["AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED"] == "true"
    assert opted_in["PYTHONPATH"] == "examples/hello_extension"
    assert opted_in["DEV_AUTH_BYPASS"] == "true"
