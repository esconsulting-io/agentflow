"""Caller authentication settings: trusted issuers, scopes, claim names and the tenant claim.

``Settings`` inherits ``AuthSettings``. The provider-neutral ``AGENTFLOW_AUTH_*`` names replace the ``AUTH0_*`` names,
which keep working (with one ``auth.config.deprecated`` startup warning) until ES-1136. Setting a deprecated name
together with its replacement fails startup naming both. ``AUTH0_DOMAIN``, ``AUTH0_ISSUER`` and the ``AUTH_SERVICE_*``
broker settings are deprecated without a replacement. docs/authentication.md is the operator reference.

``config.settings`` reads the claim-name variables (after loading ``.env``) and resolves them here. This module is a
leaf of ``config/``: it imports only the standard library, pydantic and ``config/``.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Protocol
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, StringConstraints, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode

from config.agent_mcp_login import agent_mcp_login_issuer
from config.auth_issuers import (
    ASYMMETRIC_JWT_ALGORITHMS,
    M2M_ISSUERS_SETTING,
    TENANT_CLAIM_SETTING,
    UNPADDED_STRING_RE,
    USER_ISSUERS_SETTING,
    is_unpadded,
    issuer_key,
    issuer_keys,
    legacy_issuer_keys,
    parse_issuer_entries,
    parse_tenant_claim,
)
from config.auth_static import STATIC_ISSUER_SETTING, StaticKeyConfiguration, static_key_issuer

DEFAULT_CLAIM_NAMESPACE = "https://useagentflow.co/"
DEFAULT_CLAIM_KEY = "agentflow"
DEFAULT_DELEGATION_SCOPE = "agentflow:delegate"
# The built-in runtime-session issuer; framework.execution.runtime_session_tokens always accepts it.
BUILTIN_RUNTIME_SESSION_ISSUER = "agentflow-runtime"
# Renamed module-level claim settings: replacement -> deprecated name.
CLAIM_SETTING_RENAMES = {
    "AGENTFLOW_AUTH_CLAIM_NAMESPACE": "AUTH0_CLAIM_NAMESPACE",
    "AGENTFLOW_AUTH_CLAIM_KEY": "AUTH0_CLAIM_KEY",
    "AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY": "AUTH0_LEGACY_CLAIM_KEY",
    "AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES": "AUTH0_LEGACY_CLAIM_NAMESPACES",
}


def deprecated_setting_conflict(legacy: str, replacement: str) -> RuntimeError:
    return RuntimeError(f"{legacy} is deprecated and replaced by {replacement}: set only {replacement}, not both")


@dataclass(frozen=True)
class ClaimNames:
    """Where AgentFlow's custom claims live in a token: ``{namespace}name`` keys and the ``key`` claim object."""

    namespace: str
    key: str
    fallback_key: str | None
    fallback_namespaces: tuple[str, ...]
    # The deprecated variable names this process was configured with.
    deprecated_names_in_use: tuple[str, ...]


def _is_http_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _claim_namespace(name: str, value: str) -> str:
    if name == "AUTH0_CLAIM_NAMESPACE":
        if not value.strip():
            raise RuntimeError(
                "AUTH0_CLAIM_NAMESPACE must be a non-empty URL-like prefix. An empty namespace would prevent custom "
                "claim parsing and 403 every authenticated request downstream."
            )
        return value
    if not is_unpadded(value) or not _is_http_url(value):
        raise RuntimeError(
            f"{name} must be an http(s) URL without surrounding whitespace, such as {DEFAULT_CLAIM_NAMESPACE}"
        )
    return value


def _claim_key(name: str, value: str) -> str:
    if name == "AUTH0_CLAIM_KEY":
        if not value.strip():
            raise RuntimeError("AUTH0_CLAIM_KEY must be a non-empty claim key.")
        return value
    if not is_unpadded(value):
        raise RuntimeError(f"{name} must be a non-empty claim key without surrounding whitespace")
    return value


def _fallback_claim_key(name: str, value: str) -> str:
    if not is_unpadded(value):
        raise RuntimeError(f"{name} must be a non-empty claim key without surrounding whitespace when set")
    return value


def _fallback_claim_namespaces(name: str, value: str) -> tuple[str, ...]:
    namespaces = value.split(",")
    for namespace in namespaces:
        if not is_unpadded(namespace) or not _is_http_url(namespace) or not namespace.endswith("/"):
            raise RuntimeError(
                f"{name} must be a comma-separated list of http(s) claim namespaces, each ending in '/', when set"
            )
    if len(set(namespaces)) != len(namespaces):
        raise RuntimeError(f"{name} cannot contain duplicate namespaces")
    return tuple(namespaces)


def resolve_claim_names(environment: Mapping[str, str | None]) -> ClaimNames:
    """Resolve the claim names from each renamed variable's raw value (None when unset).

    A deprecated name keeps today's validation; its replacement is validated strictly; both set fails.
    """
    picked: dict[str, tuple[str, str] | None] = {}
    for replacement, legacy in CLAIM_SETTING_RENAMES.items():
        new, old = environment[replacement], environment[legacy]
        if new is not None and old is not None:
            raise deprecated_setting_conflict(legacy, replacement)
        picked[replacement] = (replacement, new) if new is not None else (legacy, old) if old is not None else None
    namespace = picked["AGENTFLOW_AUTH_CLAIM_NAMESPACE"]
    key = picked["AGENTFLOW_AUTH_CLAIM_KEY"]
    fallback_key = picked["AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY"]
    fallback_namespaces = picked["AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES"]
    return ClaimNames(
        namespace=DEFAULT_CLAIM_NAMESPACE if namespace is None else _claim_namespace(*namespace),
        key=DEFAULT_CLAIM_KEY if key is None else _claim_key(*key),
        fallback_key=None if fallback_key is None else _fallback_claim_key(*fallback_key),
        fallback_namespaces=() if fallback_namespaces is None else _fallback_claim_namespaces(*fallback_namespaces),
        deprecated_names_in_use=tuple(
            legacy for legacy in CLAIM_SETTING_RENAMES.values() if environment[legacy] is not None
        ),
    )


# Deprecated name -> replacement (None: deprecated without one). Module-level claim names are included.
DEPRECATED_AUTH_SETTINGS: dict[str, str | None] = {
    "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": USER_ISSUERS_SETTING,
    "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES": M2M_ISSUERS_SETTING,
    "AUTH0_ALGORITHMS": f"the per-entry algorithms of {USER_ISSUERS_SETTING} and {M2M_ISSUERS_SETTING}",
    "AUTH0_M2M_REQUIRED_SCOPE": "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE",
    "AUTH0_M2M_DELEGATION_REQUIRED_SCOPE": "AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE",
    "AUTH0_CLAIM_NAMESPACE": "AGENTFLOW_AUTH_CLAIM_NAMESPACE",
    "AUTH0_CLAIM_KEY": "AGENTFLOW_AUTH_CLAIM_KEY",
    "AUTH0_LEGACY_CLAIM_KEY": "AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY",
    "AUTH0_LEGACY_CLAIM_NAMESPACES": "AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES",
    "AUTH0_DOMAIN": None,
    "AUTH0_ISSUER": None,
    "AUTH_SERVICE_ISSUER": None,
    "AUTH_SERVICE_AUDIENCE": None,
    "AUTH_SERVICE_JWKS_URL": None,
    "AUTH_SERVICE_ALGORITHMS": None,
}
# Renamed Settings fields. A deprecated scope value is copied to its replacement, the only name code reads; a deprecated
# trust list keeps its own format and is read by the legacy trust path.
_RENAMED_SCALAR_FIELDS = {
    "AUTH0_M2M_REQUIRED_SCOPE": "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE",
    "AUTH0_M2M_DELEGATION_REQUIRED_SCOPE": "AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE",
}
_RENAMED_LIST_FIELDS = {
    "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": USER_ISSUERS_SETTING,
    "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES": M2M_ISSUERS_SETTING,
}


# A non-empty string without surrounding whitespace.
_UnpaddedStr = Annotated[str, StringConstraints(pattern=f"^{UNPADDED_STRING_RE.pattern}$")]


def _parse_algorithm_list(field_name: str, value: Any) -> list[str]:
    """Accept a JSON array, a bracketed list or a comma-separated string."""
    if value is None or value == "":
        return ["RS256"]
    if isinstance(value, list):
        parsed = [str(item).strip() for item in value if str(item).strip()]
        if parsed:
            return parsed
        raise ValueError(f"{field_name} list cannot be empty")
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a list or string")
    raw = value.strip()
    if not raw:
        return ["RS256"]
    # Accept values like: ['RS256'] or ["RS256"] or [RS256]
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].strip()
        if not raw:
            raise ValueError(f"{field_name} list cannot be empty")
    # Accept comma-separated values like: RS256,PS256
    parsed = [part for part in (item.strip().strip("'\"") for item in raw.split(",")) if part]
    if parsed:
        return parsed
    raise ValueError(f"{field_name} value is invalid")


class AuthSettings(BaseSettings):
    """Caller-authentication fields of ``Settings``."""

    AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS: str | None = Field(
        default=None,
        description=(
            "JSON array of trusted user-token issuers: {issuer, audiences, provider, jwks_url?, discovery?, "
            "algorithms?, tenant_claim?} (docs/authentication.md); replaces AUTH0_USER_TRUSTED_ISSUER_AUDIENCES."
        ),
    )
    AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS: str | None = Field(
        default=None,
        description=(
            "JSON array of trusted machine-token issuers: the user entry fields plus machine_when "
            "(docs/authentication.md); replaces AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES."
        ),
    )
    AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE: _UnpaddedStr | None = Field(
        default=None, description="Scope every accepted machine token must carry; None requires no scope."
    )
    AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE: _UnpaddedStr = Field(
        default=DEFAULT_DELEGATION_SCOPE,
        description="Extra scope a machine token must carry when it asserts signed actor claims to act for a user.",
    )
    AGENTFLOW_AUTH_TENANT_CLAIM: str | None = Field(
        default=None,
        description=(
            'JSON array of literal claim keys locating the tenant in user and machine tokens, such as ["tenant"] or '
            '["agentflow","tenant"]; None keeps the namespaced and claim-object tenant lookup.'
        ),
    )
    AGENTFLOW_AUTH_DEFAULT_TENANT: _UnpaddedStr | None = Field(
        default=None,
        description=(
            "Tenant for user and machine tokens without a tenant claim; a token whose tenant claim differs is "
            "refused. None requires the claim."
        ),
    )
    AGENTFLOW_AUTH_STATIC_ISSUER: str | None = Field(
        default=None,
        description=(
            "iss of user tokens signed with a configured static key instead of a JWKS (docs/authentication.md); needs "
            "AGENTFLOW_AUTH_STATIC_AUDIENCES, _ALGORITHM and one of _SECRET or _PUBLIC_KEY."
        ),
    )
    AGENTFLOW_AUTH_STATIC_AUDIENCES: str | None = Field(
        default=None, description='JSON array of accepted aud values of static-key tokens, such as ["agentflow"].'
    )
    AGENTFLOW_AUTH_STATIC_PROVIDER: str | None = Field(
        default=None, description="Provider label in the principal IDs of static-key users; None uses jwt."
    )
    AGENTFLOW_AUTH_STATIC_ALGORITHM: str | None = Field(
        default=None,
        description=(
            "The one algorithm that signs static-key tokens: HS256, HS384 or HS512 with a secret, or an asymmetric "
            "algorithm with a public key."
        ),
    )
    AGENTFLOW_AUTH_STATIC_SECRET: SecretStr | None = Field(
        default=None,
        description=(
            "Shared HMAC secret (at least 32 bytes) of static-key tokens. Anyone who holds it can sign a token for any "
            "user, tenant and scope; prefer AGENTFLOW_AUTH_STATIC_PUBLIC_KEY or a JWKS issuer in production."
        ),
    )
    AGENTFLOW_AUTH_STATIC_PUBLIC_KEY: SecretStr | None = Field(
        default=None, description="Public key (PEM, or one JWK as JSON) that verifies static-key tokens."
    )
    AGENTFLOW_AUTH_STATIC_PREVIOUS_SECRET: SecretStr | None = Field(
        default=None,
        description="Previous AGENTFLOW_AUTH_STATIC_SECRET, still accepted while a rotation is in progress.",
    )
    AGENTFLOW_AUTH_STATIC_PREVIOUS_PUBLIC_KEY: SecretStr | None = Field(
        default=None,
        description="Previous AGENTFLOW_AUTH_STATIC_PUBLIC_KEY, still accepted while a rotation is in progress.",
    )
    AUTH0_DOMAIN: str | None = Field(
        default=None,
        description=(
            "Deprecated, no replacement: Auth0 tenant domain giving the fallback issuer for tokens without an iss "
            "claim when AUTH0_ISSUER is unset."
        ),
    )
    AUTH0_ISSUER: str | None = Field(
        default=None,
        description=(
            "Deprecated, no replacement: fallback issuer for verified Auth0 tokens without an iss claim; takes "
            "precedence over AUTH0_DOMAIN."
        ),
    )
    AUTH0_ALGORITHMS: Annotated[list[str], NoDecode] = Field(
        default=["RS256"],
        description=(
            "Deprecated by the per-entry algorithms of AGENTFLOW_AUTH_*_TRUSTED_ISSUERS: asymmetric JWT algorithms "
            "for AUTH0_*_TRUSTED_ISSUER_AUDIENCES issuers, as a JSON list, bracketed list or comma-separated string."
        ),
    )
    AUTH0_USER_TRUSTED_ISSUER_AUDIENCES: str | None = Field(
        default=None,
        description=(
            "Deprecated by AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS: trusted user-token issuer|audience[;audience] "
            "entries, comma-separated, labelled provider auth0."
        ),
    )
    AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES: str | None = Field(
        default=None,
        description=(
            "Deprecated by AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS: trusted machine-token issuer|audience[;audience] "
            "entries, comma-separated, labelled provider auth0."
        ),
    )
    AUTH0_M2M_REQUIRED_SCOPE: str | None = Field(
        default=None, description="Deprecated by AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE."
    )
    AUTH0_M2M_DELEGATION_REQUIRED_SCOPE: str = Field(
        default=DEFAULT_DELEGATION_SCOPE, description="Deprecated by AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE."
    )
    AUTH_SERVICE_ISSUER: str | None = Field(
        default=None,
        description=(
            "Deprecated, no replacement: issuer of AgentFlow Auth broker JWTs, verified with the broker JWKS. None "
            "disables it."
        ),
    )
    AUTH_SERVICE_AUDIENCE: str | None = Field(
        default=None,
        description="Deprecated, no replacement: accepted AgentFlow Auth broker audiences (comma, semicolon or space).",
    )
    AUTH_SERVICE_JWKS_URL: str | None = Field(
        default=None,
        description=(
            "Deprecated, no replacement: AgentFlow Auth broker JWKS URL; None derives "
            "{AUTH_SERVICE_ISSUER}/.well-known/jwks.json."
        ),
    )
    AUTH_SERVICE_ALGORITHMS: Annotated[list[str], NoDecode] = Field(
        default=["RS256"], description="Deprecated, no replacement: asymmetric JWT algorithms of broker tokens."
    )

    @field_validator("AUTH0_ALGORITHMS", mode="before")
    @classmethod
    def _parse_auth0_algorithms(cls, value: Any) -> list[str]:
        return _parse_algorithm_list("AUTH0_ALGORITHMS", value)

    @field_validator("AUTH0_ALGORITHMS", "AUTH_SERVICE_ALGORITHMS")
    @classmethod
    def _require_asymmetric_algorithms(cls, value: list[str], info: ValidationInfo) -> list[str]:
        """Tokens are verified with JWKS public keys, so only asymmetric algorithms are meaningful.

        Rejecting HS*/none closes algorithm-confusion attacks where a public key is used as an HMAC secret.
        """
        rejected = [algorithm for algorithm in value if algorithm not in ASYMMETRIC_JWT_ALGORITHMS]
        if rejected:
            raise ValueError(
                f"{info.field_name} allows only asymmetric algorithms "
                f"({', '.join(sorted(ASYMMETRIC_JWT_ALGORITHMS))}); rejected: {', '.join(rejected)}"
            )
        return value

    @model_validator(mode="after")
    def _copy_deprecated_values(self) -> AuthSettings:
        """Copy a deprecated scope setting to its replacement, the only name code reads, when only it is set.

        ``check_renamed_auth_settings`` already failed startup if both names are in the environment. A ``Settings``
        rebuilt from another's ``model_dump()`` passes both, and its replacement already holds the resolved value.
        """
        configured = self.model_fields_set
        for legacy, replacement in _RENAMED_SCALAR_FIELDS.items():
            if legacy in configured and replacement not in configured:
                # Written to the instance __dict__ so model_fields_set still records only the names the deployment set.
                vars(self)[replacement] = getattr(self, legacy)
        return self


def check_renamed_auth_settings(present: Collection[str]) -> None:
    """Fail when a deprecated auth setting and its replacement are both present in the environment.

    ``present`` holds the upper-cased names of the environment variables (Settings reads them case-insensitively).
    "Present" is the contract, not "differs from the default": both names at the default value still fail.
    """
    for legacy, replacement in (_RENAMED_SCALAR_FIELDS | _RENAMED_LIST_FIELDS).items():
        if legacy in present and replacement in present:
            raise deprecated_setting_conflict(legacy, replacement)
    # AUTH0_ALGORITHMS applies only to the deprecated trust lists. Once no deprecated list is left it would be ignored.
    migrated = [replacement for replacement in _RENAMED_LIST_FIELDS.values() if replacement in present]
    if "AUTH0_ALGORITHMS" in present and migrated and not _RENAMED_LIST_FIELDS.keys() & present:
        raise RuntimeError(
            f"AUTH0_ALGORITHMS is deprecated and replaced by the per-entry algorithms of {' and '.join(migrated)}: it "
            "applies only to the deprecated AUTH0_*_TRUSTED_ISSUER_AUDIENCES lists, so remove it"
        )


class _AuthConfiguration(StaticKeyConfiguration, Protocol):
    """The ``Settings`` attributes the startup validation reads."""

    @property
    def model_fields_set(self) -> set[str]: ...

    AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS: str | None
    AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS: str | None
    AGENTFLOW_AUTH_TENANT_CLAIM: str | None
    AUTH0_USER_TRUSTED_ISSUER_AUDIENCES: str | None
    AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES: str | None
    AUTH_SERVICE_ISSUER: str | None
    AGENTFLOW_RUNTIME_SESSION_ISSUER: str | None
    AGENTFLOW_ADMIN_AUTH_PROVIDER: str
    AGENTFLOW_MACHINE_AUTH_PROVIDER: str
    AGENT_MCP_PUBLIC_BASE_URL: str | None
    AGENT_MCP_SERVER_ENABLED: bool
    AGENT_MCP_OIDC_ISSUER: str | None
    AGENT_MCP_AUTH0_ISSUER: str | None


@dataclass(frozen=True)
class IssuerOverlap:
    """A deprecated trust list naming an issuer another verifier family owns: a startup warning, not an error."""

    setting: str
    other_setting: str
    issuer: str


def user_issuer_keys(
    configuration: _AuthConfiguration, *, local_development: bool, production_like: bool
) -> frozenset[str]:
    """The trusted user issuers (new list, else the deprecated one), which M2M entries must tell apart."""
    if configuration.AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS:
        return issuer_keys(
            parse_issuer_entries(
                configuration.AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS,
                setting_name=USER_ISSUERS_SETTING,
                machine=False,
                local_development=local_development,
                production_like=production_like,
            )
        )
    return legacy_issuer_keys(configuration.AUTH0_USER_TRUSTED_ISSUER_AUDIENCES)


def _other_verifier_issuers(configuration: _AuthConfiguration) -> dict[str, str]:
    """Issuer key -> the setting of each verifier family other than the JWKS user/M2M lists."""
    owners: dict[str, str] = {}
    for setting, issuer in (
        ("AUTH_SERVICE_ISSUER", configuration.AUTH_SERVICE_ISSUER),
        ("AGENTFLOW_RUNTIME_SESSION_ISSUER", configuration.AGENTFLOW_RUNTIME_SESSION_ISSUER),
        ("AGENTFLOW_RUNTIME_SESSION_ISSUER (built-in agentflow-runtime)", BUILTIN_RUNTIME_SESSION_ISSUER),
        ("AGENT_MCP_PUBLIC_BASE_URL", configuration.AGENT_MCP_PUBLIC_BASE_URL),
    ):
        if issuer and issuer_key(issuer):
            owners.setdefault(issuer_key(issuer), setting)
    return owners


def _issuer_overlap_error(setting: str, other_setting: str, issuer: str) -> RuntimeError:
    return RuntimeError(
        f"{setting} and {other_setting} both name issuer {issuer!r}: each issuer may belong to one verifier"
    )


def _static_issuer_key(configuration: _AuthConfiguration, jwks_lists: Mapping[str, frozenset[str]]) -> str | None:
    """The static-key issuer's comparison key, None without one; fail when another user verifier would contradict it."""
    static = static_key_issuer(configuration)
    if static is None:
        return None
    if configuration.AGENTFLOW_ADMIN_AUTH_PROVIDER != "default":
        raise RuntimeError(
            f"AGENTFLOW_AUTH_STATIC_* and AGENTFLOW_ADMIN_AUTH_PROVIDER="
            f"{configuration.AGENTFLOW_ADMIN_AUTH_PROVIDER!r} both verify user tokens: set only one of them"
        )
    key = issuer_key(static.issuer)
    for setting, keys in jwks_lists.items():
        if key in keys:
            raise _issuer_overlap_error(STATIC_ISSUER_SETTING, setting, key)
    return key


def _check_agent_mcp_login_issuer(
    configuration: _AuthConfiguration, user_keys: frozenset[str], static_keys: frozenset[str]
) -> None:
    """Fail when the built-in user verifiers would refuse every sign-in to the enabled agent MCP server.

    They check the access token the upstream issuer returns, and the server rebuilds its users' principals as that
    issuer's user tokens, so the issuer must be a trusted user issuer or the static-key issuer. AGENT_MCP_AUTH0_ISSUER
    is checked only with the generic user list, or with a static-key issuer and no deprecated user list. Otherwise an
    untrusted issuer fails at sign-in.
    """
    issuer = agent_mcp_login_issuer(configuration)
    if not configuration.AGENT_MCP_SERVER_ENABLED or configuration.AGENTFLOW_ADMIN_AUTH_PROVIDER != "default":
        return
    if not issuer or issuer_key(issuer) in user_keys | static_keys:
        return
    setting = "AGENT_MCP_OIDC_ISSUER" if configuration.AGENT_MCP_OIDC_ISSUER is not None else "AGENT_MCP_AUTH0_ISSUER"
    current_trust = configuration.AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS or (static_keys and not user_keys)
    if setting == "AGENT_MCP_OIDC_ISSUER" or current_trust:
        raise RuntimeError(
            f"{setting} must be one of the issuers in {USER_ISSUERS_SETTING}, or {STATIC_ISSUER_SETTING}, while the "
            "agent MCP server is enabled"
        )


def _reject_m2m_trust_with_a_custom_machine_provider(configuration: _AuthConfiguration) -> None:
    """A custom machine provider replaces the built-in M2M trust; a list it would silently ignore fails startup."""
    if configuration.AGENTFLOW_MACHINE_AUTH_PROVIDER == "default":
        return
    for setting, value in (
        (M2M_ISSUERS_SETTING, configuration.AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS),
        ("AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", configuration.AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES),
    ):
        if value:
            raise RuntimeError(
                f"{setting} and AGENTFLOW_MACHINE_AUTH_PROVIDER={configuration.AGENTFLOW_MACHINE_AUTH_PROVIDER!r} both "
                "verify machine tokens: set only one of them"
            )


def validate_auth_configuration(
    configuration: _AuthConfiguration, *, local_development: bool, production_like: bool
) -> tuple[IssuerOverlap, ...]:
    """Fail startup on invalid or overlapping AGENTFLOW_AUTH_* trust; return the deprecated lists' overlaps.

    Each issuer belongs to one verifier family. The same issuer may appear in the user and M2M lists (with
    machine_when). An overlap involving AGENTFLOW_AUTH_* fails; one involving only a deprecated AUTH0_* list warns,
    because deployments that predate the rule list their broker issuer there. The static-key issuer overlaps nothing.
    A custom machine provider cannot be combined with either M2M list.
    """
    _reject_m2m_trust_with_a_custom_machine_provider(configuration)
    user_keys = user_issuer_keys(configuration, local_development=local_development, production_like=production_like)
    lists: list[tuple[str, frozenset[str], bool]] = [
        (USER_ISSUERS_SETTING, user_keys, True)
        if configuration.AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS
        else ("AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", user_keys, False)
    ]
    if configuration.AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS:
        m2m_entries = parse_issuer_entries(
            configuration.AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS,
            setting_name=M2M_ISSUERS_SETTING,
            machine=True,
            shared_issuers=user_keys,
            local_development=local_development,
            production_like=production_like,
        )
        lists.append((M2M_ISSUERS_SETTING, issuer_keys(m2m_entries), True))
    else:
        lists.append(
            (
                "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES",
                legacy_issuer_keys(configuration.AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES),
                False,
            )
        )
    if configuration.AGENTFLOW_AUTH_TENANT_CLAIM is not None:
        parse_tenant_claim(configuration.AGENTFLOW_AUTH_TENANT_CLAIM)
    static_key = _static_issuer_key(configuration, {setting: keys for setting, keys, _strict in lists})
    static_keys = frozenset() if static_key is None else frozenset({static_key})
    if static_keys:
        lists.append((STATIC_ISSUER_SETTING, static_keys, True))
    _check_agent_mcp_login_issuer(configuration, user_keys, static_keys)

    owners = _other_verifier_issuers(configuration)
    overlaps: list[IssuerOverlap] = []
    for setting, keys, strict in lists:
        for key in sorted(keys & owners.keys()):
            if strict:
                raise _issuer_overlap_error(setting, owners[key], key)
            overlaps.append(IssuerOverlap(setting=setting, other_setting=owners[key], issuer=key))
    return tuple(overlaps)


def deprecated_auth_settings_in_use(
    configuration: _AuthConfiguration, claim_names: ClaimNames
) -> tuple[tuple[str, str | None], ...]:
    """``(deprecated name, replacement or None)`` for each deprecated auth setting this process was started with."""
    configured = set(configuration.model_fields_set) | set(claim_names.deprecated_names_in_use)
    return tuple((name, replacement) for name, replacement in DEPRECATED_AUTH_SETTINGS.items() if name in configured)


__all__ = [
    "ASYMMETRIC_JWT_ALGORITHMS",
    "DEPRECATED_AUTH_SETTINGS",
    "TENANT_CLAIM_SETTING",
    "AuthSettings",
    "ClaimNames",
    "IssuerOverlap",
    "check_renamed_auth_settings",
    "deprecated_auth_settings_in_use",
    "resolve_claim_names",
    "validate_auth_configuration",
]
