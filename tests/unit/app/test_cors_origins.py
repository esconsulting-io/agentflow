from __future__ import annotations

import copy

from fastapi.middleware.cors import CORSMiddleware
import pytest
from starlette.middleware import Middleware
from starlette.testclient import TestClient

from agentflow_core.app import asgi
from agentflow_core.config.settings import Settings, local_development_features_enabled, settings

_ORIGINS = ("http://localhost:8080", "http://127.0.0.1:5173", "https://app.contoso.example")


def _installed_cors_options(application) -> list[dict]:
    return [middleware.kwargs for middleware in application.user_middleware if middleware.cls is CORSMiddleware]


def _preflight(monkeypatch: pytest.MonkeyPatch, regex: str | None, local: bool) -> dict[str, bool]:
    """Answer browser preflights with the application's middleware, configured from this environment.

    The application module configures CORS once, at import, from the process settings. Rather than
    importing it again per environment, parse that environment into fresh settings and rebuild only the
    CORS layer, with the options the module derives, on a copy of the imported application.
    """
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("LOCAL_DEVELOPMENT", str(local))
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("CORS_ALLOWED_ORIGIN_REGEX", raising=False)
    if regex is not None:
        monkeypatch.setenv("CORS_ALLOWED_ORIGIN_REGEX", regex)
    config = Settings(_env_file=None)
    monkeypatch.setattr("agentflow_core.config.settings.settings", config)
    options = asgi.cors_middleware_options(config, local_development=local_development_features_enabled())

    application = copy.copy(asgi.app)
    application.user_middleware = [
        Middleware(CORSMiddleware, **options) if middleware.cls is CORSMiddleware else middleware
        for middleware in asgi.app.user_middleware
    ]
    application.middleware_stack = None
    client = TestClient(application)
    allowed = {}
    for origin in _ORIGINS:
        response = client.options("/health", headers={"Origin": origin, "Access-Control-Request-Method": "GET"})
        allowed[origin] = response.headers.get("access-control-allow-origin") == origin
    return allowed


@pytest.mark.protected_behavior("security-0225")
@pytest.mark.parametrize(
    "regex, local, expected",
    [
        (
            None,
            True,
            {"http://localhost:8080": True, "http://127.0.0.1:5173": True, "https://app.contoso.example": False},
        ),
        (None, False, dict.fromkeys(_ORIGINS, False)),
        (
            r"^https://app\.contoso\.example$",
            False,
            {"http://localhost:8080": False, "http://127.0.0.1:5173": False, "https://app.contoso.example": True},
        ),
    ],
)
def test_cors_preflight_allows_only_local_origins_unless_a_deployment_regex_is_configured(
    monkeypatch, regex, local, expected
):
    # The imported application installs, outermost, exactly the options derived for its own settings.
    installed = asgi.cors_middleware_options(settings, local_development=local_development_features_enabled())
    assert _installed_cors_options(asgi.app) == [installed]
    assert asgi.app.user_middleware[0].cls is CORSMiddleware

    assert _preflight(monkeypatch, regex, local) == expected
    assert _installed_cors_options(asgi.app) == [installed]  # The shared application is left as imported.
