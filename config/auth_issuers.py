"""Trusted OIDC/JWKS issuer entries: the strict parser for ``AGENTFLOW_AUTH_{USER,M2M}_TRUSTED_ISSUERS``.

Each variable is a JSON array of issuer entries (see docs/authentication.md). Parsing is exact: unknown keys, wrong
types, explicit nulls, empty strings and duplicate keys or issuers fail with a ``RuntimeError`` that names the
variable and the entry's position. Errors never repeat configured text, keys included: they reach the startup log, and a
misplaced secret can be anywhere in the value. Results are cached by the raw value, so request-time reads cost a dict
lookup.

This module is a leaf of ``config/``: it imports only the standard library and pydantic.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import functools
import ipaddress
import json
import re
from typing import Any, Literal
from urllib.parse import SplitResult, urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, ValidationError, model_validator

# JWT algorithms accepted for JWKS-verified tokens. HS* and none never verify a JWKS-backed token: a public key used
# as an HMAC secret is the classic algorithm-confusion attack.
ASYMMETRIC_JWT_ALGORITHMS = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES256K", "ES384", "ES512", "EdDSA"}
)
DEFAULT_ISSUER_ALGORITHMS = ("RS256",)
# Provider labels name the identity system in PrincipalRefs (``afp:v1:<kind>:<provider>:...``).
PROVIDER_LABEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
# Labels AgentFlow gives its own identities: the AgentFlow Auth broker (while AUTH_SERVICE_* exists), the
# local-development principal, system, eval and operator actors, and Slack/Teams channel users and bots. config/ cannot
# import the constants that define them; tests/unit/config/test_auth_settings.py pins this set to those constants.
RESERVED_PROVIDER_LABELS = frozenset(
    {
        "agentflow",
        "agentflow-auth",
        "agentflow-dev",
        "agentflow-eval",
        "agentflow-operator",
        "slack",
        "slack-bot",
        "teams",
        "teams-bot",
    }
)
TENANT_CLAIM_MAX_DEPTH = 4
# A non-empty string without surrounding whitespace: the exact-string rule for auth settings. config/ cannot import
# framework.utils.validation, so config's auth modules share this one pattern.
UNPADDED_STRING_RE = re.compile(r"\S(?:[\s\S]*\S)?")

USER_ISSUERS_SETTING = "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS"
M2M_ISSUERS_SETTING = "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS"
TENANT_CLAIM_SETTING = "AGENTFLOW_AUTH_TENANT_CLAIM"


@dataclass(frozen=True)
class MachineClaimRule:
    """A token is a machine credential when its string ``claim`` is one of ``values``."""

    claim: str
    values: frozenset[str]


MachineWhen = Literal["all", "auth0_client_credentials"] | MachineClaimRule


@dataclass(frozen=True)
class IssuerEntry:
    """One trusted issuer: whose tokens to accept, which keys verify them and how to label their principals."""

    issuer: str
    audiences: tuple[str, ...]
    provider: str
    algorithms: tuple[str, ...] = DEFAULT_ISSUER_ALGORITHMS
    jwks_url: str | None = None
    discovery: bool = False
    tenant_claim: tuple[str, ...] | None = None
    # M2M entries only: which tokens from this issuer are machine credentials.
    machine_when: MachineWhen | None = None


def is_unpadded(value: str) -> bool:
    """Whether ``value`` is a non-empty string without surrounding whitespace."""
    return UNPADDED_STRING_RE.fullmatch(value) is not None


def issuer_key(issuer: str) -> str:
    """The comparison form of an issuer: ``iss`` and configured issuers match after ``strip().rstrip("/")``.

    PrincipalRefs store this form, so changing it would change every ``afp:v1`` principal ID.
    """
    return issuer.strip().rstrip("/")


class _ExactObject(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def _reject_unknown_keys_and_nulls(cls, value: Any) -> Any:
        if isinstance(value, dict):
            allowed = [field.alias or name for name, field in cls.model_fields.items()]
            # Checked here because pydantic's own extra-key error names the unknown key.
            if not value.keys() <= set(allowed):
                raise ValueError(f"unknown key; the allowed keys are {', '.join(allowed)}")
            nulls = [key for key in allowed if key in value and value[key] is None]
            if nulls:
                raise ValueError(f"omit optional fields instead of setting them to null: {', '.join(nulls)}")
        return value


class _MachineClaimModel(_ExactObject):
    claim: StrictStr = Field(min_length=1)
    values: list[StrictStr] = Field(alias="in", min_length=1)


class _IssuerEntryModel(_ExactObject):
    issuer: StrictStr
    audiences: list[StrictStr] = Field(min_length=1)
    provider: StrictStr
    jwks_url: StrictStr | None = None
    discovery: StrictBool = False
    algorithms: list[StrictStr] = Field(default_factory=lambda: list(DEFAULT_ISSUER_ALGORITHMS), min_length=1)
    tenant_claim: list[StrictStr] | None = Field(default=None, min_length=1, max_length=TENANT_CLAIM_MAX_DEPTH)


class _M2MIssuerEntryModel(_IssuerEntryModel):
    machine_when: Literal["all", "auth0_client_credentials"] | _MachineClaimModel | None = None


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    parsed = dict(pairs)
    if len(parsed) != len(pairs):
        raise ValueError("an object repeats a key")
    return parsed


def load_json(raw: str, setting_name: str) -> Any:
    try:
        return json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
    except ValueError as exc:
        raise RuntimeError(f"{setting_name} must be valid JSON: {exc}") from None


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_private_host(host: str) -> bool:
    """A host that is not on the public internet: a non-public IP literal or a single-label name (``keycloak``)."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host
    return not address.is_global


def parse_configured_url(value: str, *, field: str, setting_name: str) -> SplitResult:
    """Split an absolute http(s) URL setting; credentials, a fragment or padding fail startup naming the setting."""
    try:
        parsed = urlsplit(value)
        _ = parsed.port  # urlsplit checks the port only when it is read
    except ValueError:
        parsed = None
    if (
        parsed is None
        or not is_unpadded(value)
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise RuntimeError(f"{setting_name} {field} must be an absolute http(s) URL without credentials")
    return parsed


def validate_issuer(issuer: str, *, setting_name: str, local_development: bool) -> None:
    """Require an https issuer URL without a query; http only for a loopback host in local development."""
    parsed = parse_configured_url(issuer, field="issuer", setting_name=setting_name)
    if parsed.query:
        raise RuntimeError(f"{setting_name} issuer must not have a query string")
    if parsed.scheme == "https":
        return
    if local_development and _is_loopback_host(parsed.hostname or ""):
        return
    raise RuntimeError(
        f"{setting_name} issuer must use https (http only for a loopback host with LOCAL_DEVELOPMENT=true)"
    )


def _validate_jwks_url(jwks_url: str, *, setting_name: str, production_like: bool) -> None:
    parsed = parse_configured_url(jwks_url, field="jwks_url", setting_name=setting_name)
    if production_like and parsed.scheme == "http" and not is_private_host(parsed.hostname or ""):
        raise RuntimeError(
            f"{setting_name} jwks_url must use https in production-like environments unless its host is private "
            "(a non-public IP address or a single-label host name)"
        )


def unique_strings(values: list[str], *, field: str, setting_name: str) -> tuple[str, ...]:
    for value in values:
        if not is_unpadded(value):
            raise RuntimeError(f"{setting_name} {field} must be non-empty strings without surrounding whitespace")
    if len(set(values)) != len(values):
        raise RuntimeError(f"{setting_name} {field} must not repeat a value")
    return tuple(values)


def validate_provider(provider: str, *, setting_name: str) -> str:
    if not PROVIDER_LABEL_RE.fullmatch(provider):
        raise RuntimeError(
            f"{setting_name} provider must match {PROVIDER_LABEL_RE.pattern} (lowercase letters, digits, '.', '_' "
            "and '-')"
        )
    if provider in RESERVED_PROVIDER_LABELS:
        raise RuntimeError(
            f"{setting_name} provider is reserved for AgentFlow's own identities; the reserved labels are "
            f"{', '.join(sorted(RESERVED_PROVIDER_LABELS))}"
        )
    return provider


def _validate_algorithms(algorithms: list[str], *, setting_name: str) -> tuple[str, ...]:
    if not ASYMMETRIC_JWT_ALGORITHMS.issuperset(algorithms):
        raise RuntimeError(
            f"{setting_name} algorithms allows only asymmetric algorithms "
            f"({', '.join(sorted(ASYMMETRIC_JWT_ALGORITHMS))})"
        )
    return unique_strings(algorithms, field="algorithms", setting_name=setting_name)


def _tenant_claim_path(path: list[str], *, setting_name: str) -> tuple[str, ...]:
    if not 1 <= len(path) <= TENANT_CLAIM_MAX_DEPTH or any(not key for key in path):
        raise RuntimeError(
            f"{setting_name} tenant claim must be a path of 1 to {TENANT_CLAIM_MAX_DEPTH} non-empty claim keys"
        )
    return tuple(path)


def _machine_when(model: _M2MIssuerEntryModel, *, setting_name: str, shared: bool) -> MachineWhen:
    machine_when = model.machine_when
    if machine_when is None:
        if shared:
            raise RuntimeError(
                f"{setting_name} must set machine_when: the issuer is also a trusted user issuer, so AgentFlow needs a "
                "rule that tells its machine tokens from its user tokens"
            )
        return "all"
    if machine_when == "all" and shared:
        raise RuntimeError(
            f'{setting_name} cannot use machine_when "all": the issuer is also a trusted user issuer, and "all" would '
            "treat its user tokens as machine tokens"
        )
    if isinstance(machine_when, _MachineClaimModel):
        values = unique_strings(machine_when.values, field="machine_when.in", setting_name=setting_name)
        return MachineClaimRule(claim=machine_when.claim, values=frozenset(values))
    return machine_when


def _entry(
    model: _IssuerEntryModel,
    *,
    setting_name: str,
    shared_issuers: frozenset[str],
    local_development: bool,
    production_like: bool,
) -> IssuerEntry:
    validate_issuer(model.issuer, setting_name=setting_name, local_development=local_development)
    if model.jwks_url is not None:
        if model.discovery:
            raise RuntimeError(f"{setting_name} sets both jwks_url and discovery: pick one")
        _validate_jwks_url(model.jwks_url, setting_name=setting_name, production_like=production_like)
    machine_when = None
    if isinstance(model, _M2MIssuerEntryModel):
        machine_when = _machine_when(
            model, setting_name=setting_name, shared=issuer_key(model.issuer) in shared_issuers
        )
    return IssuerEntry(
        issuer=model.issuer,
        audiences=unique_strings(model.audiences, field="audiences", setting_name=setting_name),
        provider=validate_provider(model.provider, setting_name=setting_name),
        algorithms=_validate_algorithms(model.algorithms, setting_name=setting_name),
        jwks_url=model.jwks_url,
        discovery=model.discovery,
        tenant_claim=(
            None if model.tenant_claim is None else _tenant_claim_path(model.tenant_claim, setting_name=setting_name)
        ),
        machine_when=machine_when,
    )


def _validation_summary(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'value'}: {error['msg']}" for error in exc.errors()
    )


@functools.lru_cache(maxsize=32)
def parse_issuer_entries(
    raw: str,
    *,
    setting_name: str,
    machine: bool,
    shared_issuers: frozenset[str] = frozenset(),
    local_development: bool,
    production_like: bool,
) -> tuple[IssuerEntry, ...]:
    """Parse one ``AGENTFLOW_AUTH_*_TRUSTED_ISSUERS`` value; ``shared_issuers`` are the trusted user issuers' keys."""
    payload = load_json(raw, setting_name)
    if not isinstance(payload, list) or not payload:
        raise RuntimeError(f"{setting_name} must be a non-empty JSON array of issuer entries")
    model_type = _M2MIssuerEntryModel if machine else _IssuerEntryModel
    entries: list[IssuerEntry] = []
    for index, item in enumerate(payload):
        entry_name = f"{setting_name}[{index}]"
        try:
            model = model_type.model_validate(item)
        except ValidationError as exc:
            raise RuntimeError(f"{entry_name} is invalid: {_validation_summary(exc)}") from None
        entries.append(
            _entry(
                model,
                setting_name=entry_name,
                shared_issuers=shared_issuers,
                local_development=local_development,
                production_like=production_like,
            )
        )
    keys = [issuer_key(entry.issuer) for entry in entries]
    for index, key in enumerate(keys):
        if keys.index(key) != index:
            raise RuntimeError(f"{setting_name} lists an issuer more than once: entries {keys.index(key)} and {index}")
    return tuple(entries)


@functools.lru_cache(maxsize=8)
def parse_tenant_claim(raw: str, *, setting_name: str = TENANT_CLAIM_SETTING) -> tuple[str, ...]:
    """Parse a tenant-claim path: a JSON array of 1-4 literal claim keys, such as ``["agentflow", "tenant"]``."""
    payload = load_json(raw, setting_name)
    if not isinstance(payload, list) or not all(isinstance(key, str) for key in payload):
        raise RuntimeError(f'{setting_name} must be a JSON array of claim keys, such as ["tenant"]')
    return _tenant_claim_path(payload, setting_name=setting_name)


def legacy_issuer_keys(raw: str | None) -> frozenset[str]:
    """The issuers listed in a deprecated ``issuer|audience[;audience]`` CSV value, for cross-list checks only.

    The request-time parser in ``app.middleware.auth.trust`` owns the format and its errors.
    """
    if not raw:
        return frozenset()
    return frozenset(
        issuer_key(item.partition("|")[0]) for item in raw.split(",") if item.strip() and item.partition("|")[0]
    )


def issuer_keys(entries: Iterable[IssuerEntry]) -> frozenset[str]:
    return frozenset(issuer_key(entry.issuer) for entry in entries)
