#!/usr/bin/env python3
"""One-tenant operator recovery. Never run implicitly on deploy or request paths.

Rebuild/resume/retire require the dedicated PostgreSQL recovery role.
Delivery/recovery never drain persistence_outbox or make provider calls.
"""

import argparse
import asyncio
from datetime import date
import json
from pathlib import Path
import uuid

import sqlalchemy as sa

from agentflow_core.budget.funder_authority import AuthorityConflict, AuthorityUnavailable, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import (
    deliver_funder_events,
    fence_from_row,
    recover_funder_reservations,
)
from agentflow_core.budget.funder_rebuild import RebuildPending, rebuild_funder
from agentflow_core.budget.funder_retirement import retire_funder_generation
from agentflow_core.budget.identity import require_sha256_digest
from agentflow_core.budget.operator_repair import (
    InventoryTarget,
    RepairRefused,
    decode_cursor,
    inventory_budget,
    load_context_file,
    repair_budget,
    verify_database_binding,
)
from agentflow_core.config import settings as config
from agentflow_core.config.settings import REDIS_URL
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.security.redaction import redact_text


async def run(args: argparse.Namespace) -> None:
    # Scoped cap ownership is an extension contribution, also on operator and
    # financial-only worker paths that do not start the ASGI application.
    from agentflow_core.extensions.loader import load_configured_extensions

    if args.action in {"inventory", "repair"}:
        target = InventoryTarget(args.tenant, args.environment, args.period)
        if target.environment != config.settings.ENVIRONMENT:
            raise RepairRefused("target_binding_mismatch")
    load_configured_extensions()
    if args.action == "worker":
        from agentflow_core.workers.funder_recovery_worker import run_funder_recovery_worker

        await run_funder_recovery_worker(REDIS_URL, lambda: (args.tenant,))
        return
    async with tenant_context(args.tenant):
        if args.action in {"inventory", "repair"}:
            target.verify_binding()
        database = await get_database()
        sessions = database.async_session_factory
        if args.action in {"inventory", "repair"}:
            target = InventoryTarget(args.tenant, args.environment, args.period)
            await verify_database_binding(sessions, target)
            context = load_context_file(args.context_file) if args.context_file else None
            async with FunderRedisAuthority.connect(REDIS_URL, max_connections=2) as authority:
                if args.action == "inventory":
                    result = await inventory_budget(
                        sessions, authority, target, subject=args.subject, limit=args.limit, cursor=args.cursor
                    )
                else:
                    result = await repair_budget(
                        sessions,
                        authority,
                        target,
                        subject=args.subject,
                        actor=args.actor,
                        reason=args.reason,
                        context=context,
                        resume_run_id=args.run_id,
                        max_pages=args.max_pages,
                    )
            # Only allowlisted result fields are emitted, including redacted
            # operator text rather than arbitrary exception/config payloads.
            for item in result.get("contexts", []):
                if item.get("run_actor"):
                    item["run_actor"] = redact_text(item["run_actor"], max_chars=256)
            print(json.dumps(result, sort_keys=True))
            return
        if args.action == "recover":
            print(
                {
                    "unknown_retained": await recover_funder_reservations(
                        sessions, tenant_id=args.tenant, limit=args.limit
                    )
                }
            )
            return
        async with FunderRedisAuthority.connect(REDIS_URL, max_connections=2) as authority:
            if args.action == "deliver":
                print(
                    {
                        "delivered": await deliver_funder_events(
                            sessions, authority, tenant_id=args.tenant, limit=args.limit
                        )
                    }
                )
                return
            async with sessions() as session:
                row = (
                    (
                        await session.execute(
                            sa.text("""
                        SELECT * FROM funder_authorities WHERE tenant_name=:tenant
                            AND subject_key=:subject AND period_start=:period
                    """),
                            {"tenant": args.tenant, "subject": args.subject, "period": args.period},
                        )
                    )
                    .mappings()
                    .one()
                )
            fence = fence_from_row(row)
            if args.action == "retire":
                print(
                    {
                        "retired": await retire_funder_generation(
                            sessions, authority, fence, run_id=args.run_id, limit=args.limit
                        )
                    }
                )
                return
            fence = await rebuild_funder(
                sessions,
                authority,
                fence,
                actor=args.actor,
                reason=args.reason,
                resume_run_id=args.run_id if args.action == "resume" else None,
            )
            state = await authority.read(fence)
            print(
                {
                    "tenant": args.tenant,
                    "subject": fence.subject_key,
                    "generation": str(fence.generation),
                    "settled_usd": str(state.settled_usd),
                    "reserved_usd": str(state.reserved_usd),
                    "active_attempts": state.active_attempts,
                }
            )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "rebuild",
            "resume",
            "retire",
            "recover",
            "deliver",
            "worker",
            "inventory",
            "repair",
        ),
    )
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--subject")
    parser.add_argument("--period", type=date.fromisoformat)
    parser.add_argument("--environment")
    parser.add_argument("--actor")
    parser.add_argument("--reason")
    parser.add_argument("--run-id", type=uuid.UUID)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--cursor", help="Continuation from inventory for the identical target")
    parser.add_argument(
        "--context-file", type=Path, help="One verified BudgetContext JSON manifest for an exact target"
    )
    parser.add_argument("--max-pages", type=int, default=100, help="Bounded rebuild pages for repair, 1..100")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 100:
        parser.error("limit must be 1..100")
    if args.action not in {"recover", "deliver", "worker", "inventory"} and not all(
        (args.subject, args.period, args.actor, args.reason)
    ):
        parser.error("subject, period, actor and reason are required for privileged recovery")
    if args.action in {"resume", "retire"} and args.run_id is None:
        parser.error("resume/retire requires run-id")
    if args.action in {"inventory", "repair"}:
        try:
            if args.environment is None or args.period is None:
                raise ValueError("inventory/repair requires environment and period")
            target = InventoryTarget(args.tenant, args.environment, args.period)
            if args.subject is not None:
                require_sha256_digest(args.subject, field_name="subject")
            if args.subject is not None and args.cursor is not None:
                raise ValueError("subject and cursor are mutually exclusive")
            decode_cursor(target, args.cursor)
            if not 1 <= args.max_pages <= 100:
                raise ValueError("max-pages must be 1..100")
            if args.action == "inventory" and (args.context_file or args.run_id or args.actor or args.reason):
                raise ValueError("inventory does not accept mutation fields or context-file")
            if args.action == "repair" and args.cursor:
                raise ValueError("repair requires one exact subject, not a cursor")
            if args.action == "repair":
                for value in (args.actor, args.reason):
                    if not value or value != value.strip() or len(value) > 512:
                        raise ValueError("actor/reason must be exact bounded strings")
        except ValueError as exc:
            parser.error(str(exc))
    elif args.cursor or args.context_file or args.max_pages != 100:
        parser.error("cursor/context-file/max-pages only apply to inventory/repair")
    return args


def main() -> None:
    args = parse_args()
    try:
        asyncio.run(run(args))
    except RebuildPending as pending:
        if args.action == "repair":
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "target": {
                            **InventoryTarget(args.tenant, args.environment, args.period).payload(),
                            "subject": args.subject,
                        },
                        "status": "checkpointed_closed",
                        "resume_run_id": str(pending.run_id),
                    }
                )
            )
        else:
            print({"status": "checkpointed_closed", "resume_run_id": str(pending.run_id)})
        raise SystemExit(2) from pending
    except Exception as exc:
        if args.action not in {"inventory", "repair"}:
            raise
        refusal = isinstance(exc, (RepairRefused, PermissionError, ValueError, AuthorityUnavailable, AuthorityConflict))
        code = getattr(getattr(exc, "orig", None), "sqlstate", None)
        reason = (
            str(exc)
            if isinstance(exc, RepairRefused)
            else "recovery_role_required"
            if isinstance(exc, PermissionError)
            else "financial_precondition_unmet"
            if isinstance(exc, (AuthorityUnavailable, AuthorityConflict))
            else "schema_unavailable"
            if code == "42P01"
            else "permission_denied"
            if code == "42501"
            else "invalid_target"
            if isinstance(exc, ValueError)
            else "target_unavailable"
        )
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "target": {
                        **InventoryTarget(args.tenant, args.environment, args.period).payload(),
                        "subject": args.subject,
                    },
                    "status": "refused" if refusal else "failed",
                    "reason": reason,
                }
            )
        )
        raise SystemExit(3 if refusal else 4) from None


if __name__ == "__main__":
    main()
