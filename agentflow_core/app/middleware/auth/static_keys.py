"""Verify user tokens signed with a static key: ``AGENTFLOW_AUTH_STATIC_*``, for issuers without a JWKS endpoint.

This verifier shares nothing with the JWKS verifier: no key is fetched, and the one configured algorithm decides whether
the key is a shared secret or a public key. Key material that does not fit the algorithm fails startup. Errors name the
variable and never include a key.
"""

from __future__ import annotations

import base64
import binascii
import functools
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import load_pem_public_key
import jwt

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.middleware.auth.trust import is_machine_credential
from agentflow_core.app.middleware.auth.verifiers import MACHINE_TOKEN_ON_USER_PATH_DETAIL
from agentflow_core.config.auth_issuers import issuer_key, load_json
from agentflow_core.config.auth_static import SYMMETRIC_JWT_ALGORITHMS, StaticKey, StaticKeyIssuer, static_key_issuer
from agentflow_core.config.settings import Settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_session_tokens import RUNTIME_LOCAL_SESSION_SECRET, RUNTIME_SESSION_TOKEN_USE

REQUIRED_CLAIMS = ("exp", "sub", "iss", "aud")


def _base64_decoded(value: str) -> bytes | None:
    """The bytes of ``value`` as base64 or base64url, with or without padding; None when it is neither."""
    compact = "".join(value.split()).rstrip("=").replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(compact + "=" * (-len(compact) % 4), validate=True)
    except (binascii.Error, ValueError):
        return None


def _load_secret(key: StaticKey, algorithm: str) -> bytes:
    """The HMAC secret's bytes; refuse a key document, whose content is public or guessable.

    PyJWT refuses PEM, SSH, DER and JWK documents. Two more forms reach an environment value: the bare base64 of a key
    (as Keycloak and ``x5c`` show it), and a PEM cut to its constant first line by an env-file parser.
    """
    value = key.value.get_secret_value()
    hmac_algorithm = jwt.get_algorithm_by_name(algorithm)
    try:
        if "-----BEGIN" in value:
            raise jwt.InvalidKeyError("PEM")
        if decoded := _base64_decoded(value):
            hmac_algorithm.prepare_key(decoded)
        return hmac_algorithm.prepare_key(value)
    except jwt.InvalidKeyError:
        raise RuntimeError(
            f"{key.setting} holds a public key, private key or certificate, not a shared secret. An {algorithm} secret "
            "must be random, and an asymmetric public key belongs in AGENTFLOW_AUTH_STATIC_PUBLIC_KEY"
        ) from None


def _parse_jwk(value: str, *, setting: str, algorithm: str) -> dict[str, Any]:
    jwk = load_json(value, setting)
    if not isinstance(jwk, dict) or "kty" not in jwk:
        raise RuntimeError(f"{setting} must hold one JWK object with a kty, not a key set")
    if "d" in jwk:
        raise RuntimeError(f"{setting} holds a private key; configure only the public key")
    for member, expected in (("use", "sig"), ("alg", algorithm)):
        if jwk.get(member, expected) != expected:
            raise RuntimeError(f"{setting} is a JWK whose {member} is not {expected!r}")
    return jwk


def _load_public_key(key: StaticKey, algorithm: str) -> Any:
    """The public key, of the type and curve ``algorithm`` verifies with."""
    value = key.value.get_secret_value()
    public_key_algorithm = jwt.get_algorithm_by_name(algorithm)
    if "PRIVATE KEY-----" in value:
        raise RuntimeError(f"{key.setting} holds a private key; configure only the public key")
    is_jwk = value.lstrip().startswith("{")
    jwk = _parse_jwk(value, setting=key.setting, algorithm=algorithm) if is_jwk else None
    try:
        loaded = load_pem_public_key(value.encode()) if jwk is None else public_key_algorithm.from_jwk(jwk)
        public_key = public_key_algorithm.prepare_key(loaded)
    except (jwt.InvalidKeyError, UnsupportedAlgorithm, TypeError, ValueError):
        raise RuntimeError(
            f"{key.setting} is not a public key for {algorithm}: it must be a PEM public key with real line breaks, or "
            "one JWK as JSON on a single line"
        ) from None
    if weakness := public_key_algorithm.check_key_length(public_key):
        raise RuntimeError(f"{key.setting} is too weak: {weakness}")
    return public_key


@functools.lru_cache(maxsize=8)
def _verification_key(key: StaticKey, algorithm: str) -> Any:
    """The parsed key for ``jwt.decode``, cached by its setting and value."""
    return _load_secret(key, algorithm) if algorithm in SYMMETRIC_JWT_ALGORITHMS else _load_public_key(key, algorithm)


def validate_static_keys(configuration: Settings) -> None:
    """Fail startup on an unusable static key, or a static secret that also signs AgentFlow's own tokens.

    The comparison runs here rather than in a ``Settings`` validator: ``Settings`` must accept any value for a secret.
    """
    static = static_key_issuer(configuration)
    if static is None:
        return
    for key in static.keys:
        _verification_key(key, static.algorithm)
    if not static.symmetric:
        return
    own_secrets = {"the built-in local-development runtime session secret": RUNTIME_LOCAL_SESSION_SECRET}
    for name, configured in (
        ("AGENTFLOW_RUNTIME_SESSION_SECRET", configuration.AGENTFLOW_RUNTIME_SESSION_SECRET),
        ("AGENT_MCP_TOKEN_SECRET", configuration.AGENT_MCP_TOKEN_SECRET),
    ):
        if configured is not None:
            own_secrets[name] = configured.get_secret_value().strip()
    for key in static.keys:
        for name, secret in own_secrets.items():
            if key.value.get_secret_value() == secret:
                raise RuntimeError(
                    f"{key.setting} must differ from {name}, because a shared value would let one kind of token "
                    "pass as another"
                )


def _decode(token: str, static: StaticKeyIssuer) -> dict:
    """The claims of a token one of the static keys signed; only a signature mismatch moves on to the previous key."""
    issuer = issuer_key(static.issuer)
    for key in static.keys:
        try:
            return jwt.decode(
                token,
                _verification_key(key, static.algorithm),
                algorithms=[static.algorithm],
                audience=list(static.audiences),
                issuer=(static.issuer, issuer, f"{issuer}/"),
                options={"require": list(REQUIRED_CLAIMS)},
            )
        except jwt.InvalidSignatureError:
            continue
    raise jwt.InvalidSignatureError("Signature verification failed")


def verify_static_key_token(token: str, static: StaticKeyIssuer) -> dict:
    """Verify a token that names the static-key issuer as a user token and return its claims.

    The signature, ``exp``, ``iss``, ``aud`` and ``sub`` are always required. A runtime-session token, or a token with
    the shape of a machine credential, is refused: static keys sign user tokens only. Nothing falls back to another
    verifier.
    """
    try:
        claims = _decode(token, static)
    except jwt.ExpiredSignatureError:
        raise ApiError(401, ErrorCode.USER_TOKEN_EXPIRED, "User token has expired") from None
    except jwt.InvalidTokenError:
        raise ApiError(401, ErrorCode.USER_TOKEN_INVALID, "Invalid user token") from None
    if str(claims.get("token_use") or "").strip() == RUNTIME_SESSION_TOKEN_USE:
        raise ApiError(401, ErrorCode.USER_TOKEN_INVALID, "Invalid user token")
    if is_machine_credential(claims):
        raise ApiError(403, ErrorCode.MACHINE_TOKEN_FORBIDDEN, MACHINE_TOKEN_ON_USER_PATH_DETAIL)
    return claims
