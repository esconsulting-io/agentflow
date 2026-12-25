#!/usr/bin/env python3
"""Audit or quarantine orphaned legacy name-keyed KB upload directories.

The default is read-only. ``--apply`` moves only directories whose name is not
owned by any currently resolved tenant database. Active or ambiguous names and
symlinks are always left for manual review.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

from agentflow_core.knowledge.upload_staging import kb_upload_tenant_partition
from agentflow_core.tenant_discovery import build_tenant_database_url, discover_tenants_from_postgres, resolve_tenants

_PARTITION_RE = re.compile(r"^[0-9a-f]{64}$")
_CHANGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PARTIAL_TENANT_ENV = ("TENANT", "TENANT_NAMES", "TENANT_DATABASES")


def _psycopg_url(value: str) -> str:
    return value.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg://", "postgresql://")


def load_active_name_counts(tenants: Iterable[str], *, env: Mapping[str, str]) -> Counter[str]:
    import psycopg

    counts: Counter[str] = Counter()
    for tenant in tenants:
        with (
            psycopg.connect(_psycopg_url(build_tenant_database_url(tenant, env=env))) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT name FROM knowledge_bases")
            counts.update(str(row[0]) for row in cursor.fetchall())
    return counts


def classify_legacy_directories(
    root: Path,
    active_names: Counter[str],
    *,
    tenant_partitions: set[str],
) -> list[dict[str, Any]]:
    if not root.exists():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(root.iterdir(), key=lambda item: item.name):
        owner_count = active_names[path.name]
        if path.name in tenant_partitions:
            status = "current_layout"
        elif _PARTITION_RE.fullmatch(path.name):
            status = "manual_review_unknown_partition"
        elif path.is_symlink():
            status = "manual_review_symlink"
        elif not path.is_dir():
            status = "manual_review_non_directory"
        elif owner_count:
            status = "active_or_ambiguous"
        else:
            status = "orphan_candidate"
        rows.append({"name": path.name, "path": str(path), "active_owner_count": owner_count, "status": status})
    return rows


def quarantine_orphans(rows: list[dict[str, Any]], *, quarantine_root: Path) -> list[str]:
    moved: list[str] = []
    quarantine_root.mkdir(parents=True, exist_ok=False)
    for row in rows:
        if row["status"] != "orphan_candidate":
            continue
        source = Path(row["path"])
        target = quarantine_root / source.name
        if target.exists():
            raise FileExistsError(f"Quarantine target already exists: {target}")
        shutil.move(str(source), str(target))
        row["status"] = "quarantined"
        row["quarantine_path"] = str(target)
        moved.append(source.name)
    return moved


def resolve_tenants_for_run(
    *,
    apply: bool,
    explicit_tenants: list[str] | None,
    env: Mapping[str, str],
) -> tuple[list[str], str]:
    if apply:
        if explicit_tenants:
            raise ValueError("--tenant cannot be used with --apply; full PostgreSQL discovery is required")
        narrowed_by = [name for name in _PARTIAL_TENANT_ENV if env.get(name, "").strip()]
        if narrowed_by:
            raise ValueError(f"Unset {', '.join(narrowed_by)} before --apply; full PostgreSQL discovery is required")
        return discover_tenants_from_postgres(env), "postgresql_discovery"
    return (
        list(dict.fromkeys(explicit_tenants or resolve_tenants(env))),
        "explicit" if explicit_tenants else "configured_resolution",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", action="append", dest="tenants", help="Limit discovery to a tenant (repeatable)")
    parser.add_argument("--root", type=Path, default=Path("uploads/knowledge_bases"))
    parser.add_argument("--apply", action="store_true", help="Move verified orphan directories into quarantine")
    parser.add_argument("--change-id", help="Required audit/change reference when applying")
    args = parser.parse_args()

    if args.apply and (not args.change_id or not args.change_id.strip()):
        parser.error("--change-id is required with --apply")
    if args.apply and not _CHANGE_ID_RE.fullmatch(args.change_id):
        parser.error("--change-id must contain only letters, numbers, dots, underscores, and hyphens")
    try:
        tenants, tenant_source = resolve_tenants_for_run(
            apply=args.apply,
            explicit_tenants=args.tenants,
            env=os.environ,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if not tenants:
        parser.error("No active tenant databases were resolved")

    active_names = load_active_name_counts(tenants, env=os.environ)
    tenant_partitions = {kb_upload_tenant_partition(tenant) for tenant in tenants}
    rows = classify_legacy_directories(
        args.root.resolve(),
        active_names,
        tenant_partitions=tenant_partitions,
    )
    if args.apply and any(row["status"] == "manual_review_unknown_partition" for row in rows):
        parser.error("Unknown tenant-hash directories require manual review before --apply")
    quarantine_root = None
    moved: list[str] = []
    if args.apply and any(row["status"] == "orphan_candidate" for row in rows):
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        quarantine_root = args.root.resolve().parent / "knowledge_bases_quarantine" / f"{timestamp}-{args.change_id}"
        moved = quarantine_orphans(rows, quarantine_root=quarantine_root)

    print(
        json.dumps(
            {
                "applied": args.apply,
                "change_id": args.change_id,
                "tenants": tenants,
                "tenant_source": tenant_source,
                "quarantine_root": str(quarantine_root) if quarantine_root else None,
                "moved": moved,
                "directories": rows,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
