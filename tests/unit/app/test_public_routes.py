import pytest

from app.middleware.public_routes import is_protected_route, is_public_route, public_docs_enabled


@pytest.fixture(autouse=True)
def _reset_public_docs_cache():
    # public_docs_enabled() resolves the env once via functools.cache; each
    # test flips ENVIRONMENT/AGENTFLOW_ENABLE_PUBLIC_DOCS and needs a fresh read.
    public_docs_enabled.cache_clear()
    yield
    public_docs_enabled.cache_clear()


def test_public_docs_default_to_public_in_non_production(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_ENABLE_PUBLIC_DOCS", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "test")

    assert public_docs_enabled() is True
    assert is_public_route("/docs") is True
    assert is_public_route("/openapi.json") is True
    assert is_protected_route("/docs/oauth2-redirect") is False


def test_public_docs_default_to_protected_in_production(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_ENABLE_PUBLIC_DOCS", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "prod")

    assert public_docs_enabled() is False
    assert is_public_route("/docs") is False
    assert is_public_route("/openapi.json") is False
    assert is_protected_route("/docs/oauth2-redirect") is True


def test_public_docs_can_be_enabled_explicitly_in_production(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("LOCAL_DEVELOPMENT", "false")
    monkeypatch.setenv("AGENTFLOW_ENABLE_PUBLIC_DOCS", "true")

    assert public_docs_enabled() is True
    assert is_public_route("/docs") is True
    assert is_public_route("/openapi.json") is True


def test_health_remains_public_when_docs_are_disabled(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("AGENTFLOW_ENABLE_PUBLIC_DOCS", "false")

    assert is_public_route("/") is True
    assert is_public_route("/health") is True
    assert is_public_route("/api/v1/settings/defaults") is True
