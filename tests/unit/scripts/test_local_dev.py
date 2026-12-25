"""Local restarts must preserve the key that protects saved model and integration credentials."""

from dotenv import dotenv_values
import pytest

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


def test_uploads_use_local_storage_whatever_aws_settings_the_shell_has(tmp_path, monkeypatch):
    monkeypatch.setattr(local_dev, "ROOT", tmp_path)
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://s3.us-east-1.amazonaws.com")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "hosted-key")
    (tmp_path / ".env.local").write_text("AGENTFLOW_LOCAL_S3_PORT=24566\n")

    env = local_dev.local_environment()

    assert local_dev.uses_local_s3(env)
    assert env["S3_ENDPOINT_URL"] == "http://127.0.0.1:24566"
    # Bedrock keeps the shell's AWS credentials.
    assert env["AWS_ACCESS_KEY_ID"] == "hosted-key"


def test_env_local_can_name_its_own_s3_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(local_dev, "ROOT", tmp_path)
    monkeypatch.delenv("S3_ACCESS_KEY_ID", raising=False)
    (tmp_path / ".env.local").write_text("S3_ENDPOINT_URL=http://127.0.0.1:9000\n")

    env = local_dev.local_environment()

    assert not local_dev.uses_local_s3(env)
    assert env["S3_ENDPOINT_URL"] == "http://127.0.0.1:9000"


def test_named_installation_keeps_identity_and_storage_separate_across_restarts(tmp_path, monkeypatch):
    monkeypatch.setattr(local_dev, "ROOT", tmp_path)
    monkeypatch.setenv("TENANT", "unrelated-hosted-tenant")
    monkeypatch.delenv("AGENTFLOW_LOCAL_TENANT", raising=False)
    original = local_dev.local_environment()
    assert original["TENANT"] == "agentflow"

    with (tmp_path / ".env.local").open("a") as stream:
        stream.write("AGENTFLOW_LOCAL_TENANT=blue-lab\n")
    named = local_dev.local_environment()
    assert {named[key] for key in ("DEV_TENANT_NAME", "TENANT", "TENANT_NAMES", "PREWARM_TENANTS")} == {"blue-lab"}
    assert named["DATABASE_URL"].endswith("/blue-lab")
    assert local_dev.compose_command(named) != local_dev.compose_command(original)

    monkeypatch.setenv("AGENTFLOW_LOCAL_TENANT", "agentflow")
    assert local_dev.compose_command(local_dev.local_environment()) == local_dev.compose_command(original)


@pytest.mark.parametrize("name", ["", "Acme", "a/b", "postgres", "agentflow_control", "a" * 64])
def test_invalid_local_tenant_never_selects_another_database(tmp_path, monkeypatch, name):
    monkeypatch.setattr(local_dev, "ROOT", tmp_path)
    monkeypatch.setenv("AGENTFLOW_LOCAL_TENANT", name)
    with pytest.raises(ValueError, match="tenant"):
        local_dev.local_environment()
