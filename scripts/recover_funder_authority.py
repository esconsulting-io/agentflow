#!/usr/bin/env python3
"""One-tenant operator recovery. Never run implicitly on deploy or request paths.

Initialize/rebuild/resume/retire require the dedicated PostgreSQL recovery role.
Delivery/recovery never drain persistence_outbox or make provider calls.
"""

import argparse
import asyncio
from datetime import date
from decimal import Decimal
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sqlalchemy as sa

from config.settings import REDIS_URL
from framework.budget.funder_authority import FunderFence, FunderRedisAuthority
from framework.budget.funder_cutover import cutover_funder
from framework.budget.funder_delivery import (
    deliver_funder_events,
    fence_from_row,
    recover_funder_reservations,
)
from framework.budget.funder_rebuild import RebuildPending, initialize_funder, rebuild_funder
from framework.budget.funder_retirement import retire_funder_generation
from framework.budget.identity import TenantShardIdentity
from framework.database.connection import get_database, tenant_context
from framework.plugins.contracts import ScopeRef


async def run(args: argparse.Namespace) -> None:
    # Scoped cap ownership is an extension contribution, also on operator and
    # financial-only worker paths that do not start the ASGI application.
    from framework.extensions import load_configured_extensions

    load_configured_extensions(raise_on_failure=True)
    if args.action == "worker":
        from framework.workers.funder_recovery_worker import run_funder_recovery_worker

        await run_funder_recovery_worker(REDIS_URL, lambda: (args.tenant,))
        return
    async with tenant_context(args.tenant):
        database = await get_database()
        sessions = database.async_session_factory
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
            if args.action in {"initialize", "cutover"}:
                fence = FunderFence(
                    shard=TenantShardIdentity.from_tenant_database(
                        environment=args.environment, tenant_database=args.tenant
                    ),
                    subject_key=args.subject,
                    period_start=args.period,
                    generation=uuid.uuid4(),
                    policy_digest=args.policy_digest,
                    cap_usd=args.cap,
                )
                if args.action == "cutover":
                    fence = await cutover_funder(
                        sessions,
                        authority,
                        fence,
                        actor=args.actor,
                        reason=args.reason,
                        writers_quiesced=args.confirm_legacy_writers_quiesced,
                        include_unscoped=args.unscoped_provider is not None,
                        unscoped_provider=args.unscoped_provider,
                        policy_template_id=args.policy_template,
                        has_cap_override=args.scoped_cap_override,
                        cap_scope=ScopeRef(
                            provider=args.cap_scope_provider, scope_type=args.cap_scope_type, scope_id=args.cap_scope_id
                        )
                        if args.cap_scope_provider
                        else None,
                    )
                else:
                    await initialize_funder(sessions, authority, fence, actor=args.actor, reason=args.reason)
            else:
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("initialize", "cutover", "rebuild", "resume", "retire", "recover", "deliver", "worker")
    )
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--subject")
    parser.add_argument("--period", type=date.fromisoformat)
    parser.add_argument("--environment")
    parser.add_argument("--policy-digest")
    parser.add_argument("--cap", type=Decimal)
    parser.add_argument("--actor")
    parser.add_argument("--reason")
    parser.add_argument("--run-id", type=uuid.UUID)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--confirm-legacy-writers-quiesced", action="store_true")
    parser.add_argument("--unscoped-provider", help="Explicit tenant-funder provider for historical unscoped rows")
    parser.add_argument("--policy-template", default="default")
    parser.add_argument("--scoped-cap-override", action="store_true")
    parser.add_argument("--cap-scope-provider")
    parser.add_argument("--cap-scope-type")
    parser.add_argument("--cap-scope-id")
    args = parser.parse_args()
    if not 1 <= args.limit <= 100:
        parser.error("limit must be 1..100")
    if args.action not in {"recover", "deliver", "worker"} and not all(
        (args.subject, args.period, args.actor, args.reason)
    ):
        parser.error("subject, period, actor and reason are required for privileged recovery")
    if args.action in {"initialize", "cutover"} and (
        not args.environment or not args.policy_digest or args.cap is None
    ):
        parser.error("initialize/cutover requires environment, policy-digest and exact cap")
    if args.action == "cutover" and not args.confirm_legacy_writers_quiesced:
        parser.error("cutover requires explicit --confirm-legacy-writers-quiesced")
    scope_parts = (args.cap_scope_provider, args.cap_scope_type, args.cap_scope_id)
    if any(scope_parts) and not all(scope_parts):
        parser.error("cap-scope-provider, cap-scope-type and cap-scope-id must be supplied together")
    if args.action == "cutover" and args.scoped_cap_override and not all(scope_parts):
        parser.error("scoped cap cutover requires the exact cap-owning scope")
    if args.action in {"resume", "retire"} and args.run_id is None:
        parser.error("resume/retire requires run-id")
    try:
        asyncio.run(run(args))
    except RebuildPending as pending:
        print({"status": "checkpointed_closed", "resume_run_id": str(pending.run_id)})
        raise SystemExit(2) from pending


if __name__ == "__main__":
    main()
