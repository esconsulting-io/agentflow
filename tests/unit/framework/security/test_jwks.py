"""The async JWKS cache verifies tokens on the event loop and fetches only when a kid is unknown."""

import asyncio
import json

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
import pytest

from agentflow_core.security.jwks import AsyncJwksCache


def _key_set(*pairs):
    keys = []
    for kid, private_key in pairs:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
        keys.append(jwk | {"kid": kid, "use": "sig", "alg": "RS256"})
    return {"keys": keys}


async def test_known_kid_is_served_from_cache_and_unknown_kid_refreshes_once():
    first = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    second = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    published = [("k1", first)]
    fetches: list[str] = []

    async def fetch(url):
        fetches.append(url)
        return _key_set(*published)

    cache = AsyncJwksCache("https://issuer.example.test/jwks.json", fetch=fetch, refresh_cooldown=0)
    token = jwt.encode({"sub": "a"}, first, algorithm="RS256", headers={"kid": "k1"})
    results = await asyncio.gather(*(cache.signing_key(token) for _ in range(5)))
    assert {result.key_id for result in results} == {"k1"}
    assert len(fetches) == 1

    published.append(("k2", second))
    rotated = jwt.encode({"sub": "a"}, second, algorithm="RS256", headers={"kid": "k2"})
    assert (await cache.signing_key(rotated)).key_id == "k2"
    assert len(fetches) == 2
    await cache.signing_key(token)
    assert len(fetches) == 2


async def test_unknown_kid_inside_the_cooldown_does_not_fetch_again():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    fetches = 0

    async def fetch(_url):
        nonlocal fetches
        fetches += 1
        return _key_set(("k1", key))

    cache = AsyncJwksCache("https://issuer.example.test/jwks.json", fetch=fetch, refresh_cooldown=3600)
    await cache.signing_key(jwt.encode({}, key, algorithm="RS256", headers={"kid": "k1"}))
    for _ in range(3):
        with pytest.raises(jwt.PyJWKClientError):
            await cache.signing_key(jwt.encode({}, key, algorithm="RS256", headers={"kid": "forged"}))
    assert fetches == 1


async def test_fetch_failure_is_pyjwt_connection_error():
    async def fetch(_url):
        raise OSError("unreachable")

    cache = AsyncJwksCache("https://issuer.example.test/jwks.json", fetch=fetch)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(jwt.PyJWKClientConnectionError):
        await cache.signing_key(jwt.encode({}, key, algorithm="RS256", headers={"kid": "k1"}))
