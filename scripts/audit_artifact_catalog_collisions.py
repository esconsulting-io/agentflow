"""Read-only preflight for code-default names shadowed by other tenant catalog IDs.

Run in the selected installation's operator environment. This does not bootstrap,
repair, or decide which definition should win. Any collision requires review.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
import json

import sqlalchemy as sa

from framework.artifacts.defaults import ArtifactDefault, load_artifact_defaults
from framework.database.connection import close_database, get_database, tenant_context
from framework.extensions.loader import load_configured_extensions
from framework.tenant_discovery import normalize_tenant_name, resolve_business_tenants


async def audit_tenant(tenant: str, defaults: Sequence[ArtifactDefault]) -> dict:
    """Inspect all matching rows, including private, unavailable and archived definitions."""
    async with tenant_context(tenant):
        database = await get_database()
        async with database.async_session_factory() as session:
            try:
                await session.execute(sa.text("SET TRANSACTION READ ONLY"))
                result = await session.execute(
                    sa.text(
                        """
                        SELECT a.name, a.id::text AS existing_id, d.id AS default_id
                        FROM artifacts AS a
                        JOIN unnest(CAST(:names AS text[]), CAST(:ids AS text[])) AS d(name, id)
                          ON a.name = d.name
                        WHERE a.id::text <> d.id
                        ORDER BY a.name, a.id
                        """
                    ),
                    {"names": [d.name for d in defaults], "ids": [d.id for d in defaults]},
                )
                return {"tenant": tenant, "collisions": [dict(row) for row in result.mappings()], "error": None}
            finally:
                await session.rollback()


async def audit_catalogs(tenants: Sequence[str], defaults: Sequence[ArtifactDefault]) -> list[dict]:
    reports = []
    for tenant in tenants:
        try:
            reports.append(await audit_tenant(tenant, defaults))
        except Exception:  # noqa: BLE001 - report failure without connection details or private data
            reports.append({"tenant": tenant, "collisions": [], "error": "catalog_read_failed"})
        finally:
            await close_database()
    return reports


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--exclude-tenant",
        action="append",
        default=[],
        help="Exclude this exact configured tenant from this report only; repeatable.",
    )
    return parser


async def _async_main(args: argparse.Namespace) -> int:
    try:
        configured = resolve_business_tenants()
        excluded = args.exclude_tenant
        if len(set(excluded)) != len(excluded) or any(
            normalize_tenant_name(name) != name or name not in configured for name in excluded
        ):
            raise ValueError("Excluded tenants must be distinct canonical configured tenant names")
        selected = [tenant for tenant in configured if tenant not in excluded]
        if not selected:
            raise ValueError("No business tenant databases selected")
        load_configured_extensions(raise_on_failure=True)
        defaults = load_artifact_defaults(strict=True)
        if not defaults:
            raise ValueError("No code artifact defaults discovered")
        reports = await audit_catalogs(selected, defaults)
        ok = all(row["error"] is None and not row["collisions"] for row in reports)
        report = {
            "audit": "artifact_catalog_collisions",
            "configured_tenants": configured,
            "excluded_tenants": excluded,
            "selected_tenants": selected,
            "registered_default_count": len(defaults),
            "tenants": reports,
            "ok": ok,
        }
    except Exception:  # noqa: BLE001 - configuration failures must not expose credentials or import payloads
        report = {"audit": "artifact_catalog_collisions", "ok": False, "error": "preflight_configuration_failed"}
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


def main() -> int:
    return asyncio.run(_async_main(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
