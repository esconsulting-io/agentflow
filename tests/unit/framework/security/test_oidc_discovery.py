"""OIDC discovery: the issuer must match exactly, jwks_uri is safety-checked, results are cached and fetches shared."""

from __future__ import annotations

import asyncio

import pytest

from agentflow_core.security.oidc_discovery import OidcDiscoveryCache, OidcDiscoveryError

ISSUER = "https://idp.example.test/realms/acme"
# Public IP literals keep the URL-safety check off DNS.
PUBLIC_JWKS_URI = "https://93.184.215.14/realms/acme/protocol/openid-connect/certs"


class _Discovery:
    """A fake discovery endpoint that counts fetches and can be held open to overlap callers."""

    def __init__(self, document: object) -> None:
        self.document = document
        self.urls: list[str] = []
        self.release = asyncio.Event()
        self.release.set()

    async def fetch(self, url: str) -> object:
        self.urls.append(url)
        await self.release.wait()
        if isinstance(self.document, Exception):
            raise self.document
        return self.document


def _cache(
    discovery: _Discovery, *, private: bool = False, ttl: float = 3600.0, cooldown: float = 30.0
) -> OidcDiscoveryCache:
    return OidcDiscoveryCache(
        fetch=discovery.fetch, allow_private_network=lambda: private, ttl=ttl, failure_cooldown=cooldown
    )


async def test_discovery_reads_the_issuers_well_known_document_and_caches_it():
    discovery = _Discovery({"issuer": ISSUER, "jwks_uri": PUBLIC_JWKS_URI, "token_endpoint": f"{ISSUER}/token"})
    cache = _cache(discovery)

    first = await cache.metadata(ISSUER)
    second = await cache.metadata(ISSUER)

    assert first is second
    assert first.jwks_uri == PUBLIC_JWKS_URI
    assert first.token_endpoint == f"{ISSUER}/token"
    assert discovery.urls == [f"{ISSUER}/.well-known/openid-configuration"]


async def test_discovery_metadata_is_fetched_again_once_the_ttl_has_passed():
    discovery = _Discovery({"issuer": ISSUER, "jwks_uri": PUBLIC_JWKS_URI})
    cache = _cache(discovery, ttl=0.0)

    await cache.metadata(ISSUER)
    await cache.metadata(ISSUER)

    assert len(discovery.urls) == 2


@pytest.mark.protected_behavior("oidc-discovery-issuer-must-match-exactly")
@pytest.mark.parametrize(
    "returned_issuer",
    [f"{ISSUER}/", "https://idp.example.test/realms/other", ISSUER.upper(), None],
    ids=["trailing-slash", "other-issuer", "case", "missing"],
)
async def test_discovery_requires_the_document_issuer_to_equal_the_configured_issuer_exactly(returned_issuer):
    document = {"jwks_uri": PUBLIC_JWKS_URI}
    if returned_issuer is not None:
        document["issuer"] = returned_issuer
    cache = _cache(_Discovery(document))

    with pytest.raises(OidcDiscoveryError, match="issuer does not equal the configured issuer"):
        await cache.metadata(ISSUER)


@pytest.mark.parametrize(
    "jwks_uri, message",
    [
        ("http://93.184.215.14/certs", "must use https"),
        ("https://10.0.0.5/certs", "is not allowed"),
        ("https://localhost/certs", "is not allowed"),
        ("https://user:secret@93.184.215.14/certs", "without credentials"),
        ("file:///etc/keys.json", "without credentials"),
    ],
)
async def test_discovery_refuses_a_jwks_uri_that_could_reach_a_private_network(jwks_uri, message):
    cache = _cache(_Discovery({"issuer": ISSUER, "jwks_uri": jwks_uri}))

    with pytest.raises(OidcDiscoveryError, match=message):
        await cache.metadata(ISSUER)


async def test_local_development_accepts_a_private_http_jwks_uri():
    jwks_uri = "http://keycloak:8080/realms/acme/protocol/openid-connect/certs"
    cache = _cache(_Discovery({"issuer": ISSUER, "jwks_uri": jwks_uri}), private=True)

    assert (await cache.metadata(ISSUER)).jwks_uri == jwks_uri


@pytest.mark.parametrize(
    "document",
    [ConnectionError("unreachable"), ["not", "an", "object"], {"issuer": ISSUER}, {"issuer": ISSUER, "jwks_uri": ""}],
    ids=["fetch-error", "not-object", "no-jwks-uri", "empty-jwks-uri"],
)
async def test_discovery_failures_raise_discovery_errors(document):
    cache = _cache(_Discovery(document))

    with pytest.raises(OidcDiscoveryError):
        await cache.metadata(ISSUER)


async def test_a_discovery_failure_is_remembered_for_the_cooldown_instead_of_refetched_per_request():
    discovery = _Discovery(ConnectionError("unreachable"))
    cache = _cache(discovery, cooldown=60.0)

    for _ in range(3):
        with pytest.raises(OidcDiscoveryError, match="ConnectionError"):
            await cache.metadata(ISSUER)

    assert len(discovery.urls) == 1


@pytest.mark.parametrize("private", [False, True], ids=["public-only", "local-development"])
@pytest.mark.parametrize("jwks_uri", ["https://[broken/certs", "https://93.184.215.14:port/certs"])
async def test_a_malformed_jwks_uri_is_a_remembered_discovery_failure(jwks_uri, private):
    discovery = _Discovery({"issuer": ISSUER, "jwks_uri": jwks_uri})
    cache = _cache(discovery, private=private, cooldown=60.0)

    for _ in range(3):
        with pytest.raises(OidcDiscoveryError, match="malformed"):
            await cache.metadata(ISSUER)

    assert len(discovery.urls) == 1


async def test_a_jwks_uri_host_that_cannot_be_encoded_is_a_remembered_discovery_failure():
    # The resolver raises UnicodeError for an empty label before any DNS query.
    discovery = _Discovery({"issuer": ISSUER, "jwks_uri": "https://idp..example.test/certs"})
    cache = _cache(discovery, cooldown=60.0)

    for _ in range(3):
        with pytest.raises(OidcDiscoveryError, match="is not allowed"):
            await cache.metadata(ISSUER)

    assert len(discovery.urls) == 1


async def test_discovery_is_retried_after_the_failure_cooldown():
    discovery = _Discovery(ConnectionError("unreachable"))
    cache = _cache(discovery, cooldown=0.0)

    with pytest.raises(OidcDiscoveryError):
        await cache.metadata(ISSUER)
    discovery.document = {"issuer": ISSUER, "jwks_uri": PUBLIC_JWKS_URI}

    assert (await cache.metadata(ISSUER)).jwks_uri == PUBLIC_JWKS_URI
    assert len(discovery.urls) == 2


async def test_an_unreachable_refresh_keeps_the_issuers_last_checked_metadata_until_the_next_attempt():
    discovery = _Discovery({"issuer": ISSUER, "jwks_uri": PUBLIC_JWKS_URI})
    stale: list[tuple[str, str]] = []
    cache = OidcDiscoveryCache(
        fetch=discovery.fetch,
        allow_private_network=lambda: False,
        ttl=0.0,
        failure_cooldown=60.0,
        on_stale_metadata=lambda issuer, failure: stale.append((issuer, failure)),
    )
    first = await cache.metadata(ISSUER)
    discovery.document = ConnectionError("unreachable")

    assert await cache.metadata(ISSUER) is first
    assert await cache.metadata(ISSUER) is first
    assert len(discovery.urls) == 2
    assert stale == [(ISSUER, "Discovery document fetch failed: ConnectionError")]


async def test_a_retry_after_an_unreachable_refresh_replaces_the_kept_metadata():
    discovery = _Discovery({"issuer": ISSUER, "jwks_uri": PUBLIC_JWKS_URI})
    cache = _cache(discovery, ttl=0.0, cooldown=0.0)
    first = await cache.metadata(ISSUER)
    discovery.document = ConnectionError("unreachable")
    assert await cache.metadata(ISSUER) is first
    rotated_jwks_uri = f"{PUBLIC_JWKS_URI}/rotated"
    discovery.document = {"issuer": ISSUER, "jwks_uri": rotated_jwks_uri}

    refreshed = await cache.metadata(ISSUER)

    assert refreshed.jwks_uri == rotated_jwks_uri
    assert len(discovery.urls) == 3


@pytest.mark.parametrize(
    "document",
    [
        {"issuer": f"{ISSUER}/other", "jwks_uri": PUBLIC_JWKS_URI},
        {"issuer": ISSUER, "jwks_uri": "https://10.0.0.5/certs"},
        {"issuer": ISSUER, "jwks_uri": "http://93.184.215.14/certs"},
        ["not", "an", "object"],
    ],
    ids=["other-issuer", "private-jwks-uri", "http-jwks-uri", "not-an-object"],
)
async def test_a_refreshed_document_that_fails_a_check_drops_the_last_checked_metadata(document):
    discovery = _Discovery({"issuer": ISSUER, "jwks_uri": PUBLIC_JWKS_URI})
    cache = _cache(discovery, ttl=0.0, cooldown=60.0)
    await cache.metadata(ISSUER)
    discovery.document = document

    for _ in range(2):
        with pytest.raises(OidcDiscoveryError):
            await cache.metadata(ISSUER)
    assert len(discovery.urls) == 2


async def test_concurrent_discovery_misses_share_one_fetch():
    discovery = _Discovery({"issuer": ISSUER, "jwks_uri": PUBLIC_JWKS_URI})
    discovery.release.clear()
    cache = _cache(discovery)

    waiters = [asyncio.create_task(cache.metadata(ISSUER)) for _ in range(5)]
    await asyncio.sleep(0)
    discovery.release.set()
    results = await asyncio.gather(*waiters)

    assert len(discovery.urls) == 1
    assert {result.jwks_uri for result in results} == {PUBLIC_JWKS_URI}


async def test_one_cancelled_waiter_does_not_cancel_the_shared_fetch():
    discovery = _Discovery({"issuer": ISSUER, "jwks_uri": PUBLIC_JWKS_URI})
    discovery.release.clear()
    cache = _cache(discovery)

    cancelled = asyncio.create_task(cache.metadata(ISSUER))
    survivor = asyncio.create_task(cache.metadata(ISSUER))
    await asyncio.sleep(0)
    cancelled.cancel()
    discovery.release.set()

    assert (await survivor).jwks_uri == PUBLIC_JWKS_URI
    assert len(discovery.urls) == 1
