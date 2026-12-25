"""The static-key issuer: one issuer whose user tokens are signed with a configured shared secret or key pair.

``AGENTFLOW_AUTH_STATIC_*`` (docs/authentication.md) names the issuer, its audiences, provider label and algorithm, and
exactly one current key: a shared secret for ``HS*`` or a public key for an asymmetric algorithm. A previous key of the
same kind keeps tokens signed before a rotation valid. Errors name variables and never include a key.

This module checks everything that needs no key parsing. ``app.middleware.auth.static_keys`` loads the key material and
compares the secret with AgentFlow's own signing secrets at application startup. It is a leaf of ``config/``: it imports
only the standard library, pydantic and ``config/``.
"""

from __future__ import annotations

from dataclasses import dataclass
import functools
from typing import Protocol

from pydantic import SecretStr

from agentflow_core.config.auth_issuers import (
    ASYMMETRIC_JWT_ALGORITHMS,
    is_unpadded,
    issuer_key,
    load_json,
    unique_strings,
    validate_provider,
)

STATIC_ISSUER_SETTING = "AGENTFLOW_AUTH_STATIC_ISSUER"
STATIC_AUDIENCES_SETTING = "AGENTFLOW_AUTH_STATIC_AUDIENCES"
STATIC_PROVIDER_SETTING = "AGENTFLOW_AUTH_STATIC_PROVIDER"
STATIC_ALGORITHM_SETTING = "AGENTFLOW_AUTH_STATIC_ALGORITHM"
STATIC_SECRET_SETTING = "AGENTFLOW_AUTH_STATIC_SECRET"
STATIC_PUBLIC_KEY_SETTING = "AGENTFLOW_AUTH_STATIC_PUBLIC_KEY"
STATIC_PREVIOUS_SECRET_SETTING = "AGENTFLOW_AUTH_STATIC_PREVIOUS_SECRET"
STATIC_PREVIOUS_PUBLIC_KEY_SETTING = "AGENTFLOW_AUTH_STATIC_PREVIOUS_PUBLIC_KEY"

# Verified with a shared secret. Only the static-key verifier accepts them, and never together with a public key.
SYMMETRIC_JWT_ALGORITHMS = frozenset({"HS256", "HS384", "HS512"})
STATIC_SECRET_MIN_BYTES = 32
DEFAULT_STATIC_PROVIDER = "jwt"


class StaticKeyConfiguration(Protocol):
    """The ``Settings`` attributes of the static-key issuer."""

    AGENTFLOW_AUTH_STATIC_ISSUER: str | None
    AGENTFLOW_AUTH_STATIC_AUDIENCES: str | None
    AGENTFLOW_AUTH_STATIC_PROVIDER: str | None
    AGENTFLOW_AUTH_STATIC_ALGORITHM: str | None
    AGENTFLOW_AUTH_STATIC_SECRET: SecretStr | None
    AGENTFLOW_AUTH_STATIC_PUBLIC_KEY: SecretStr | None
    AGENTFLOW_AUTH_STATIC_PREVIOUS_SECRET: SecretStr | None
    AGENTFLOW_AUTH_STATIC_PREVIOUS_PUBLIC_KEY: SecretStr | None


@dataclass(frozen=True, slots=True)
class StaticKey:
    """A configured key and the variable that holds it; ``value`` never renders."""

    setting: str
    value: SecretStr


@dataclass(frozen=True, slots=True)
class StaticKeyIssuer:
    """Whose tokens to accept, the one algorithm that signs them and the keys that verify them."""

    issuer: str
    audiences: tuple[str, ...]
    provider: str
    algorithm: str
    # The current key, then the previous one when a rotation is in progress.
    keys: tuple[StaticKey, ...]

    @property
    def symmetric(self) -> bool:
        return self.algorithm in SYMMETRIC_JWT_ALGORITHMS

    def issued(self, issuer: object) -> bool:
        """Whether a token's or principal's ``issuer`` names this issuer, after normalization."""
        return isinstance(issuer, str) and issuer_key(issuer) == issuer_key(self.issuer)


def _audiences(raw: str) -> tuple[str, ...]:
    payload = load_json(raw, STATIC_AUDIENCES_SETTING)
    if not isinstance(payload, list) or not payload or not all(isinstance(audience, str) for audience in payload):
        raise RuntimeError(f'{STATIC_AUDIENCES_SETTING} must be a JSON array of audiences, such as ["agentflow"]')
    return unique_strings(payload, field="audiences", setting_name=STATIC_AUDIENCES_SETTING)


def _provider(provider: str | None) -> str:
    if provider is None:
        return DEFAULT_STATIC_PROVIDER
    if provider == "auth0":
        raise RuntimeError(f"{STATIC_PROVIDER_SETTING} must not be 'auth0': static-key tokens are not Auth0 identities")
    return validate_provider(provider, setting_name=STATIC_PROVIDER_SETTING)


def _keys(algorithm: str, configured: dict[str, SecretStr]) -> tuple[StaticKey, ...]:
    """The current and previous key, which must all be of the kind ``algorithm`` verifies with."""
    if algorithm in SYMMETRIC_JWT_ALGORITHMS:
        names = (STATIC_SECRET_SETTING, STATIC_PREVIOUS_SECRET_SETTING)
    elif algorithm in ASYMMETRIC_JWT_ALGORITHMS:
        names = (STATIC_PUBLIC_KEY_SETTING, STATIC_PREVIOUS_PUBLIC_KEY_SETTING)
    else:
        raise RuntimeError(
            f"{STATIC_ALGORITHM_SETTING} must be one of "
            f"{', '.join(sorted(SYMMETRIC_JWT_ALGORITHMS | ASYMMETRIC_JWT_ALGORITHMS))}"
        )
    mismatched = [name for name in configured if name not in names]
    if mismatched:
        raise RuntimeError(
            f"{STATIC_ALGORITHM_SETTING}={algorithm} verifies tokens with {names[0]}: remove {' and '.join(mismatched)}"
        )
    return tuple(StaticKey(setting=name, value=configured[name]) for name in names if name in configured)


def _check_secret(key: StaticKey) -> None:
    secret = key.value.get_secret_value()
    if not is_unpadded(secret):
        raise RuntimeError(f"{key.setting} must not be empty or have surrounding whitespace")
    try:
        size = len(secret.encode())
    except UnicodeEncodeError:
        raise RuntimeError(f"{key.setting} must be valid UTF-8 text") from None
    if size < STATIC_SECRET_MIN_BYTES:
        raise RuntimeError(
            f"{key.setting} must be at least {STATIC_SECRET_MIN_BYTES} bytes: generate one with `openssl rand -hex 32`"
        )


@functools.lru_cache(maxsize=8)
def _parse_static_key_issuer(
    *,
    issuer: str | None,
    audiences: str | None,
    provider: str | None,
    algorithm: str | None,
    secret: SecretStr | None,
    public_key: SecretStr | None,
    previous_secret: SecretStr | None,
    previous_public_key: SecretStr | None,
) -> StaticKeyIssuer | None:
    keys = {
        STATIC_SECRET_SETTING: secret,
        STATIC_PUBLIC_KEY_SETTING: public_key,
        STATIC_PREVIOUS_SECRET_SETTING: previous_secret,
        STATIC_PREVIOUS_PUBLIC_KEY_SETTING: previous_public_key,
    }
    configured = {name: value for name, value in keys.items() if value is not None}
    if not configured and issuer is None and audiences is None and provider is None and algorithm is None:
        return None
    if secret is not None and public_key is not None:
        raise RuntimeError(f"Set exactly one of {STATIC_SECRET_SETTING} and {STATIC_PUBLIC_KEY_SETTING}, not both")
    has_current_key = secret is not None or public_key is not None
    if issuer is None or audiences is None or algorithm is None or not has_current_key:
        required = {
            STATIC_ISSUER_SETTING: issuer is not None,
            STATIC_AUDIENCES_SETTING: audiences is not None,
            STATIC_ALGORITHM_SETTING: algorithm is not None,
            f"{STATIC_SECRET_SETTING} or {STATIC_PUBLIC_KEY_SETTING}": has_current_key,
        }
        missing = ", ".join(name for name, present in required.items() if not present)
        raise RuntimeError(f"AGENTFLOW_AUTH_STATIC_* is incomplete: also set {missing}, or remove every one of them")
    if not is_unpadded(issuer) or not issuer_key(issuer):
        raise RuntimeError(f"{STATIC_ISSUER_SETTING} must be a non-empty issuer without surrounding whitespace")
    static = StaticKeyIssuer(
        issuer=issuer,
        audiences=_audiences(audiences),
        provider=_provider(provider),
        algorithm=algorithm,
        keys=_keys(algorithm, configured),
    )
    if static.symmetric:
        for key in static.keys:
            _check_secret(key)
    return static


def static_key_issuer(configuration: StaticKeyConfiguration) -> StaticKeyIssuer | None:
    """The configured static-key issuer, or None when no ``AGENTFLOW_AUTH_STATIC_*`` variable is set.

    A partial or contradictory configuration raises ``RuntimeError``. Results are cached by the raw values.
    """
    return _parse_static_key_issuer(
        issuer=configuration.AGENTFLOW_AUTH_STATIC_ISSUER,
        audiences=configuration.AGENTFLOW_AUTH_STATIC_AUDIENCES,
        provider=configuration.AGENTFLOW_AUTH_STATIC_PROVIDER,
        algorithm=configuration.AGENTFLOW_AUTH_STATIC_ALGORITHM,
        secret=configuration.AGENTFLOW_AUTH_STATIC_SECRET,
        public_key=configuration.AGENTFLOW_AUTH_STATIC_PUBLIC_KEY,
        previous_secret=configuration.AGENTFLOW_AUTH_STATIC_PREVIOUS_SECRET,
        previous_public_key=configuration.AGENTFLOW_AUTH_STATIC_PREVIOUS_PUBLIC_KEY,
    )
