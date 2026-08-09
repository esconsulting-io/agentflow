from framework.services import internal_service_credentials


def test_get_internal_api_token_prefers_existing_env(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "env-token")

    assert internal_service_credentials.get_internal_api_token() == "env-token"


def test_get_internal_api_token_returns_empty_when_unavailable(monkeypatch):
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)

    assert internal_service_credentials.get_internal_api_token() == ""
