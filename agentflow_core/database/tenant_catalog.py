"""Database-owner metadata in a versioned comment, with read compatibility for published GUC receipts."""

from dataclasses import dataclass, replace
import hashlib
import json
import re
from typing import Any

from psycopg import sql

from agentflow_core.database_endpoint import validate_tenant_name

CATALOG_MARKER = "[agentflow-catalog:"
_HEADER = "[agentflow-catalog:v1]\n"
_LEGACY_KEYS = frozenset({"agentflow.tenant", "agentflow.migration_heads", "agentflow.provisioning"})

CATALOG_QUERY = """
SELECT d.datname, COALESCE(s.setconfig, ARRAY[]::text[]),
       pg_catalog.shobj_description(d.oid, 'pg_database')
FROM pg_catalog.pg_database d
LEFT JOIN pg_catalog.pg_db_role_setting s ON s.setdatabase=d.oid AND s.setrole=0
WHERE NOT d.datistemplate AND d.datallowconn
"""


class TenantCatalogError(RuntimeError):
    """Marked database metadata is malformed or conflicts with a published legacy receipt."""


@dataclass(frozen=True)
class TenantMembership:
    tenant: str
    heads: dict[str, str]


@dataclass(frozen=True)
class TenantCatalog:
    name: str
    human_comment: str | None
    membership: TenantMembership | None
    provisioning: dict[str, Any] | None
    legacy_sha256: str


def _invalid() -> TenantCatalogError:
    return TenantCatalogError("Invalid or conflicting tenant catalog metadata; operator review is required")


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _invalid()
        result[key] = value
    return result


def _json(raw: str) -> Any:
    def reject_constant(_value: str) -> Any:
        raise _invalid()

    try:
        return json.loads(raw, object_pairs_hook=_object, parse_constant=reject_constant)
    except (ValueError, TypeError) as error:
        raise _invalid() from error


def _membership(value: Any, name: str) -> TenantMembership | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"tenant", "heads"} or value["tenant"] != name:
        raise _invalid()
    heads = value["heads"]
    if (
        not isinstance(heads, dict)
        or not heads
        or any(
            not isinstance(key, str)
            or not key
            or key != key.strip()
            or not isinstance(head, str)
            or not head
            or head != head.strip()
            for key, head in heads.items()
        )
    ):
        raise _invalid()
    return TenantMembership(name, heads)


def read_catalog(name: str, settings: list[str], comment: str | None) -> TenantCatalog:
    """Decode only positive machine metadata; ordinary database comments do not confer membership."""
    legacy: dict[str, str] = {}
    for setting in settings:
        key, separator, value = setting.partition("=")
        if key not in _LEGACY_KEYS:
            continue
        if not separator or key in legacy:
            raise _invalid()
        legacy[key] = value
    fingerprint = hashlib.sha256(
        json.dumps(sorted(f"{key}={value}" for key, value in legacy.items()), separators=(",", ":")).encode()
    ).hexdigest()
    if not legacy and (comment is None or CATALOG_MARKER not in comment):
        return TenantCatalog(name, comment, None, None, fingerprint)
    try:
        if validate_tenant_name(name) != name:
            raise _invalid()
    except ValueError as error:
        raise _invalid() from error
    tenant = legacy.get("agentflow.tenant")
    raw_heads = legacy.get("agentflow.migration_heads")
    if (tenant is None) != (raw_heads is None):
        raise _invalid()
    membership = _membership({"tenant": tenant, "heads": _json(raw_heads)}, name) if raw_heads is not None else None
    provisioning = _json(legacy["agentflow.provisioning"]) if "agentflow.provisioning" in legacy else None
    if provisioning is not None and not isinstance(provisioning, dict):
        raise _invalid()
    if comment is None or CATALOG_MARKER not in comment:
        return TenantCatalog(name, comment, membership, provisioning, fingerprint)
    if comment.count(CATALOG_MARKER) != 1:
        raise _invalid()
    index = comment.index(CATALOG_MARKER)
    if index == 0:
        human = None
    elif comment[index - 2 : index] == "\n\n":
        human = comment[: index - 2]
    else:
        raise _invalid()
    if not comment[index:].startswith(_HEADER):
        raise _invalid()
    metadata = _json(comment[index + len(_HEADER) :])
    if (
        not isinstance(metadata, dict)
        or set(metadata) != {"membership", "provisioning", "legacy_sha256"}
        or not isinstance(metadata["legacy_sha256"], str)
        or not re.fullmatch("[a-f0-9]{64}", metadata["legacy_sha256"])
        or metadata["legacy_sha256"] != fingerprint
    ):
        raise _invalid()
    membership = _membership(metadata["membership"], name)
    provisioning = metadata["provisioning"]
    if provisioning is not None and not isinstance(provisioning, dict):
        raise _invalid()
    return TenantCatalog(name, human, membership, provisioning, fingerprint)


def catalog_lock_key(tenant: str) -> int:
    return int.from_bytes(hashlib.sha256(f"agentflow:catalog:{tenant}".encode()).digest()[:8], signed=True)


def comment_statement(catalog: TenantCatalog) -> sql.Composed:
    """Render identifiers and Unicode values safely for either psycopg or asyncpg execution."""
    membership = catalog.membership
    metadata = {
        "membership": {"tenant": membership.tenant, "heads": membership.heads} if membership is not None else None,
        "provisioning": catalog.provisioning,
        "legacy_sha256": catalog.legacy_sha256,
    }
    # PostgreSQL canonicalizes COMMENT '' to NULL; every actual nonempty human byte remains unchanged.
    prefix = f"{catalog.human_comment}\n\n" if catalog.human_comment else ""
    comment = (
        prefix
        + _HEADER
        + json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    )
    return sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(catalog.name), sql.Literal(comment))


def with_membership(catalog: TenantCatalog, heads: dict[str, str]) -> TenantCatalog:
    return replace(catalog, membership=_membership({"tenant": catalog.name, "heads": heads}, catalog.name))
