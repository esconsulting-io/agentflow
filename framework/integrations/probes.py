"""Per-provider live connection probes for first-party integrations.

Each probe issues the *cheapest* authenticated request that distinguishes a
valid credential (2xx) from an invalid one (401/403) for one integration. The
endpoints, base URLs, and auth styles mirror the production tool that actually
consumes each credential (``tools/research/...``, ``tools/basic/weather.py``,
``tools/youtube/...``) so a probe validates the same path the runtime uses.

Probes are kept as cheap as faithful validation allows: most are read-only
lookups bounded to a single result, or token/auth handshakes that return
nothing billable. A few still incur a small per-press cost — the web search
probes (Perplexity, Exa, Parallel) each issue a one-result search request
(billed per request) and the YouTube probe spends 1 quota unit — so a
connection test is not entirely free for those providers.

Inputs are already-resolved plaintext credentials (``field_id -> value``);
they are never interpolated into error text. Every externally visible error
string is passed through :func:`framework.security.redaction.redact_text` so a
provider response body can never leak; credentials are additionally kept out of
error strings by construction (never interpolated), since some providers carry
the credential in a query param that ``redact_text`` does not mask.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from framework.integrations.alpaca import ALPACA_ACCOUNT_ENDPOINT, ALPACA_DISPLAY_NAME
from framework.integrations.manifests import IntegrationProbeBinding, get_integration_manifest
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from tools.research.web_search_providers import WEB_SEARCH_PROVIDERS
from tools.research.web_search_providers.contract import WebSearchProvider

logger = get_logger()

# Short, bounded timeout: a probe is a single round-trip and must not block the
# tenant-admin request handler. connect is kept tighter than the overall budget.
_PROBE_TIMEOUT = httpx.Timeout(10.0, connect=5.0)

# Statuses that unambiguously mean "the credential was rejected".
_AUTH_FAILURE_STATUSES = frozenset({401, 403})

_AUTH_FAILURE_MESSAGE = "Authentication failed (invalid credentials)"


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of a single integration connection probe."""

    ok: bool
    error: str | None = None


ProbeFn = Callable[[dict[str, str]], Awaitable[ProbeResult]]


def _ok() -> ProbeResult:
    return ProbeResult(ok=True, error=None)


def _auth_failure() -> ProbeResult:
    return ProbeResult(ok=False, error=_AUTH_FAILURE_MESSAGE)


def _unreachable(provider: str) -> ProbeResult:
    # ``provider`` is a static label, never credential-derived, but redact for
    # defense in depth and consistent bounding.
    return ProbeResult(ok=False, error=redact_text(f"Could not reach {provider}"))


def _status_failure(provider: str, status_code: int) -> ProbeResult:
    # Only the numeric status and static provider label are surfaced; the
    # response body is deliberately never included to avoid echoing secrets.
    return ProbeResult(ok=False, error=redact_text(f"{provider} returned an unexpected status ({status_code})"))


def _classify(provider: str, status_code: int) -> ProbeResult:
    """Map an HTTP status to a probe result with sanitized messaging."""
    if 200 <= status_code < 300:
        return _ok()
    if status_code in _AUTH_FAILURE_STATUSES:
        return _auth_failure()
    return _status_failure(provider, status_code)


def _missing_field(provider: str, field_id: str) -> ProbeResult:
    # ``field_id`` is a static spec field name, never credential material.
    return ProbeResult(ok=False, error=redact_text(f"{provider} probe is missing required field {field_id!r}"))


# Non-HTTPError httpx failures (e.g. ``httpx.InvalidURL`` for an oversized
# credential, ``httpx.CookieConflict``, ``httpx.StreamError``) are not
# subclasses of ``httpx.HTTPError`` and would otherwise escape the probe and the
# endpoint's ``except RuntimeError`` handler as a 500. Folding the full httpx
# exception hierarchy into ``_unreachable`` keeps every transport-shaped failure
# inside a sanitized ``ProbeResult``.
_PROBE_TRANSPORT_ERRORS = (httpx.HTTPError, httpx.InvalidURL, httpx.CookieConflict, httpx.StreamError)


def _new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_PROBE_TIMEOUT)


def _web_search_probe(provider: WebSearchProvider) -> ProbeFn:
    """Validate a web search key with the provider's one-result ``search_web`` request.

    Mirrors ``tools/research/search_web.py``: the same endpoint, auth headers, and request mapping with
    ``limit=1``, the smallest search request. A bad key returns 401/403. The search is billed per request, not free.
    """

    async def probe(credentials: dict[str, str]) -> ProbeResult:
        if "api_key" not in credentials:
            return _missing_field(provider.display_name, "api_key")
        headers = {
            **provider.auth_headers(credentials["api_key"]),
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            async with _new_client() as client:
                response = await client.post(
                    provider.endpoint,
                    headers=headers,
                    json=provider.build_request("ping", 1, None),
                )
        except _PROBE_TRANSPORT_ERRORS:
            return _unreachable(provider.display_name)
        return _classify(provider.display_name, response.status_code)

    return probe


async def _probe_newsapi(credentials: dict[str, str]) -> ProbeResult:
    """Validate a NewsAPI key via a 1-article top-headlines lookup.

    Mirrors ``tools/research/account_research/sources/news_api.py`` (apiKey query
    param at ``https://newsapi.org/v2``). ``pageSize=1`` keeps it quota-light.
    """
    if "api_key" not in credentials:
        return _missing_field("NewsAPI", "api_key")
    api_key = credentials["api_key"]
    params = {"country": "us", "pageSize": 1, "apiKey": api_key}
    try:
        async with _new_client() as client:
            response = await client.get("https://newsapi.org/v2/top-headlines", params=params)
    except _PROBE_TRANSPORT_ERRORS:
        return _unreachable("NewsAPI")
    return _classify("NewsAPI", response.status_code)


async def _probe_x_bearer_token(credentials: dict[str, str]) -> ProbeResult:
    """Validate an X bearer token via a single public user lookup.

    Mirrors ``tools/research/account_research/sources/x_api.py`` (Bearer auth at
    ``https://api.x.com/2``). A user-by-username lookup is the cheapest
    authenticated read and returns 401/403 for a bad/under-scoped token.
    """
    if "api_key" not in credentials:
        return _missing_field("X", "api_key")
    bearer_token = credentials["api_key"]
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "User-Agent": "AgentFlow IntegrationProbe/1.0",
    }
    try:
        async with _new_client() as client:
            response = await client.get(
                "https://api.x.com/2/users/by/username/x",
                headers=headers,
            )
    except _PROBE_TRANSPORT_ERRORS:
        return _unreachable("X")
    return _classify("X", response.status_code)


async def _probe_reddit(credentials: dict[str, str]) -> ProbeResult:
    """Validate Reddit credentials by obtaining a client-credentials token.

    Mirrors ``tools/research/account_research/sources/reddit.py``: HTTP Basic
    auth(client_id, client_secret) + User-Agent header against
    ``https://www.reddit.com/api/v1/access_token`` with
    ``grant_type=client_credentials``. Obtaining the token validates all three
    fields at once; a 401 means the id/secret pair is rejected.
    """
    for required in ("client_id", "client_secret", "user_agent"):
        if required not in credentials:
            return _missing_field("Reddit", required)
    client_id = credentials["client_id"]
    client_secret = credentials["client_secret"]
    user_agent = credentials["user_agent"]

    auth_b64 = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode("utf-8")
    headers = {
        "Authorization": f"Basic {auth_b64}",
        "User-Agent": user_agent,
    }
    data = {"grant_type": "client_credentials"}
    try:
        async with _new_client() as client:
            response = await client.post(
                "https://www.reddit.com/api/v1/access_token",
                headers=headers,
                data=data,
            )
    except _PROBE_TRANSPORT_ERRORS:
        return _unreachable("Reddit")

    if response.status_code in _AUTH_FAILURE_STATUSES:
        return _auth_failure()
    if not (200 <= response.status_code < 300):
        return _status_failure("Reddit", response.status_code)

    # Reddit can return 200 with an ``error`` payload (e.g. invalid grant) rather
    # than a token; treat a missing access_token as an auth failure.
    try:
        token_payload = response.json()
    except ValueError:
        return _status_failure("Reddit", response.status_code)
    if isinstance(token_payload, dict) and token_payload.get("access_token"):
        return _ok()
    return _auth_failure()


async def _probe_theirstack(credentials: dict[str, str]) -> ProbeResult:
    """Validate a TheirStack key via a zero-result job search.

    Mirrors ``tools/research/account_research/sources/theirstack.py`` (Bearer
    auth at ``https://api.theirstack.com``, POST /v1/jobs/search). TheirStack
    bills 1 credit per *returned* job, so a deliberately non-matching filter
    keeps the probe free while still requiring a valid key (401 on a bad one).
    """
    if "api_key" not in credentials:
        return _missing_field("TheirStack", "api_key")
    api_key = credentials["api_key"]
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "AgentFlow IntegrationProbe/1.0",
    }
    # limit=1 with a non-matching domain returns 0 jobs -> 0 credits consumed.
    payload = {
        "limit": 1,
        "posted_at_max_age_days": 1,
        "company_domain_or": ["agentflow-integration-probe.invalid"],
    }
    try:
        async with _new_client() as client:
            response = await client.post(
                "https://api.theirstack.com/v1/jobs/search",
                headers=headers,
                json=payload,
            )
    except _PROBE_TRANSPORT_ERRORS:
        return _unreachable("TheirStack")
    return _classify("TheirStack", response.status_code)


async def _probe_technologychecker(credentials: dict[str, str]) -> ProbeResult:
    """Validate a TechnologyChecker key via a single cached-domain lookup.

    Mirrors ``tools/research/account_research/sources/technology_checker.py``
    (Bearer auth at ``https://api.technologychecker.io``, GET /v1/domain/{domain}).
    A 404 (domain not found) still proves the key authenticates, so only
    401/403 count as auth failure.
    """
    if "api_key" not in credentials:
        return _missing_field("TechnologyChecker", "api_key")
    api_key = credentials["api_key"]
    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "AgentFlow IntegrationProbe/1.0",
    }
    try:
        async with _new_client() as client:
            response = await client.get(
                "https://api.technologychecker.io/v1/domain/example.com",
                headers=headers,
            )
    except _PROBE_TRANSPORT_ERRORS:
        return _unreachable("TechnologyChecker")
    if response.status_code == 404:
        # Authenticated, record just not present — the key is valid.
        return _ok()
    return _classify("TechnologyChecker", response.status_code)


async def _probe_opencorporates(credentials: dict[str, str]) -> ProbeResult:
    """Validate an OpenCorporates token via a 1-result company search.

    Mirrors ``tools/research/account_research/sources/opencorporates.py``
    (api_token query param at ``https://api.opencorporates.com/v0.4``). A bad
    token returns 401; a valid token returns 200. OpenCorporates uses 403 for a
    rate/credit limit (500/month free tier), not invalid credentials — matching
    the consuming tool's ``403 -> rate limit`` / ``401 -> invalid key`` split —
    so a quota-limited but valid token must not be reported as invalid.
    """
    if "api_key" not in credentials:
        return _missing_field("OpenCorporates", "api_key")
    api_token = credentials["api_key"]
    params = {"q": "test", "per_page": 1, "api_token": api_token}
    headers = {"User-Agent": "AccountResearch/1.0"}
    try:
        async with _new_client() as client:
            response = await client.get(
                "https://api.opencorporates.com/v0.4/companies/search",
                params=params,
                headers=headers,
            )
    except _PROBE_TRANSPORT_ERRORS:
        return _unreachable("OpenCorporates")
    if response.status_code == 403:
        # 403 = rate/credit limit on a token that *did* authenticate; the key is
        # valid, so treat this as a successful probe rather than auth failure.
        return _ok()
    return _classify("OpenCorporates", response.status_code)


async def _probe_openweather(credentials: dict[str, str]) -> ProbeResult:
    """Validate an OpenWeather key via a single current-weather lookup.

    Mirrors ``tools/basic/weather.py`` (appid query param at
    ``https://api.openweathermap.org/data/2.5/weather``). A bad key returns 401.
    """
    if "api_key" not in credentials:
        return _missing_field("OpenWeather", "api_key")
    api_key = credentials["api_key"]
    params = {"q": "London", "appid": api_key}
    headers = {"User-Agent": "AgentFlow-Weather-Tool/1.0"}
    try:
        async with _new_client() as client:
            response = await client.get(
                "https://api.openweathermap.org/data/2.5/weather",
                params=params,
                headers=headers,
            )
    except _PROBE_TRANSPORT_ERRORS:
        return _unreachable("OpenWeather")
    return _classify("OpenWeather", response.status_code)


# YouTube 403 reasons that mean "the key authenticated but the request was
# throttled/over quota", not "the key is invalid". Google surfaces these in the
# JSON error body's ``errors[].reason``.
_YOUTUBE_QUOTA_REASONS = frozenset(
    {"quotaexceeded", "ratelimitexceeded", "dailylimitexceeded", "userratelimitexceeded"}
)


def _youtube_403_reasons(response: httpx.Response) -> set[str]:
    """Extract lowercased ``errors[].reason`` values from a YouTube error body."""
    try:
        body = response.json()
    except ValueError:
        return set()
    if not isinstance(body, dict):
        return set()
    error_block = body.get("error")
    errors = error_block.get("errors") if isinstance(error_block, dict) else None
    if not isinstance(errors, list):
        return set()
    reasons: set[str] = set()
    for entry in errors:
        if isinstance(entry, dict):
            reason = entry.get("reason")
            if isinstance(reason, str):
                reasons.add(reason.lower())
    return reasons


async def _probe_youtube(credentials: dict[str, str]) -> ProbeResult:
    """Validate a YouTube Data API key via a 1-unit i18nLanguages lookup.

    Mirrors ``tools/youtube/client_singleton.py`` (key query param at
    ``https://www.googleapis.com/youtube/v3``) but uses ``i18nLanguages.list``
    (1 quota unit) instead of ``search.list`` (100 units) so a connection test
    is quota-light. Google returns 400 (keyInvalid) for a bad key, so 400 is
    treated as auth failure alongside 401. A 403 is ambiguous — it covers both a
    genuinely forbidden key and a quota/rate limit on a *valid* key — so the
    error body's ``errors[].reason`` is inspected and quota/rate-limit reasons
    are treated as a successful (authenticated) probe.
    """
    if "api_key" not in credentials:
        return _missing_field("YouTube", "api_key")
    api_key = credentials["api_key"]
    params = {
        "part": "snippet",
        "key": api_key,
    }
    try:
        async with _new_client() as client:
            response = await client.get(
                "https://www.googleapis.com/youtube/v3/i18nLanguages",
                params=params,
            )
    except _PROBE_TRANSPORT_ERRORS:
        return _unreachable("YouTube")
    # Google surfaces an invalid key as 400 (keyInvalid) in addition to 401.
    if response.status_code == 400:
        return _auth_failure()
    if response.status_code == 403:
        # Quota/rate-limit 403s mean the key authenticated; only a genuine
        # forbidden 403 (no quota reason) is an auth failure.
        if _youtube_403_reasons(response) & _YOUTUBE_QUOTA_REASONS:
            return _ok()
        return _auth_failure()
    return _classify("YouTube", response.status_code)


async def _probe_alpaca(credentials: dict[str, str]) -> ProbeResult:
    """Validate Alpaca credentials via a read-only paper account lookup."""
    for required in ("api_key_id", "secret_key"):
        if required not in credentials:
            return _missing_field(ALPACA_DISPLAY_NAME, required)
    headers = {
        "APCA-API-KEY-ID": credentials["api_key_id"],
        "APCA-API-SECRET-KEY": credentials["secret_key"],
    }
    try:
        async with _new_client() as client:
            response = await client.get(ALPACA_ACCOUNT_ENDPOINT, headers=headers)
    except _PROBE_TRANSPORT_ERRORS:
        return _unreachable(ALPACA_DISPLAY_NAME)
    return _classify(ALPACA_DISPLAY_NAME, response.status_code)


INTEGRATION_PROBES: dict[str, ProbeFn] = {
    **{provider_id: _web_search_probe(provider) for provider_id, provider in WEB_SEARCH_PROVIDERS.items()},
    "newsapi": _probe_newsapi,
    "x_bearer_token": _probe_x_bearer_token,
    "reddit": _probe_reddit,
    "alpaca": _probe_alpaca,
    "theirstack": _probe_theirstack,
    "technologychecker": _probe_technologychecker,
    "opencorporates": _probe_opencorporates,
    "openweather": _probe_openweather,
    "youtube": _probe_youtube,
}


def register_integration_probe(probe_id: str, probe: ProbeFn) -> None:
    """Register a customer integration probe without replacing a built-in probe."""
    IntegrationProbeBinding(probe_id=probe_id)
    if not callable(probe):
        raise TypeError("probe must be callable")
    if probe_id in INTEGRATION_PROBES:
        raise ValueError(f"Integration probe {probe_id!r} is already registered")
    INTEGRATION_PROBES[probe_id] = probe


def validate_integration_probe_bindings() -> None:
    """Fail startup when a manifest references a probe that was not registered."""
    from framework.integrations.manifests import INTEGRATION_MANIFESTS

    missing = {
        manifest.provider_id: manifest.probe.probe_id
        for manifest in INTEGRATION_MANIFESTS.values()
        if manifest.probe is not None and manifest.probe.probe_id not in INTEGRATION_PROBES
    }
    if missing:
        raise ValueError(f"Integration manifests reference unregistered probes: {missing}")


async def run_integration_probe(integration_id: str, credentials: dict[str, str]) -> ProbeResult:
    """Run the live connection probe for ``integration_id``.

    ``credentials`` maps each field id to its already-resolved plaintext value.
    Raises ``ValueError`` for an unknown integration id (the spec drifted from
    the probe registry). Probe-internal HTTP/transport failures are folded into
    a ``ProbeResult`` rather than raised.
    """
    manifest = get_integration_manifest(integration_id)
    if manifest.probe is None:
        raise ValueError(f"No connection probe configured for integration id {integration_id!r}.")
    probe = INTEGRATION_PROBES.get(manifest.probe.probe_id)
    if probe is None:
        supported = ", ".join(sorted(INTEGRATION_PROBES))
        raise ValueError(
            f"No connection probe for integration id {integration_id!r} "
            f"(probe id {manifest.probe.probe_id!r}). Supported: {supported}"
        )
    return await probe(credentials)
