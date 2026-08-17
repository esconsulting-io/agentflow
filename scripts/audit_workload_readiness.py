#!/usr/bin/env python3
"""Read-only pre-promotion audit for AgentFlow business workloads."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
import json
from typing import Any, Literal

import sqlalchemy as sa

from framework.database.connection import close_database, get_database, tenant_context
from framework.extensions import load_configured_extensions
from framework.extensions.shutdown import run_extension_shutdown_hooks
from framework.integrations.native_provisioners import native_integration_provisioner_registry
from framework.security.redaction import redact_text
from framework.services.tenant_llm_service import get_tenant_llm_service
from framework.tenant_discovery import resolve_business_tenants

BacklogPolicy = Literal["report-only", "require-empty", "reviewed-existing"]


@dataclass(frozen=True, slots=True)
class TenantWorkloadReadiness:
    tenant: str
    openrouter_configured: bool
    native_integration_configured: bool
    native_integration_ok: bool | None
    native_integration_error: str | None
    due_scheduled_jobs: int
    oldest_scheduled_job_at: str | None
    active_scheduled_executions: int
    claimable_outbox_entries: int
    oldest_outbox_entry_at: str | None

    @property
    def backlog_count(self) -> int:
        return self.due_scheduled_jobs + self.active_scheduled_executions + self.claimable_outbox_entries


def _isoformat(value: object) -> str | None:
    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    if not callable(isoformat):
        raise TypeError(f"Expected a datetime-compatible value, got {type(value).__name__}")
    return str(isoformat())


async def _read_backlog(tenant: str) -> dict[str, Any]:
    async with tenant_context(tenant):
        database = await get_database()
        async with database.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM scheduled_jobs
                         WHERE active = true AND next_run_at <= NOW()) AS due_scheduled_jobs,
                        (SELECT MIN(next_run_at) FROM scheduled_jobs
                         WHERE active = true AND next_run_at <= NOW()) AS oldest_scheduled_job_at,
                        (SELECT COUNT(*) FROM scheduled_job_executions
                         WHERE status IN ('queued', 'running')) AS active_scheduled_executions,
                        (SELECT COUNT(*) FROM persistence_outbox
                         WHERE next_retry_at <= NOW()) AS claimable_outbox_entries,
                        (SELECT MIN(next_retry_at) FROM persistence_outbox
                         WHERE next_retry_at <= NOW()) AS oldest_outbox_entry_at
                    """
                )
            )
            return dict(result.mappings().one())


async def audit_tenant(
    tenant: str,
    *,
    require_openrouter: bool,
    native_integration_id: str | None,
) -> TenantWorkloadReadiness:
    openrouter_configured = True
    if require_openrouter:
        openrouter_configured = bool(await get_tenant_llm_service().get_api_key(tenant, "openrouter"))

    native_configured = False
    native_ok: bool | None = None
    native_error: str | None = None
    if native_integration_id is not None:
        provisioner = native_integration_provisioner_registry.require(native_integration_id)
        state = await provisioner.get_state(tenant)
        native_configured = state.availability.configured
        if native_configured:
            test_result = await provisioner.test_connection(tenant)
            native_ok = test_result.ok
            native_error = redact_text(test_result.error) if test_result.error else None

    backlog = await _read_backlog(tenant)
    return TenantWorkloadReadiness(
        tenant=tenant,
        openrouter_configured=openrouter_configured,
        native_integration_configured=native_configured,
        native_integration_ok=native_ok,
        native_integration_error=native_error,
        due_scheduled_jobs=int(backlog["due_scheduled_jobs"] or 0),
        oldest_scheduled_job_at=_isoformat(backlog["oldest_scheduled_job_at"]),
        active_scheduled_executions=int(backlog["active_scheduled_executions"] or 0),
        claimable_outbox_entries=int(backlog["claimable_outbox_entries"] or 0),
        oldest_outbox_entry_at=_isoformat(backlog["oldest_outbox_entry_at"]),
    )


async def audit_workloads(
    *,
    tenants: list[str],
    require_openrouter: bool,
    native_integration_id: str | None,
) -> list[TenantWorkloadReadiness]:
    if native_integration_id is not None:
        load_configured_extensions()
    reports: list[TenantWorkloadReadiness] = []
    for tenant in tenants:
        try:
            reports.append(
                await audit_tenant(
                    tenant,
                    require_openrouter=require_openrouter,
                    native_integration_id=native_integration_id,
                )
            )
        finally:
            # This one-off audit visits every tenant sequentially. Dispose each
            # tenant engine before opening the next so idle pools cannot consume
            # the remaining Aurora connection slots during pre-promotion checks.
            await close_database()
    return reports


def audit_failures(
    reports: list[TenantWorkloadReadiness],
    *,
    require_openrouter: bool,
    native_integration_id: str | None,
    backlog_policy: BacklogPolicy,
) -> list[str]:
    failures: list[str] = []
    for report in reports:
        if require_openrouter and not report.openrouter_configured:
            failures.append(f"{report.tenant}: no approved OpenRouter credential is resolvable")
        if (
            native_integration_id is not None
            and report.native_integration_configured
            and report.native_integration_ok is not True
        ):
            failures.append(f"{report.tenant}: configured {native_integration_id} authentication failed")
        if backlog_policy == "require-empty" and report.backlog_count:
            failures.append(f"{report.tenant}: {report.backlog_count} replayable workload entries require review")
    return failures


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-openrouter", action="store_true")
    parser.add_argument("--test-configured-native-integration", dest="native_integration_id")
    parser.add_argument(
        "--backlog-policy",
        choices=("report-only", "require-empty", "reviewed-existing"),
        default="require-empty",
    )
    return parser


async def _async_main(args: argparse.Namespace) -> int:
    tenants = resolve_business_tenants()
    if not tenants:
        print(json.dumps({"tenants": [], "failures": ["No business tenant databases were discovered"]}, sort_keys=True))
        return 1

    try:
        reports = await audit_workloads(
            tenants=tenants,
            require_openrouter=args.require_openrouter,
            native_integration_id=args.native_integration_id,
        )
        failures = audit_failures(
            reports,
            require_openrouter=args.require_openrouter,
            native_integration_id=args.native_integration_id,
            backlog_policy=args.backlog_policy,
        )
        print(
            json.dumps(
                {
                    "backlog_policy": args.backlog_policy,
                    "tenants": [asdict(report) for report in reports],
                    "failures": failures,
                },
                sort_keys=True,
            )
        )
        return 1 if failures else 0
    finally:
        await run_extension_shutdown_hooks(timeout_seconds=10.0)


def main() -> int:
    return asyncio.run(_async_main(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
