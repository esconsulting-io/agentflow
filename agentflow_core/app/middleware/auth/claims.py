"""Signed-claim extraction: the configured claim namespace and claim key, scopes, tenants and account context."""

from __future__ import annotations

from typing import TypedDict, TypeVar

from agentflow_core.app.api_errors import ApiError
from agentflow_core.config.auth_issuers import TENANT_CLAIM_SETTING, parse_tenant_claim
from agentflow_core.config.settings import (
    AUTH_CLAIM_KEY,
    AUTH_CLAIM_NAMESPACE,
    AUTH_FALLBACK_CLAIM_KEY,
    AUTH_FALLBACK_CLAIM_NAMESPACES,
    settings,
)
from agentflow_core.database.connection import validate_tenant_name
from agentflow_core.error_codes import ErrorCode
from agentflow_core.utils.validation import is_exact_str


def _normalize_claim_namespace(namespace: str) -> str:
    """Normalize claim namespace prefixes for robust key parsing.

    Namespaced custom claim keys are typically shaped like:
    ``https://example.com/tenant``.
    Operators sometimes configure ``AGENTFLOW_AUTH_CLAIM_NAMESPACE`` without a
    trailing slash. Normalize the runtime prefix to always include one,
    while still supporting the raw configured value for backward-compatible
    parsing in case existing tokens used the unsuffixed form.
    """
    cleaned = namespace.strip()
    if not cleaned:
        return ""
    return cleaned if cleaned.endswith("/") else f"{cleaned}/"


CLAIM_KEY_PREFIX = _normalize_claim_namespace(AUTH_CLAIM_NAMESPACE)


def _claim_prefixes() -> tuple[str, ...]:
    """Return distinct claim namespace prefixes (longest-first)."""
    prefixes: list[str] = []
    for prefix in (CLAIM_KEY_PREFIX, AUTH_CLAIM_NAMESPACE.strip(), *AUTH_FALLBACK_CLAIM_NAMESPACES):
        if prefix and prefix not in prefixes:
            prefixes.append(prefix)
    return tuple(sorted(prefixes, key=len, reverse=True))


def _extract_token_scopes(claims: dict) -> list[str]:
    scopes: list[str] = []
    raw_scope = claims.get("scope")
    if isinstance(raw_scope, str):
        scopes.extend(scope for scope in raw_scope.split() if scope)

    permission_claims = [claims.get("permissions")]
    permission_claims.extend(claims.get(f"{prefix}permissions") for prefix in _claim_prefixes())
    custom_claims = claims.get(AUTH_CLAIM_KEY)
    if isinstance(custom_claims, dict):
        permission_claims.append(custom_claims.get("permissions"))

    for raw_permissions in permission_claims:
        if isinstance(raw_permissions, list):
            scopes.extend(str(scope).strip() for scope in raw_permissions if str(scope).strip())
    return list(dict.fromkeys(scopes))


def _extract_machine_token_tenant(claims: dict) -> str | None:
    raw_claim_keys = [f"{prefix}tenant" for prefix in _claim_prefixes()]
    raw_claim_keys.append("tenant")
    for claim_key in raw_claim_keys:
        claim_value = claims.get(claim_key)
        if isinstance(claim_value, str) and claim_value.strip():
            return claim_value.strip()

    custom_claims = claims.get(AUTH_CLAIM_KEY)
    if isinstance(custom_claims, dict):
        tenant_value = custom_claims.get("tenant")
        if isinstance(tenant_value, str) and tenant_value.strip():
            return tenant_value.strip()

    return None


def _extract_user_token_tenant(claims: dict) -> str | None:
    parsed = parse_special_keys(dict(claims))
    claim_data = parsed.get(AUTH_CLAIM_KEY, {})
    if not isinstance(claim_data, dict):
        return None
    tenant_value = claim_data.get("tenant")
    return tenant_value.strip() if isinstance(tenant_value, str) and tenant_value.strip() else None


def _claim_object(claims: dict) -> dict:
    value = claims.get(AUTH_CLAIM_KEY)
    if isinstance(value, dict):
        return value
    if AUTH_FALLBACK_CLAIM_KEY is None:
        return {}
    legacy_value = claims.get(AUTH_FALLBACK_CLAIM_KEY)
    return legacy_value if isinstance(legacy_value, dict) else {}


def _extract_namespaced_claim(claims: dict, claim_name: str) -> str | None:
    for prefix in _claim_prefixes():
        claim_value = claims.get(f"{prefix}{claim_name}")
        if isinstance(claim_value, str) and claim_value.strip():
            return claim_value.strip()
    return None


def _extract_delegated_actor_claim(claims: dict, claim_name: str) -> object | None:
    """Return an unmodified signed actor claim so identity validation can fail closed."""
    for prefix in _claim_prefixes():
        claim_key = f"{prefix}{claim_name}"
        if claim_key in claims:
            return claims[claim_key]

    custom_claims = claims.get(AUTH_CLAIM_KEY)
    if isinstance(custom_claims, dict) and claim_name in custom_claims:
        return custom_claims[claim_name]
    return None


def _extract_auth_service_claim(claims: dict, claim_name: str, *, custom_claim_name: str | None = None) -> str | None:
    claim_value = claims.get(claim_name)
    if isinstance(claim_value, str) and claim_value.strip():
        return claim_value.strip()

    custom_value = _claim_object(claims).get(custom_claim_name or claim_name)
    if isinstance(custom_value, str) and custom_value.strip():
        return custom_value.strip()

    return _extract_namespaced_claim(claims, custom_claim_name or claim_name)


class _AccountContextClaims(TypedDict):
    account_id: str | None
    authorized_account_id: str | None
    parent_account_id: str | None
    root_account_id: str | None
    account_type: str | None
    role: str | None
    deployment_env: str | None


def _extract_account_context_claims(claims: dict) -> _AccountContextClaims:
    """Normalize signed account context across accepted user-token formats."""

    return {
        "account_id": _extract_auth_service_claim(claims, "account_id", custom_claim_name="tenant_id"),
        "authorized_account_id": _extract_auth_service_claim(claims, "authorized_account_id"),
        "parent_account_id": _extract_auth_service_claim(claims, "parent_account_id"),
        "root_account_id": _extract_auth_service_claim(claims, "root_account_id"),
        "account_type": _extract_auth_service_claim(claims, "account_type"),
        "role": _extract_auth_service_claim(claims, "role"),
        "deployment_env": _extract_auth_service_claim(claims, "deployment_env"),
    }


def parse_special_keys(payload: dict) -> dict:
    """
    Parse namespaced custom claims with the configured namespace prefix.

    Moves ``{namespace}name`` claims into the ``AGENTFLOW_AUTH_CLAIM_KEY`` claim object.
    Matches core API pattern.
    """
    existing_claims = payload.get(AUTH_CLAIM_KEY, {})
    if not isinstance(existing_claims, dict):
        raise ApiError(401, ErrorCode.USER_CLAIM_INVALID, f"Invalid token: {AUTH_CLAIM_KEY} claim is not an object.")
    parsed_claims = dict(existing_claims)
    if AUTH_FALLBACK_CLAIM_KEY is not None and AUTH_FALLBACK_CLAIM_KEY != AUTH_CLAIM_KEY:
        legacy_claims = payload.get(AUTH_FALLBACK_CLAIM_KEY)
        if isinstance(legacy_claims, dict):
            for key, value in legacy_claims.items():
                parsed_claims.setdefault(key, value)
    payload[AUTH_CLAIM_KEY] = parsed_claims

    prefixes = _claim_prefixes()
    for key in list(payload.keys()):
        for prefix in prefixes:
            if key.startswith(prefix):
                parsed_key = key.removeprefix(prefix).lstrip("/")
                if parsed_key:
                    if prefix in AUTH_FALLBACK_CLAIM_NAMESPACES and prefix not in (
                        CLAIM_KEY_PREFIX,
                        AUTH_CLAIM_NAMESPACE.strip(),
                    ):
                        payload[AUTH_CLAIM_KEY].setdefault(parsed_key, payload[key])
                    else:
                        payload[AUTH_CLAIM_KEY][parsed_key] = payload[key]
                    del payload[key]
                break

    return payload


# Today's user lookup passes the raw claim value through unchanged, so its type is whatever the token holds.
_Tenant = TypeVar("_Tenant")


def tenant_claim_path(entry_tenant_claim: tuple[str, ...] | None) -> tuple[str, ...] | None:
    """The tenant claim path: the issuer entry's, else ``AGENTFLOW_AUTH_TENANT_CLAIM``; None keeps today's lookup."""
    if entry_tenant_claim is not None:
        return entry_tenant_claim
    raw = settings.AGENTFLOW_AUTH_TENANT_CLAIM
    if raw is None:
        return None
    try:
        return parse_tenant_claim(raw)
    except RuntimeError as exc:
        raise ApiError(503, ErrorCode.ISSUER_CONFIG_INVALID, f"{TENANT_CLAIM_SETTING} is invalid.") from exc


def _tenant_at_path(claims: dict, path: tuple[str, ...]) -> str | None:
    """The tenant at a literal claim path: None when absent; a present value must be an unpadded string."""
    value: object = claims
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    if not is_exact_str(value):
        raise ApiError(403, ErrorCode.TENANT_MAPPING_INVALID, "Token tenant claim is not a tenant name.")
    return value


def _legacy_tenant_values(claims: dict, *, machine: bool) -> list[object]:
    """Every value the legacy tenant lookup of this credential family reads, from the keys present in ``claims``.

    Users: the claim object's ``tenant`` after ``parse_special_keys``. Machines: ``{prefix}tenant`` for each claim
    namespace, plain ``tenant`` and the claim object's ``tenant``.
    """
    if not machine:
        claim_object = parse_special_keys(dict(claims)).get(AUTH_CLAIM_KEY)
        return [claim_object["tenant"]] if isinstance(claim_object, dict) and "tenant" in claim_object else []
    keys = [*(f"{prefix}tenant" for prefix in _claim_prefixes()), "tenant"]
    values = [claims[key] for key in keys if key in claims]
    claim_object = claims.get(AUTH_CLAIM_KEY)
    if isinstance(claim_object, dict) and "tenant" in claim_object:
        values.append(claim_object["tenant"])
    return values


def _names_tenant(value: object, tenant: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return validate_tenant_name(value) == tenant
    except ValueError:
        return False


def configured_token_tenant(
    claims: dict, *, lookup_tenant: _Tenant | None, entry_tenant_claim: tuple[str, ...] | None, machine: bool
) -> _Tenant | str | None:
    """The tenant of verified built-in user or machine claims under the tenant-claim and default-tenant settings.

    ``lookup_tenant`` is today's lookup (namespaced claim or claim object), used when neither setting applies. With
    ``AGENTFLOW_AUTH_DEFAULT_TENANT``, a token that names no tenant gets the default, and every tenant value it carries
    (at the claim path, else wherever the legacy lookup of its credential family reads) must name the default as a
    canonical tenant name: another tenant, an empty value or a non-string is refused (403), never replaced.
    """
    path = tenant_claim_path(entry_tenant_claim)
    default_tenant = settings.AGENTFLOW_AUTH_DEFAULT_TENANT
    if default_tenant is None:
        return lookup_tenant if path is None else _tenant_at_path(claims, path)
    if path is None:
        named = _legacy_tenant_values(claims, machine=machine)
    else:
        tenant = _tenant_at_path(claims, path)
        named = [] if tenant is None else [tenant]
    if not all(_names_tenant(value, default_tenant) for value in named):
        raise ApiError(
            403, ErrorCode.TENANT_MAPPING_INVALID, "Token tenant does not match the configured default tenant."
        )
    return default_tenant


def place_tenant_claim(claims: dict, tenant: str, path: tuple[str, ...] | None) -> None:
    """Write ``tenant`` where ``configured_token_tenant`` reads it: the claim path, else ``{namespace}tenant``."""
    if path is None:
        claims[f"{AUTH_CLAIM_NAMESPACE}tenant"] = tenant
        return
    target = claims
    for key in path[:-1]:
        nested = target.get(key)
        copied = dict(nested) if isinstance(nested, dict) else {}
        target[key] = copied
        target = copied
    target[path[-1]] = tenant
