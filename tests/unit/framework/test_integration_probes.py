"""Unit tests for per-provider live connection probes.

httpx is not actually called: each probe acquires its client through
``framework.integrations.probes._new_client``, so we monkeypatch that factory
with a recording fake that returns canned :class:`httpx.Response` objects (or
raises a transport error). This keeps the tests offline and deterministic while
still exercising the real status-classification, reddit token handling, and
redaction paths.

A fake credential value (``_SECRET_MARKER``) is threaded through every probe so
the tests can assert it never surfaces in any externally visible error string.
"""

from __future__ import annotations

import httpx
import pytest

from framework.integrations import probes
from framework.integrations.manifests import INTEGRATION_MANIFESTS, IntegrationField, IntegrationManifest
from framework.integrations.probes import (
    INTEGRATION_PROBES,
    ProbeResult,
    run_integration_probe,
)

# A distinctive plaintext credential value. If any of these characters leak into
# an error message the redaction/classification contract is broken.
_SECRET_MARKER = "SUPERSECRET-cred-9f8e7d6c5b4a3"

_AUTH_FAILURE_MESSAGE = "Authentication failed (invalid credentials)"


class _FakeResponse:
    """Minimal stand-in compatible with the attributes probes read."""

    def __init__(self, status_code: int, *, json_body: object | None = None, raise_json: bool = False):
        self.status_code = status_code
        self._json_body = json_body
        self._raise_json = raise_json

    def json(self) -> object:
        if self._raise_json:
            raise ValueError("not json")
        return self._json_body


class _RecordingClient:
    """Async-context fake httpx client.

    Returns a single canned response for whatever verb the probe calls, or
    raises ``exc`` to simulate a transport failure. Every call is recorded so
    tests can assert the credential was sent on the wire (proving the probe is
    wired up) yet never appears in the returned error.
    """

    def __init__(self, *, response: _FakeResponse | None = None, exc: Exception | None = None):
        self._response = response
        self._exc = exc
        self.calls: list[dict[str, object]] = []

    async def __aenter__(self) -> _RecordingClient:
        return self

    async def __aexit__(self, *_exc_info: object) -> bool:
        return False

    async def _dispatch(self, method: str, url: str, **kwargs: object) -> _FakeResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        if self._exc is not None:
            raise self._exc
        assert self._response is not None
        return self._response

    async def get(self, url: str, **kwargs: object) -> _FakeResponse:
        return await self._dispatch("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: object) -> _FakeResponse:
        return await self._dispatch("POST", url, **kwargs)


def _install_client(monkeypatch, *, response: _FakeResponse | None = None, exc: Exception | None = None):
    """Patch the probe client factory and hand back the recording client."""
    client = _RecordingClient(response=response, exc=exc)
    monkeypatch.setattr(probes, "_new_client", lambda: client)
    return client


def _assert_no_secret_leak(result: ProbeResult) -> None:
    if result.error is not None:
        assert _SECRET_MARKER not in result.error


# ---------------------------------------------------------------------------
# run_integration_probe dispatch
# ---------------------------------------------------------------------------


async def test_run_integration_probe_unknown_id_raises_value_error():
    with pytest.raises(ValueError) as excinfo:
        await run_integration_probe("not_a_real_integration", {"api_key": _SECRET_MARKER})
    # The error names the offending id and lists supported ids, never a secret.
    assert "not_a_real_integration" in str(excinfo.value)
    assert _SECRET_MARKER not in str(excinfo.value)


async def test_run_integration_probe_manifest_without_probe_raises_value_error(monkeypatch):
    manifest_without_probe = IntegrationManifest(
        provider_id="example",
        display_name="Example",
        category="example",
        description="Example integration.",
        auth_scheme="api_key",
        fields=(
            IntegrationField(
                field_id="api_key",
                key_id="example",
                display_name="Example",
                env_vars=("EXAMPLE_API_KEY",),
                description="Example API key.",
            ),
        ),
        docs_url=None,
        probe=None,
        capabilities=("example",),
    )
    monkeypatch.setattr(probes, "get_integration_manifest", lambda _integration_id: manifest_without_probe)

    with pytest.raises(ValueError, match="No connection probe configured for integration id 'example'"):
        await run_integration_probe("example", {"api_key": _SECRET_MARKER})


async def test_probe_missing_required_field_returns_result_not_raises(monkeypatch):
    # A probe whose credentials lack a required field must fail closed with a
    # ProbeResult (naming the field, never a secret) rather than raising KeyError.
    client = _install_client(monkeypatch, response=_FakeResponse(200))
    result = await run_integration_probe("perplexity", {})
    assert result.ok is False
    assert result.error is not None
    assert "api_key" in result.error
    # No HTTP request should be issued when the credential is absent.
    assert client.calls == []


async def test_reddit_probe_missing_field_returns_result_not_raises(monkeypatch):
    client = _install_client(monkeypatch, response=_FakeResponse(200, json_body={"access_token": "tok"}))
    result = await run_integration_probe("reddit", {"client_id": "id", "user_agent": "ua"})
    assert result.ok is False
    assert result.error is not None
    assert "client_secret" in result.error
    assert client.calls == []


async def test_alpaca_probe_missing_field_returns_result_not_raises(monkeypatch):
    client = _install_client(monkeypatch, response=_FakeResponse(200))
    result = await run_integration_probe("alpaca", {"api_key_id": _SECRET_MARKER})
    assert result.ok is False
    assert result.error is not None
    assert "secret_key" in result.error
    assert client.calls == []


async def test_alpaca_probe_success_on_2xx(monkeypatch):
    client = _install_client(monkeypatch, response=_FakeResponse(200))
    result = await run_integration_probe(
        "alpaca",
        {"api_key_id": _SECRET_MARKER, "secret_key": _SECRET_MARKER},
    )
    assert result == ProbeResult(ok=True, error=None)
    assert client.calls
    headers = client.calls[0].get("headers")
    assert isinstance(headers, dict)
    assert headers["APCA-API-KEY-ID"] == _SECRET_MARKER
    _assert_no_secret_leak(result)


def test_integration_probes_registry_covers_every_probe():
    expected = {
        "perplexity",
        "exa",
        "parallel",
        "newsapi",
        "x_bearer_token",
        "reddit",
        "theirstack",
        "technologychecker",
        "opencorporates",
        "openweather",
        "youtube",
        "alpaca",
    }
    assert set(INTEGRATION_PROBES) == expected


def test_integration_probes_match_external_key_integration_specs():
    """Drift guard: every external-key manifest must have a probe and vice versa.

    Native manifest-backed providers, such as Snowflake, use provider-specific
    readiness and connection checks instead of the generic HTTP credential probe
    registry.
    """
    manifest_probe_ids = {
        manifest.probe.probe_id
        for manifest in INTEGRATION_MANIFESTS.values()
        if manifest.uses_external_api_keys and manifest.probe is not None
    }
    external_key_manifest_ids = {
        provider_id for provider_id, manifest in INTEGRATION_MANIFESTS.items() if manifest.uses_external_api_keys
    }

    assert manifest_probe_ids == external_key_manifest_ids
    assert set(INTEGRATION_PROBES) == manifest_probe_ids


# ---------------------------------------------------------------------------
# Shared success / auth-failure / transport behavior across simple probes
# ---------------------------------------------------------------------------

# (integration_id, credentials) for the single-key bearer/query probes whose
# success/auth/transport classification is identical.
# opencorporates and youtube are intentionally excluded: their 403 handling
# diverges from the generic auth-failure rule (OpenCorporates 403 = rate/credit
# limit on a valid token; YouTube 403 may be a quota limit) and is covered by
# dedicated tests below.
_SIMPLE_PROBE_CASES = [
    ("perplexity", {"api_key": _SECRET_MARKER}),
    ("exa", {"api_key": _SECRET_MARKER}),
    ("parallel", {"api_key": _SECRET_MARKER}),
    ("newsapi", {"api_key": _SECRET_MARKER}),
    ("x_bearer_token", {"api_key": _SECRET_MARKER}),
    ("theirstack", {"api_key": _SECRET_MARKER}),
    ("openweather", {"api_key": _SECRET_MARKER}),
]


@pytest.mark.parametrize("integration_id, credentials", _SIMPLE_PROBE_CASES)
async def test_probe_success_on_2xx(monkeypatch, integration_id, credentials):
    _install_client(monkeypatch, response=_FakeResponse(200))
    result = await run_integration_probe(integration_id, credentials)
    assert result == ProbeResult(ok=True, error=None)


@pytest.mark.parametrize("integration_id, credentials", _SIMPLE_PROBE_CASES)
@pytest.mark.parametrize("status", [401, 403])
async def test_probe_auth_failure_on_401_403(monkeypatch, integration_id, credentials, status):
    _install_client(monkeypatch, response=_FakeResponse(status))
    result = await run_integration_probe(integration_id, credentials)
    assert result.ok is False
    assert result.error == _AUTH_FAILURE_MESSAGE
    _assert_no_secret_leak(result)


@pytest.mark.parametrize("integration_id, credentials", _SIMPLE_PROBE_CASES)
async def test_probe_timeout_is_unreachable(monkeypatch, integration_id, credentials):
    _install_client(monkeypatch, exc=httpx.TimeoutException("timed out"))
    result = await run_integration_probe(integration_id, credentials)
    assert result.ok is False
    assert result.error is not None
    assert "Could not reach" in result.error
    _assert_no_secret_leak(result)


@pytest.mark.parametrize("integration_id, credentials", _SIMPLE_PROBE_CASES)
async def test_probe_connect_error_is_unreachable(monkeypatch, integration_id, credentials):
    _install_client(monkeypatch, exc=httpx.ConnectError("no route"))
    result = await run_integration_probe(integration_id, credentials)
    assert result.ok is False
    assert result.error is not None
    assert "Could not reach" in result.error
    _assert_no_secret_leak(result)


@pytest.mark.parametrize("integration_id, credentials", _SIMPLE_PROBE_CASES)
async def test_probe_unexpected_status_surfaces_code_not_secret(monkeypatch, integration_id, credentials):
    _install_client(monkeypatch, response=_FakeResponse(500))
    result = await run_integration_probe(integration_id, credentials)
    assert result.ok is False
    assert result.error is not None
    assert "500" in result.error
    _assert_no_secret_leak(result)


async def test_probe_unexpected_status_never_echoes_provider_body(monkeypatch):
    _install_client(monkeypatch, response=_FakeResponse(500, json_body={"error": f"bad api_key={_SECRET_MARKER}"}))
    result = await run_integration_probe("newsapi", {"api_key": _SECRET_MARKER})

    assert result.ok is False
    assert result.error == "NewsAPI returned an unexpected status (500)"
    _assert_no_secret_leak(result)


@pytest.mark.parametrize(
    ("integration_id", "url", "auth_header", "auth_value", "body"),
    [
        (
            "perplexity",
            "https://api.perplexity.ai/search",
            "Authorization",
            f"Bearer {_SECRET_MARKER}",
            {"query": "ping", "max_results": 1, "search_type": "web"},
        ),
        (
            "exa",
            "https://api.exa.ai/search",
            "x-api-key",
            _SECRET_MARKER,
            {"query": "ping", "type": "auto", "numResults": 1, "contents": {"highlights": {"maxCharacters": 1500}}},
        ),
        (
            "parallel",
            "https://api.parallel.ai/v1/search",
            "x-api-key",
            _SECRET_MARKER,
            {
                "objective": "ping",
                "search_queries": ["ping"],
                "mode": "advanced",
                "max_chars_total": 1500,
                "advanced_settings": {"max_results": 1},
            },
        ),
    ],
)
async def test_web_search_probe_sends_the_one_result_search_with_the_credential(
    monkeypatch, integration_id, url, auth_header, auth_value, body
):
    """Each web search probe sends that provider's one-result search with the key in its auth header, even though
    the key must never reach the *result*."""
    client = _install_client(monkeypatch, response=_FakeResponse(200))
    result = await run_integration_probe(integration_id, {"api_key": _SECRET_MARKER})
    assert result.ok is True
    assert client.calls, "probe issued no HTTP request"
    assert client.calls[0]["url"] == url
    assert client.calls[0]["headers"][auth_header] == auth_value
    assert client.calls[0]["json"] == body


@pytest.mark.parametrize("provider_id", ["x_bearer_token", "theirstack", "technologychecker"])
async def test_provider_probe_user_agent_is_product_neutral(monkeypatch, provider_id):
    client = _install_client(monkeypatch, response=_FakeResponse(200))

    result = await run_integration_probe(provider_id, {"api_key": _SECRET_MARKER})

    assert result.ok is True
    assert client.calls[0]["headers"]["User-Agent"] == "AgentFlow IntegrationProbe/1.0"


# ---------------------------------------------------------------------------
# Reddit token handshake
# ---------------------------------------------------------------------------

_REDDIT_CREDS = {
    "client_id": _SECRET_MARKER + "-id",
    "client_secret": _SECRET_MARKER + "-secret",
    "user_agent": "AgentFlow-probe/1.0",
}


async def test_reddit_probe_success_on_token(monkeypatch):
    _install_client(monkeypatch, response=_FakeResponse(200, json_body={"access_token": "tok-abc", "expires_in": 3600}))
    result = await run_integration_probe("reddit", _REDDIT_CREDS)
    assert result == ProbeResult(ok=True, error=None)


async def test_reddit_probe_auth_failure_on_401(monkeypatch):
    _install_client(monkeypatch, response=_FakeResponse(401))
    result = await run_integration_probe("reddit", _REDDIT_CREDS)
    assert result.ok is False
    assert result.error == _AUTH_FAILURE_MESSAGE
    _assert_no_secret_leak(result)


async def test_reddit_probe_200_without_token_is_auth_failure(monkeypatch):
    # Reddit answers 200 with an error payload (e.g. invalid grant) rather than
    # a token; a missing access_token must be treated as an auth failure.
    _install_client(monkeypatch, response=_FakeResponse(200, json_body={"error": "invalid_grant"}))
    result = await run_integration_probe("reddit", _REDDIT_CREDS)
    assert result.ok is False
    assert result.error == _AUTH_FAILURE_MESSAGE
    _assert_no_secret_leak(result)


async def test_reddit_probe_200_with_non_json_body_is_status_failure(monkeypatch):
    _install_client(monkeypatch, response=_FakeResponse(200, raise_json=True))
    result = await run_integration_probe("reddit", _REDDIT_CREDS)
    assert result.ok is False
    assert result.error is not None
    assert "200" in result.error
    _assert_no_secret_leak(result)


async def test_reddit_probe_timeout_is_unreachable(monkeypatch):
    _install_client(monkeypatch, exc=httpx.TimeoutException("timed out"))
    result = await run_integration_probe("reddit", _REDDIT_CREDS)
    assert result.ok is False
    assert result.error is not None
    assert "Could not reach" in result.error
    _assert_no_secret_leak(result)


async def test_reddit_probe_uses_basic_auth_over_all_three_fields(monkeypatch):
    import base64

    client = _install_client(monkeypatch, response=_FakeResponse(200, json_body={"access_token": "tok"}))
    result = await run_integration_probe("reddit", _REDDIT_CREDS)
    assert result.ok is True
    headers = client.calls[0]["headers"]
    expected_b64 = base64.b64encode(f"{_REDDIT_CREDS['client_id']}:{_REDDIT_CREDS['client_secret']}".encode()).decode(
        "utf-8"
    )
    assert headers["Authorization"] == f"Basic {expected_b64}"
    assert headers["User-Agent"] == _REDDIT_CREDS["user_agent"]


# ---------------------------------------------------------------------------
# Provider-specific status quirks
# ---------------------------------------------------------------------------


async def test_technologychecker_404_is_ok(monkeypatch):
    # A 404 (record not found) still proves the key authenticated.
    _install_client(monkeypatch, response=_FakeResponse(404))
    result = await run_integration_probe("technologychecker", {"api_key": _SECRET_MARKER})
    assert result == ProbeResult(ok=True, error=None)


@pytest.mark.parametrize("status", [401, 403])
async def test_technologychecker_auth_failure(monkeypatch, status):
    _install_client(monkeypatch, response=_FakeResponse(status))
    result = await run_integration_probe("technologychecker", {"api_key": _SECRET_MARKER})
    assert result.ok is False
    assert result.error == _AUTH_FAILURE_MESSAGE
    _assert_no_secret_leak(result)


async def test_opencorporates_success_on_200(monkeypatch):
    _install_client(monkeypatch, response=_FakeResponse(200))
    result = await run_integration_probe("opencorporates", {"api_key": _SECRET_MARKER})
    assert result == ProbeResult(ok=True, error=None)


async def test_opencorporates_401_is_auth_failure(monkeypatch):
    # Only 401 means the OpenCorporates token is rejected.
    _install_client(monkeypatch, response=_FakeResponse(401))
    result = await run_integration_probe("opencorporates", {"api_key": _SECRET_MARKER})
    assert result.ok is False
    assert result.error == _AUTH_FAILURE_MESSAGE
    _assert_no_secret_leak(result)


async def test_opencorporates_403_is_rate_limit_not_auth_failure(monkeypatch):
    # OpenCorporates returns 403 for a rate/credit limit on a token that *did*
    # authenticate (500/month free tier). A valid-but-throttled token must not be
    # reported as invalid credentials.
    _install_client(monkeypatch, response=_FakeResponse(403))
    result = await run_integration_probe("opencorporates", {"api_key": _SECRET_MARKER})
    assert result == ProbeResult(ok=True, error=None)


async def test_youtube_400_is_auth_failure(monkeypatch):
    # Google surfaces an invalid key as 400 (keyInvalid) in addition to 401.
    _install_client(monkeypatch, response=_FakeResponse(400))
    result = await run_integration_probe("youtube", {"api_key": _SECRET_MARKER})
    assert result.ok is False
    assert result.error == _AUTH_FAILURE_MESSAGE
    _assert_no_secret_leak(result)


async def test_youtube_success_on_200(monkeypatch):
    _install_client(monkeypatch, response=_FakeResponse(200))
    result = await run_integration_probe("youtube", {"api_key": _SECRET_MARKER})
    assert result == ProbeResult(ok=True, error=None)


async def test_youtube_401_is_auth_failure(monkeypatch):
    _install_client(monkeypatch, response=_FakeResponse(401))
    result = await run_integration_probe("youtube", {"api_key": _SECRET_MARKER})
    assert result.ok is False
    assert result.error == _AUTH_FAILURE_MESSAGE
    _assert_no_secret_leak(result)


async def test_youtube_403_forbidden_without_quota_reason_is_auth_failure(monkeypatch):
    # A genuine forbidden 403 (no quota/rate-limit reason) is an auth failure.
    body = {"error": {"errors": [{"reason": "forbidden"}]}}
    _install_client(monkeypatch, response=_FakeResponse(403, json_body=body))
    result = await run_integration_probe("youtube", {"api_key": _SECRET_MARKER})
    assert result.ok is False
    assert result.error == _AUTH_FAILURE_MESSAGE
    _assert_no_secret_leak(result)


async def test_youtube_403_no_body_is_auth_failure(monkeypatch):
    # A 403 with an unparseable body falls back to auth failure (no quota reason).
    _install_client(monkeypatch, response=_FakeResponse(403, raise_json=True))
    result = await run_integration_probe("youtube", {"api_key": _SECRET_MARKER})
    assert result.ok is False
    assert result.error == _AUTH_FAILURE_MESSAGE
    _assert_no_secret_leak(result)


@pytest.mark.parametrize(
    "reason",
    ["quotaExceeded", "rateLimitExceeded", "dailyLimitExceeded", "userRateLimitExceeded"],
)
async def test_youtube_403_quota_reason_is_ok(monkeypatch, reason):
    # A 403 carrying a quota/rate-limit reason means the key authenticated; a
    # valid-but-quota-exhausted key must not be reported as invalid credentials.
    body = {"error": {"errors": [{"reason": reason}]}}
    _install_client(monkeypatch, response=_FakeResponse(403, json_body=body))
    result = await run_integration_probe("youtube", {"api_key": _SECRET_MARKER})
    assert result == ProbeResult(ok=True, error=None)


async def test_youtube_probe_uses_quota_light_endpoint(monkeypatch):
    # The probe must use the 1-unit i18nLanguages endpoint, not the 100-unit
    # search.list, so a connection test stays quota-light.
    client = _install_client(monkeypatch, response=_FakeResponse(200))
    result = await run_integration_probe("youtube", {"api_key": _SECRET_MARKER})
    assert result.ok is True
    assert client.calls, "probe issued no HTTP request"
    url = client.calls[0]["url"]
    assert url.endswith("/youtube/v3/i18nLanguages")
    assert "search" not in url


# ---------------------------------------------------------------------------
# No-leak sweep across every registered probe
# ---------------------------------------------------------------------------

_CREDS_BY_INTEGRATION: dict[str, dict[str, str]] = {
    "perplexity": {"api_key": _SECRET_MARKER},
    "exa": {"api_key": _SECRET_MARKER},
    "parallel": {"api_key": _SECRET_MARKER},
    "newsapi": {"api_key": _SECRET_MARKER},
    "x_bearer_token": {"api_key": _SECRET_MARKER},
    "reddit": _REDDIT_CREDS,
    "alpaca": {"api_key_id": _SECRET_MARKER, "secret_key": _SECRET_MARKER},
    "theirstack": {"api_key": _SECRET_MARKER},
    "technologychecker": {"api_key": _SECRET_MARKER},
    "opencorporates": {"api_key": _SECRET_MARKER},
    "openweather": {"api_key": _SECRET_MARKER},
    "youtube": {"api_key": _SECRET_MARKER},
}


@pytest.mark.parametrize("integration_id", sorted(INTEGRATION_PROBES))
@pytest.mark.parametrize("status", [401, 403, 500])
async def test_every_probe_error_never_leaks_credential(monkeypatch, integration_id, status):
    _install_client(monkeypatch, response=_FakeResponse(status))
    result = await run_integration_probe(integration_id, _CREDS_BY_INTEGRATION[integration_id])
    # 401 -> auth failure; 500 -> status failure; 403 varies per provider
    # (OpenCorporates treats it as a valid-but-rate-limited token). Whatever the
    # outcome, a credential must never reach the externally visible error.
    _assert_no_secret_leak(result)


@pytest.mark.parametrize("integration_id", sorted(INTEGRATION_PROBES))
async def test_every_probe_transport_error_never_leaks_credential(monkeypatch, integration_id):
    # Exercise the _unreachable() branch of every registered probe (including the
    # custom-status probes technologychecker/youtube) to assert no credential
    # leaks on a transport failure.
    _install_client(monkeypatch, exc=httpx.TimeoutException("timed out"))
    result = await run_integration_probe(integration_id, _CREDS_BY_INTEGRATION[integration_id])
    assert result.ok is False
    assert result.error is not None
    assert "Could not reach" in result.error
    _assert_no_secret_leak(result)
