#!/usr/bin/env python3
"""Inventory and apply reviewed classifications for legacy ownerless KBs.

Default operation is read-only. Applying a manifest requires ``--apply`` and
classifies every unknown in each targeted tenant. The tool
never infers product ownership from a missing binding or from system metadata.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable, Literal

from framework.knowledge.creation import ACTIVE_STATUSES
from framework.plugins.contracts import TransactionalScopeWriteValidator
from framework.plugins.registry import PluginProviderNotFoundError, plugin_registry
from framework.tenant_discovery import build_tenant_database_url, resolve_tenants

MANIFEST_VERSION = 1
Classification = Literal["owned", "unknown", "quarantined", "invalid"]
TenantConnector = Callable[[str, Mapping[str, str], bool], AbstractContextManager[Any]]
_MANIFEST_KEYS = {"version", "reviewed_by", "change_id", "classifications"}
_ENTRY_BASE_KEYS = {"tenant", "kb_id", "action", "evidence", "expected_updated_at"}
_OWNER_KEYS = {"provider", "scope_type", "scope_id"}


class OwnerInventoryError(ValueError):
    """The inventory or reviewed manifest violates the rollout contract."""


class ManifestApplyError(OwnerInventoryError):
    """A manifest failed after zero or more committed batches."""

    def __init__(self, message: str, results: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.results = results


def _psycopg_url(value: str) -> str:
    return value.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg://", "postgresql://")


def _default_connector(tenant: str, env: Mapping[str, str], read_only: bool) -> AbstractContextManager[Any]:
    import psycopg
    from psycopg.rows import dict_row

    options = "-c default_transaction_read_only=on" if read_only else None
    return psycopg.connect(
        _psycopg_url(build_tenant_database_url(tenant, env=env)),
        options=options,
        row_factory=dict_row,
    )


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise OwnerInventoryError(f"{field} must be non-empty text without surrounding whitespace")
    return value


def _owner_tuple(row: Mapping[str, Any]) -> tuple[str, str, str] | None:
    values = tuple(row.get(key) for key in ("owner_provider", "owner_scope_type", "owner_scope_id"))
    if all(value is None for value in values):
        return None
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise OwnerInventoryError("owner tuple is partial or blank")
    return values  # type: ignore[return-value]


def _receipt_digest(receipt: object, *, quarantine: bool) -> str | None:
    if not isinstance(receipt, dict):
        return None
    required = ("manifest_digest", "reviewed_by", "change_id", "evidence")
    if quarantine:
        required += ("reason",)
    values = tuple(receipt.get(field) for field in required)
    if any(not isinstance(value, str) or not value.strip() or value != value.strip() for value in values):
        return None
    digest = values[0]
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
    ):
        return None
    return digest


def classify_kb_row(row: Mapping[str, Any]) -> Classification:
    try:
        owner = _owner_tuple(row)
    except OwnerInventoryError:
        return "invalid"
    if owner is not None:
        return "owned"
    if row.get("available") is False and _receipt_digest(row.get("owner_quarantine_receipt"), quarantine=True):
        return "quarantined"
    return "unknown"


def _serialize_timestamp(value: object) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if value is not None else None


def _declared_system_kb_ids(tenant: str) -> frozenset[str]:
    from framework.knowledge.kb_templates import load_kb_templates
    from framework.knowledge.system_kbs import SYSTEM_KB_SPECS

    template_ids = {
        template.id
        for template in load_kb_templates()
        if template.id is not None and not template.template_only and template.applies_to_tenant(tenant)
    }
    framework_ids = {spec.id for spec in SYSTEM_KB_SPECS.values()}
    return frozenset(framework_ids | template_ids)


def _load_inventory(
    connection: Any,
    *,
    declared_system_kb_ids: frozenset[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id::text AS kb_id, available, is_active, updated_at,
                   owner_provider, owner_scope_type, owner_scope_id,
                   owner_classification_receipt, owner_quarantine_receipt,
                   COALESCE(extra_metadata, '{}'::jsonb) AS extra_metadata
            FROM knowledge_bases
            ORDER BY id
            """
        )
        kb_rows = [dict(row) for row in cursor.fetchall()]
        cursor.execute(
            """
            SELECT resource_id AS kb_id, provider, scope_type, scope_id, binding_action
            FROM scoped_resource_bindings
            WHERE resource_type = 'knowledge_base'
            ORDER BY resource_id, provider, scope_type, scope_id, binding_action
            """
        )
        bindings = [dict(row) for row in cursor.fetchall()]
        cursor.execute(
            """
            SELECT id::text AS operation_id, target_kb_id::text AS target_kb_id,
                   status, owner_protocol_version,
                   owner_provider, owner_scope_type, owner_scope_id
            FROM kb_creation_operations
            WHERE dismissed_at IS NULL AND status = ANY(%s)
            ORDER BY id
            """,
            (sorted(ACTIVE_STATUSES),),
        )
        operations = [dict(row) for row in cursor.fetchall()]

    bindings_by_kb: dict[str, list[dict[str, str]]] = {}
    for binding in bindings:
        bindings_by_kb.setdefault(binding["kb_id"], []).append(
            {
                "provider": binding["provider"],
                "scope_type": binding["scope_type"],
                "scope_id": binding["scope_id"],
                "binding_action": binding["binding_action"],
            }
        )

    inventory: list[dict[str, Any]] = []
    for row in kb_rows:
        classification = classify_kb_row(row)
        inventory.append(
            {
                "kb_id": row["kb_id"],
                "classification": classification,
                "available": bool(row["available"]),
                "active": bool(row["is_active"]),
                "updated_at": _serialize_timestamp(row["updated_at"]),
                "owner": (
                    {
                        "provider": row["owner_provider"],
                        "scope_type": row["owner_scope_type"],
                        "scope_id": row["owner_scope_id"],
                    }
                    if classification == "owned"
                    else None
                ),
                "classification_manifest_digest": _receipt_digest(
                    row["owner_classification_receipt"], quarantine=False
                ),
                "quarantine_manifest_digest": _receipt_digest(row["owner_quarantine_receipt"], quarantine=True),
                "evidence": {
                    "system_managed": row["kb_id"] in declared_system_kb_ids,
                    "binding_scopes": bindings_by_kb.get(row["kb_id"], []),
                },
            }
        )
    return inventory, operations


def inventory_tenant(
    connection: Any,
    tenant: str,
    *,
    declared_system_kb_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    inventory, operations = _load_inventory(
        connection,
        declared_system_kb_ids=(
            _declared_system_kb_ids(tenant) if declared_system_kb_ids is None else declared_system_kb_ids
        ),
    )
    summary = dict.fromkeys(("owned", "unknown", "quarantined", "invalid"), 0)
    for row in inventory:
        summary[row["classification"]] += 1
    ownerless_operations = [
        {
            "operation_id": row["operation_id"],
            "target_kb_id": row["target_kb_id"],
            "status": row["status"],
        }
        for row in operations
        if row["owner_protocol_version"] is None or classify_kb_row(row) != "owned"
    ]
    unclassified = [row["kb_id"] for row in inventory if row["classification"] == "unknown"]
    return {
        "tenant": tenant,
        "ok_for_strict_read": not unclassified and summary["invalid"] == 0,
        "ok_for_strict_create": not ownerless_operations,
        "summary": summary,
        "unclassified_kb_ids": unclassified,
        "ownerless_nonterminal_operations": ownerless_operations,
        "knowledge_bases": inventory,
    }


def _canonical_manifest(manifest: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    unknown_manifest_keys = sorted(set(manifest) - _MANIFEST_KEYS)
    if unknown_manifest_keys:
        raise OwnerInventoryError(f"manifest contains unknown fields: {unknown_manifest_keys}")
    if type(manifest.get("version")) is not int or manifest.get("version") != MANIFEST_VERSION:
        raise OwnerInventoryError(f"manifest version must be {MANIFEST_VERSION}")
    reviewed_by = _text(manifest.get("reviewed_by"), "reviewed_by")
    change_id = _text(manifest.get("change_id"), "change_id")
    raw_entries = manifest.get("classifications")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise OwnerInventoryError("classifications must be a non-empty array")

    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for index, raw in enumerate(raw_entries):
        if not isinstance(raw, dict):
            raise OwnerInventoryError(f"classifications[{index}] must be an object")
        action = raw.get("action")
        allowed_entry_keys = _ENTRY_BASE_KEYS | ({"owner"} if action == "assign" else {"reason"})
        unknown_entry_keys = sorted(set(raw) - allowed_entry_keys)
        if unknown_entry_keys:
            raise OwnerInventoryError(f"classifications[{index}] contains unknown fields: {unknown_entry_keys}")
        tenant = _text(raw.get("tenant"), f"classifications[{index}].tenant")
        kb_id = _text(raw.get("kb_id"), f"classifications[{index}].kb_id")
        key = (tenant, kb_id)
        if key in seen:
            raise OwnerInventoryError(f"duplicate classification for tenant={tenant} kb_id={kb_id}")
        seen.add(key)
        evidence = _text(raw.get("evidence"), f"classifications[{index}].evidence")
        expected_updated_at = _text(
            raw.get("expected_updated_at"),
            f"classifications[{index}].expected_updated_at",
        )
        entry: dict[str, Any] = {
            "tenant": tenant,
            "kb_id": kb_id,
            "action": action,
            "evidence": evidence,
            "expected_updated_at": expected_updated_at,
        }
        if action == "assign":
            owner = raw.get("owner")
            if not isinstance(owner, dict):
                raise OwnerInventoryError(f"classifications[{index}].owner must be an object")
            unknown_owner_keys = sorted(set(owner) - _OWNER_KEYS)
            if unknown_owner_keys:
                raise OwnerInventoryError(
                    f"classifications[{index}].owner contains unknown fields: {unknown_owner_keys}"
                )
            entry["owner"] = {
                field: _text(owner.get(field), f"classifications[{index}].owner.{field}")
                for field in ("provider", "scope_type", "scope_id")
            }
        elif action == "quarantine":
            entry["reason"] = _text(raw.get("reason"), f"classifications[{index}].reason")
        else:
            raise OwnerInventoryError(f"classifications[{index}].action must be assign or quarantine")
        entries.append(entry)

    canonical = {
        "version": MANIFEST_VERSION,
        "reviewed_by": reviewed_by,
        "change_id": change_id,
        "classifications": sorted(entries, key=lambda item: (item["tenant"], item["kb_id"])),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    return canonical, hashlib.sha256(encoded).hexdigest()


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise OwnerInventoryError(f"manifest contains duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise OwnerInventoryError(f"manifest contains invalid JSON constant: {value}")


def _load_manifest(path: Path) -> Mapping[str, Any]:
    try:
        parsed = json.loads(
            path.read_text(),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except json.JSONDecodeError as exc:
        raise OwnerInventoryError(f"manifest is not valid JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise OwnerInventoryError("manifest must be a JSON object")
    return parsed


def validate_manifest_coverage(
    manifest: Mapping[str, Any],
    reports: Sequence[Mapping[str, Any]],
    manifest_digest: str,
) -> None:
    rows = {(str(report["tenant"]), str(row["kb_id"])): row for report in reports for row in report["knowledge_bases"]}
    expected = {(str(report["tenant"]), str(kb_id)) for report in reports for kb_id in report["unclassified_kb_ids"]}
    accepted: set[tuple[str, str]] = set()
    for entry in manifest["classifications"]:
        key = (entry["tenant"], entry["kb_id"])
        row = rows.get(key)
        if key in expected:
            if entry["action"] == "quarantine":
                accepted.add(key)
            else:
                desired = entry["owner"]
                binding_scopes = row.get("evidence", {}).get("binding_scopes", []) if row is not None else []
                matches_binding = any(
                    binding.get("provider") == desired["provider"]
                    and binding.get("scope_type") == desired["scope_type"]
                    and binding.get("scope_id") == desired["scope_id"]
                    and binding.get("binding_action") == "add"
                    for binding in binding_scopes
                )
                code_declared_product = (
                    row is not None
                    and row.get("evidence", {}).get("system_managed") is True
                    and desired["scope_type"] == "product"
                )
                if matches_binding or code_declared_product:
                    accepted.add(key)
        elif row is not None and entry["action"] == "assign":
            desired = entry["owner"]
            if row.get("owner") == desired and row.get("classification_manifest_digest") == manifest_digest:
                accepted.add(key)
        elif (
            row is not None
            and entry["action"] == "quarantine"
            and row.get("classification") == "quarantined"
            and row.get("quarantine_manifest_digest") == manifest_digest
        ):
            accepted.add(key)
    actual = {(entry["tenant"], entry["kb_id"]) for entry in manifest["classifications"]}
    if expected - accepted or actual != accepted:
        missing = sorted(expected - accepted)
        extra = sorted(actual - accepted)
        raise OwnerInventoryError(f"manifest coverage mismatch; missing={missing}, extra={extra}")


def _apply_entry(
    connection: Any,
    entry: Mapping[str, Any],
    audit: Mapping[str, str],
    *,
    declared_system_kb_ids: frozenset[str],
) -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT available, updated_at, owner_provider, owner_scope_type, owner_scope_id,
                   owner_classification_receipt, owner_quarantine_receipt
            FROM knowledge_bases
            WHERE id = %s::uuid
            FOR UPDATE
            """,
            (entry["kb_id"],),
        )
        row = cursor.fetchone()
        if row is None:
            raise OwnerInventoryError(f"KB disappeared during classification: {entry['kb_id']}")
        row = dict(row)
        existing_owner = _owner_tuple(row)
        if entry["action"] == "assign":
            desired = entry["owner"]
            desired_tuple = (desired["provider"], desired["scope_type"], desired["scope_id"])
            if existing_owner == desired_tuple:
                if _receipt_digest(row["owner_classification_receipt"], quarantine=False) == audit["manifest_digest"]:
                    return "already_applied"
                raise OwnerInventoryError(f"KB was classified by a different manifest: {entry['kb_id']}")
            if existing_owner is not None:
                raise OwnerInventoryError(f"KB already has a different immutable owner: {entry['kb_id']}")
        elif (
            row["available"] is False
            and _receipt_digest(row["owner_quarantine_receipt"], quarantine=True) == audit["manifest_digest"]
        ):
            if existing_owner is not None:
                raise OwnerInventoryError(
                    f"KB already has an immutable owner and cannot be quarantined: {entry['kb_id']}"
                )
            return "already_applied"

        if entry["action"] == "quarantine" and existing_owner is not None:
            raise OwnerInventoryError(f"KB already has an immutable owner and cannot be quarantined: {entry['kb_id']}")

        if entry["action"] == "assign":
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM scoped_resource_bindings
                    WHERE resource_type = 'knowledge_base'
                      AND resource_id = %s
                      AND provider = %s
                      AND scope_type = %s
                      AND scope_id = %s
                      AND binding_action = 'add'
                )
                """,
                (entry["kb_id"], *desired_tuple),
            )
            matches_binding = cursor.fetchone()["exists"]
            code_declared_product = entry["kb_id"] in declared_system_kb_ids and desired_tuple[1] == "product"
            if not matches_binding and not code_declared_product:
                raise OwnerInventoryError(f"KB owner does not match reviewed binding evidence: {entry['kb_id']}")

        if _serialize_timestamp(row["updated_at"]) != entry["expected_updated_at"]:
            raise OwnerInventoryError(f"KB changed after inventory: {entry['kb_id']}")
        receipt = {
            "manifest_digest": audit["manifest_digest"],
            "reviewed_by": audit["reviewed_by"],
            "change_id": audit["change_id"],
            "evidence": entry["evidence"],
        }
        if entry["action"] == "assign":
            cursor.execute(
                """
                UPDATE knowledge_bases
                SET owner_provider = %s, owner_scope_type = %s, owner_scope_id = %s,
                    owner_classification_receipt = %s::jsonb,
                    updated_at = NOW()
                WHERE id = %s::uuid
                """,
                (*desired_tuple, json.dumps(receipt), entry["kb_id"]),
            )
        else:
            receipt["reason"] = entry["reason"]
            cursor.execute(
                """
                UPDATE knowledge_bases
                SET available = false,
                    owner_quarantine_receipt = %s::jsonb,
                    updated_at = NOW()
                WHERE id = %s::uuid
                """,
                (json.dumps(receipt), entry["kb_id"]),
            )
    return "applied"


def apply_manifest(
    manifest: Mapping[str, Any],
    manifest_digest: str,
    *,
    env: Mapping[str, str],
    connector: TenantConnector,
    batch_size: int,
    declared_system_kb_ids_by_tenant: Mapping[str, frozenset[str]] | None = None,
) -> list[dict[str, Any]]:
    # Preflight the entire manifest: a later guarded assignment must not leave
    # earlier tenant batches committed. This synchronous tool cannot honor an
    # AsyncSession guard in its actual psycopg writing transaction.
    providers = {entry["owner"]["provider"] for entry in manifest["classifications"] if entry["action"] == "assign"}
    for provider in sorted(providers):
        try:
            resolver = plugin_registry.get_scope_resolver(provider)
        except PluginProviderNotFoundError:
            continue
        if isinstance(resolver, TransactionalScopeWriteValidator):
            raise OwnerInventoryError(
                "Owner assignment requires transactional scope validation; offline apply is unavailable"
            )
    entries_by_tenant: dict[str, list[Mapping[str, Any]]] = {}
    for entry in manifest["classifications"]:
        entries_by_tenant.setdefault(entry["tenant"], []).append(entry)
    results: list[dict[str, Any]] = []
    audit = {
        "manifest_digest": manifest_digest,
        "reviewed_by": manifest["reviewed_by"],
        "change_id": manifest["change_id"],
    }
    for tenant, entries in entries_by_tenant.items():
        declared_system_kb_ids = (
            _declared_system_kb_ids(tenant)
            if declared_system_kb_ids_by_tenant is None
            else declared_system_kb_ids_by_tenant.get(tenant, frozenset())
        )
        counts = {"applied": 0, "already_applied": 0}
        try:
            with connector(tenant, env, False) as connection:
                for start in range(0, len(entries), batch_size):
                    batch_counts = {"applied": 0, "already_applied": 0}
                    with connection.transaction():
                        for entry in entries[start : start + batch_size]:
                            batch_counts[
                                _apply_entry(
                                    connection,
                                    entry,
                                    audit,
                                    declared_system_kb_ids=declared_system_kb_ids,
                                )
                            ] += 1
                    for status, count in batch_counts.items():
                        counts[status] += count
        except Exception as exc:
            results.append({"tenant": tenant, **counts})
            detail = str(exc) if isinstance(exc, OwnerInventoryError) else "tenant classification failed"
            raise ManifestApplyError(f"manifest apply failed for tenant={tenant}: {detail}", results) from exc
        else:
            results.append({"tenant": tenant, **counts})
    return results


def _audit(
    tenants: Sequence[str],
    *,
    env: Mapping[str, str],
    connector: TenantConnector,
) -> list[dict[str, Any]]:
    reports = []
    for tenant in tenants:
        with connector(tenant, env, True) as connection:
            reports.append(inventory_tenant(connection, tenant))
    return reports


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant", action="append", dest="tenants")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args(argv)
    if args.batch_size < 1 or args.batch_size > 1000:
        parser.error("--batch-size must be between 1 and 1000")
    if args.apply and args.manifest is None:
        parser.error("--apply requires --manifest")
    if args.manifest is not None and not args.apply:
        parser.error("--manifest requires --apply")

    env = os.environ
    connector = _default_connector
    try:
        # System KB declarations can come from configured extension content
        # roots. Standalone operator tooling does not run the application
        # lifespan, so compose those extensions explicitly before deriving
        # classification evidence. Discovery failures must stop the rollout;
        # silently omitting a configured declaration would make a legitimate
        # system KB impossible to classify without fabricated evidence.
        from framework.extensions.loader import load_configured_extensions

        load_configured_extensions()
        tenants = list(dict.fromkeys(args.tenants or resolve_tenants()))
        if not tenants:
            raise OwnerInventoryError("No active tenant databases were resolved")
        before = _audit(tenants, env=env, connector=connector)
        result: dict[str, Any] = {
            "audit": "knowledge_base_owner_inventory",
            "ok": all(report["ok_for_strict_read"] and report["ok_for_strict_create"] for report in before),
            "tenants": before,
        }
        if args.apply:
            raw_manifest = _load_manifest(args.manifest)
            manifest, digest = _canonical_manifest(raw_manifest)
            manifest_tenants = sorted({entry["tenant"] for entry in manifest["classifications"]})
            if sorted(tenants) != manifest_tenants:
                raise OwnerInventoryError(
                    f"target tenants must exactly match manifest tenants: target={sorted(tenants)}, "
                    f"manifest={manifest_tenants}"
                )
            validate_manifest_coverage(manifest, before, digest)
            result["manifest_digest"] = digest
            try:
                result["apply"] = apply_manifest(
                    manifest,
                    digest,
                    env=env,
                    connector=connector,
                    batch_size=args.batch_size,
                )
            except ManifestApplyError as exc:
                result["apply"] = exc.results
                result["ok"] = False
                result["error"] = f"{type(exc).__name__}: {exc}"
                try:
                    result["tenants"] = _audit(tenants, env=env, connector=connector)
                except Exception as audit_exc:  # noqa: BLE001 - preserve committed apply results
                    detail = (
                        str(audit_exc) if isinstance(audit_exc, OwnerInventoryError) else "post-failure audit failed"
                    )
                    result["post_failure_audit_error"] = f"{type(audit_exc).__name__}: {detail}"
                print(json.dumps(result, indent=2, sort_keys=True))
                return 1
            result["tenants"] = _audit(tenants, env=env, connector=connector)
            result["ok"] = all(
                report["ok_for_strict_read"] and report["ok_for_strict_create"] for report in result["tenants"]
            )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1
    except Exception as exc:  # noqa: BLE001 - preserve a non-secret machine-readable failure
        detail = str(exc) if isinstance(exc, OwnerInventoryError) else "inventory operation failed"
        print(
            json.dumps(
                {
                    "audit": "knowledge_base_owner_inventory",
                    "ok": False,
                    "error": f"{type(exc).__name__}: {detail}",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
