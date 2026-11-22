from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from framework.integrations import custom_api_connection as connection
from framework.integrations.custom_api_models import validate_custom_api_test_config
from framework.integrations.custom_api_service import CustomApiRuntimeDefinition, get_custom_api_integration_service
from framework.knowledge.sources.url_safety import UnsafeUrlError

ID = "18d0447a-8bca-47e7-a687-bdf757b86175"


@pytest.mark.parametrize(
    "auth,header,param,expected_headers,expected_query",
    [
        ("api_key", "X-Key", None, {"X-Key": "secret"}, {}),
        ("bearer", "Authorization", None, {"Authorization": "Bearer secret"}, {}),
        ("api_key_query", None, "access_key", {}, {"access_key": "secret"}),
        ("none", None, None, {}, {}),
    ],
)
def test_auth_injection(auth, header, param, expected_headers, expected_query):
    definition = CustomApiRuntimeDefinition(
        ID, "https://api.example.com", auth, header, True, param, display_name="Example API"
    )
    assert connection.custom_api_auth(definition, "secret" if auth != "none" else None) == (
        expected_headers,
        expected_query,
    )


@pytest.mark.parametrize(
    "path", ["https://other.com", "//other.com", "/../admin", "/health?secret=value", "/{id}", "/\\host"]
)
def test_probe_configuration_rejects_nonliteral_paths(path):
    with pytest.raises(ValueError):
        validate_custom_api_test_config("GET", path)


@pytest.mark.parametrize("path", ["/me", None])
@pytest.mark.parametrize("status,ok", [(200, True), (204, True), (302, False), (401, False), (500, False)])
async def test_probe_uses_saved_auth_no_redirects_and_never_reads_body(monkeypatch, status, ok, path):
    captured = {}
    definition = CustomApiRuntimeDefinition(
        ID,
        "https://api.example.com/v1",
        "api_key_query",
        None,
        True,
        "access_key",
        "HEAD",
        path,
        display_name="Example API",
    )
    monkeypatch.setattr(
        get_custom_api_integration_service(), "get_runtime_definition", AsyncMock(return_value=definition)
    )
    monkeypatch.setattr(connection, "resolve_custom_api_key", AsyncMock(return_value="secret"))
    monkeypatch.setattr(connection, "assert_url_fetch_allowed", AsyncMock())
    monkeypatch.setattr(connection.aiohttp, "TCPConnector", lambda **_kwargs: SimpleNamespace())

    class Response:
        async def __aenter__(self):
            return SimpleNamespace(status=status)

        async def __aexit__(self, *args):
            return False

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def request(self, method, url, **kwargs):
            captured.update(method=method, url=url, **kwargs)
            return Response()

    monkeypatch.setattr(connection.aiohttp, "ClientSession", Session)
    result = await connection.test_custom_api_connection("tenant-a", "customer_api")
    assert result[0] is ok
    assert "secret" not in str(result)
    assert captured == {
        "method": "HEAD",
        "url": "https://api.example.com/v1/me" if path else "https://api.example.com/v1",
        "headers": {},
        "params": {"access_key": "secret"},
        "allow_redirects": False,
    }


async def test_probe_blocks_unsafe_destinations_before_key_lookup(monkeypatch):
    definition = CustomApiRuntimeDefinition(
        ID, "https://api.example.com", "bearer", "Authorization", True, test_path="/health", display_name="Example API"
    )
    monkeypatch.setattr(
        get_custom_api_integration_service(), "get_runtime_definition", AsyncMock(return_value=definition)
    )
    monkeypatch.setattr(connection, "assert_url_fetch_allowed", AsyncMock(side_effect=UnsafeUrlError("unsafe")))
    key = AsyncMock()
    monkeypatch.setattr(connection, "resolve_custom_api_key", key)
    assert (await connection.test_custom_api_connection("tenant-a", ID))[0] is False
    key.assert_not_called()


async def test_probe_sanitizes_transport_errors(monkeypatch):
    definition = CustomApiRuntimeDefinition(
        ID, "https://api.example.com", "api_key", "X-Key", True, test_path="/health", display_name="Example API"
    )
    monkeypatch.setattr(
        get_custom_api_integration_service(), "get_runtime_definition", AsyncMock(return_value=definition)
    )
    monkeypatch.setattr(
        connection, "assert_url_fetch_allowed", AsyncMock(side_effect=aiohttp.ClientError("secret-key"))
    )
    result = await connection.test_custom_api_connection("tenant-a", ID)
    assert result[0] is False
    assert "secret-key" not in str(result)
