from pathlib import Path

from agentflow_core.scripts import doctor


def test_parse_env_file_reads_simple_values(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        """
# comment
OPENAI_API_KEY=sk-test
POSTGRES_PASSWORD="secret"
""".strip()
    )

    assert doctor.parse_env_file(env_file) == {
        "OPENAI_API_KEY": "sk-test",
        "POSTGRES_PASSWORD": "secret",
    }


def test_database_url_consistency_warns_on_credential_drift():
    check = doctor.check_database_url_consistency(
        "postgresql://agentflow:agentflow123@postgres:5432/agentflow",
        {
            "POSTGRES_DB": "agentflow",
            "POSTGRES_USER": "postgres",
            "POSTGRES_PASSWORD": "postgres",
        },
    )

    assert not check.ok
    assert not check.required
    assert "POSTGRES_USER" in check.message


def test_env_check_requires_database_url_unless_explicitly_allowed(tmp_path: Path):
    checks = doctor.check_env(
        {
            "OPENAI_API_KEY": "sk-test",
            "AGENTFLOW_ALLOW_NO_DATABASE": "false",
        },
        tmp_path / ".env",
    )

    database_check = next(check for check in checks if check.name == "DATABASE_URL")
    assert not database_check.ok
    assert database_check.required
