import os
from pathlib import Path

from framework.services import graphql_client as gql_client


def test_get_internal_api_token_prefers_existing_env(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "env-token")
    monkeypatch.setattr(
        gql_client,
        "_get_local_api_env_path",
        lambda: tmp_path / "missing.env",
    )

    assert gql_client.get_internal_api_token() == "env-token"


def test_get_local_api_env_path_points_to_monorepo_api_env():
    agentflow_root = Path(gql_client.__file__).resolve().parents[2]
    expected = agentflow_root.parent.parent / "api" / ".env"

    assert gql_client._get_local_api_env_path() == expected


def test_get_internal_api_token_reads_sibling_api_env(monkeypatch, tmp_path):
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    api_env_path = tmp_path / ".env"
    api_env_path.write_text('INTERNAL_API_TOKEN="shared-token"\n', encoding="utf-8")
    monkeypatch.setattr(gql_client, "_get_local_api_env_path", lambda: api_env_path)

    assert gql_client.get_internal_api_token() == "shared-token"
    assert os.environ["INTERNAL_API_TOKEN"] == "shared-token"


def test_get_internal_api_token_returns_empty_when_unavailable(monkeypatch, tmp_path):
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    monkeypatch.setattr(
        gql_client,
        "_get_local_api_env_path",
        lambda: tmp_path / "missing.env",
    )

    assert gql_client.get_internal_api_token() == ""
