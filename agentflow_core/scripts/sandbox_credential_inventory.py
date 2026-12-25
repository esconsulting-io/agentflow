#!/usr/bin/env python3
"""Metadata-only inventory and explicit verified tenant sandbox credential retirement.

Read-only by default. Retirement changes only the tenant capability policy, never saved source or credentials.
Use explicit tenant names; source is represented only by hashes and conservative classifications.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from agentflow_core.database.connection import tenant_context
from agentflow_core.tenant_discovery import build_tenant_database_url
from agentflow_core.tools.sandbox.credential_inventory import (
    TOOL_INVENTORY_QUERY,
    inventory_rows as inventory_rows,
    reviewed_inventory as reviewed_inventory,
)
from agentflow_core.tools.sandbox.credential_policy import CredentialRetirementBlocked
from agentflow_core.tools.sandbox.module_source import load_module_source


async def inventory_tenant(tenant: str, *, read_module_blobs: bool = False) -> dict[str, Any]:
    url = build_tenant_database_url(tenant).replace("postgresql+asyncpg://", "postgresql://")
    connection = await psycopg.AsyncConnection.connect(
        url, options="-c default_transaction_read_only=on", row_factory=dict_row
    )
    async with connection:
        cursor = await connection.execute(
            "SELECT current_database() AS database, current_setting('transaction_read_only') AS read_only"
        )
        identity = await cursor.fetchone()
        if identity is None or identity["database"] != tenant or identity["read_only"] != "on":
            raise RuntimeError("Inventory requires the exact tenant and a read-only transaction")
        cursor = await connection.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name IN ('tools', 'agent_tools')"
        )
        columns: dict[str, set[str]] = {"tools": set(), "agent_tools": set()}
        for column in await cursor.fetchall():
            columns[column["table_name"]].add(column["column_name"])
        required = {"id", "source", "function_code", "configuration"}
        metadata_column = "extra_metadata" if "extra_metadata" in columns["tools"] else "metadata"
        if not required <= columns["tools"] or metadata_column not in columns["tools"]:
            return {"tenant": tenant, "source_complete": False, "error_type": "UnsupportedToolsSchema"}
        query = TOOL_INVENTORY_QUERY.replace("t.extra_metadata,", f't."{metadata_column}" AS extra_metadata,').replace(
            "t.extra_metadata ?", f't."{metadata_column}" ?'
        )
        lifecycle_known = {"available", "archived_at"} <= columns["tools"]
        if not lifecycle_known:
            query = query.replace("t.available, t.archived_at", "NULL AS available, NULL AS archived_at")
        if "tool_id" not in columns["agent_tools"]:
            return {"tenant": tenant, "source_complete": False, "error_type": "UnsupportedAssignmentsSchema"}
        if "archived_at" not in columns["agent_tools"]:
            # A tenant not yet migrated past the CQ-093 expand still spells a live link as is_active.
            if "is_active" not in columns["agent_tools"]:
                return {"tenant": tenant, "source_complete": False, "error_type": "UnsupportedAssignmentsSchema"}
            query = query.replace("FROM agent_tools WHERE archived_at IS NULL", "FROM agent_tools WHERE is_active")
        cursor = await connection.execute("SELECT to_regclass('sandbox_credential_policy') AS policy")
        policy_present = (await cursor.fetchone())["policy"] is not None
        revision = None
        if policy_present:
            cursor = await connection.execute("SELECT catalog_revision FROM sandbox_credential_policy WHERE singleton")
            revision = (await cursor.fetchone())["catalog_revision"]
        cursor = await connection.execute(query)
        rows = [{**row, "lifecycle_known": lifecycle_known} for row in await cursor.fetchall()]
        async with tenant_context(tenant):
            result = await inventory_rows(
                rows, tenant=tenant, module_loader=load_module_source if read_module_blobs else None
            )
        if policy_present:
            cursor = await connection.execute("SELECT catalog_revision FROM sandbox_credential_policy WHERE singleton")
            if (await cursor.fetchone())["catalog_revision"] != revision:
                raise RuntimeError("Saved tool catalog changed during inventory; retry the read-only inventory")
    return {
        "tenant": tenant,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "lifecycle_columns_present": lifecycle_known,
        "metadata_column": metadata_column,
        "credential_catalog_revision": revision,
        **result,
    }


async def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", action="append", required=True, help="Explicit reviewed tenant; never discovered")
    parser.add_argument(
        "--read-module-blobs",
        action="store_true",
        help="Read hash-verified archived module blobs through configured tenant storage",
    )
    parser.add_argument(
        "--review-manifest", type=Path, help="Exact-source operator review; supported for one tenant per run"
    )
    parser.add_argument(
        "--retire-raw-credentials",
        action="store_true",
        help="Commit verified retirement for one tenant; requires exact owner review and ordinary-run proof",
    )
    parser.add_argument(
        "--runtime-rollout-receipt", type=Path, help="Private, current serving-role rollout attestation"
    )
    parser.add_argument("--runtime-rollout-sha256", help="Expected exact byte digest of the serving-role receipt")
    args = parser.parse_args()
    if args.retire_raw_credentials and (
        args.review_manifest is None or args.runtime_rollout_receipt is None or args.runtime_rollout_sha256 is None
    ):
        parser.error("Tenant retirement requires review manifest and source-bound serving-runtime receipt/digest")
    if not args.retire_raw_credentials and (
        args.runtime_rollout_receipt is not None or args.runtime_rollout_sha256 is not None
    ):
        parser.error("Serving runtime receipts are accepted only with explicit tenant retirement")
    if args.review_manifest is not None and len(args.tenant) != 1:
        parser.error("Review one explicit tenant per manifest")
    results = []
    for tenant in args.tenant:
        try:
            report = await inventory_tenant(tenant, read_module_blobs=args.read_module_blobs)
            if args.review_manifest is not None:
                manifest = json.loads(args.review_manifest.read_text())
                report.update(reviewed_inventory(report, manifest))
                if args.retire_raw_credentials:
                    from agentflow_core.tools.sandbox.credential_policy import retire_tenant_raw_credentials

                    async with tenant_context(tenant):
                        report["cutover"] = await retire_tenant_raw_credentials(
                            tenant=tenant,
                            inventory=report,
                            manifest=manifest,
                            runtime_rollout_raw=args.runtime_rollout_receipt.read_bytes(),
                            runtime_rollout_sha256=args.runtime_rollout_sha256,
                        )
            results.append(report)
        except CredentialRetirementBlocked as exc:
            results.append({"tenant": tenant, "source_complete": False, "retirement_blocker": str(exc)})
        except Exception as exc:  # noqa: BLE001 - source/storage diagnostics may carry secrets
            results.append({"tenant": tenant, "source_complete": False, "error_type": type(exc).__name__})
    print(
        json.dumps(
            {"tenants": results, "scope": "explicit requested tenants only; no fleet completeness claim"}, indent=2
        )
    )
    return (
        0
        if all(
            report["source_complete"]
            and (args.review_manifest is None or report.get("retirement_eligible_for_requested_tenant") is True)
            for report in results
        )
        else 1
    )


if __name__ == "__main__":
    import asyncio

    raise SystemExit(asyncio.run(_main()))
