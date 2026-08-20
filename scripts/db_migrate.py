#!/usr/bin/env python3
"""
Deploy-safe database migration script for AgentFlow deployments.

This script runs Alembic migrations during deployment to ensure the database
schema is up to date, then syncs deterministic code-defined catalog data for
that tenant. Source-backed system KB indexing is deliberately excluded from this
path; run scripts/reindex_system_kbs.py as a separate operational job.
"""

import argparse
import asyncio
import logging
import os
from pathlib import Path
import subprocess
import sys

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(dotenv_path=project_root / ".env")

from framework.database.connection import close_database  # noqa: E402
from framework.extensions.migrations import run_migration_plan  # noqa: E402

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def _allow_missing_database_url() -> bool:
    """Return true only for explicit health/docs-only bootstraps."""
    return os.getenv("AGENTFLOW_ALLOW_NO_DATABASE", "").lower() in {"1", "true", "yes", "on"}


def _database_url_or_fail(stage: str) -> str | None:
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        return database_url
    if _allow_missing_database_url():
        logger.warning("DATABASE_URL not set, skipping %s because AGENTFLOW_ALLOW_NO_DATABASE=true", stage)
        return None
    logger.error(
        "DATABASE_URL is required for %s. Set AGENTFLOW_ALLOW_NO_DATABASE=true only for health/docs-only mode.", stage
    )
    raise RuntimeError("DATABASE_URL is required")


def run_migrations() -> bool:
    """Run the core-first migration plan for the configured composition."""
    try:
        database_url = _database_url_or_fail("migrations")
        if not database_url:
            return True

        # Check if we should skip migrations
        if os.getenv("SKIP_MIGRATIONS") == "true":
            logger.info("SKIP_MIGRATIONS=true, skipping database migrations")
            return True

        logger.info("Starting database migrations...")

        plan = run_migration_plan(database_url=database_url)

        logger.info(
            "✅ Database migrations completed successfully: %s",
            ", ".join(target.target_id for target in plan.targets),
        )
        return True

    except Exception as e:
        logger.error(f"❌ Migration failed: {e}", exc_info=True)
        return False


async def backfill_budget_usage() -> bool:
    """Attribute legacy usage before the new release starts serving.

    Migration 0195 leaves any database that already has usage in
    ``capture_ready``. Canonical admission is fail-closed until activation
    finishes, so if the whole backlog is left to the post-deploy scheduled job
    every provider call is refused for as long as that takes. Doing the bulk
    here costs deploy time instead of downtime: the previous release is still
    serving, and this step stops short of the writer-fenced cutover so it
    cannot reject that release's own usage writes.

    Never fails the deploy. If the deadline is reached the scheduled job
    finishes the remainder; blocking a release forever is the worse outcome.
    """

    if os.getenv("SKIP_BUDGET_BACKFILL") == "true":
        logger.info("SKIP_BUDGET_BACKFILL=true, skipping pre-serve budget attribution")
        return True

    # ``run_migrations`` already resolved and enforced the URL to get here, so
    # this step never re-raises for a missing one -- it has nothing to attribute
    # in a health/docs-only bootstrap and must not fail the run.
    if not os.getenv("DATABASE_URL"):
        logger.info("DATABASE_URL not set, skipping pre-serve budget attribution")
        return True

    try:
        deadline_seconds = float(os.getenv("AGENTFLOW_BUDGET_BACKFILL_DEADLINE_SECONDS", "1200"))
    except ValueError:
        logger.error("AGENTFLOW_BUDGET_BACKFILL_DEADLINE_SECONDS must be a number")
        return True

    try:
        from framework.budget.activation import drive_legacy_budget_backfill
        from framework.database.connection import get_database

        database = await get_database()

        def report(rows: int, elapsed: float) -> None:
            logger.info("Budget attribution in progress: %s rows in %.0fs", f"{rows:,}", elapsed)

        progress = await drive_legacy_budget_backfill(
            database.async_session_factory,
            deadline_seconds=deadline_seconds,
            on_progress=report,
        )
    except Exception as e:
        # The scheduled job advances the same state machine every minute, so a
        # failure here costs a slower activation, not a broken one. Blocking the
        # release would be the worse outcome.
        # Worth an error even though the deploy continues: it means the new
        # release starts with a fail-closed admission window.
        logger.error(f"❌ Budget usage backfill did not run: {e}; the scheduled job will complete it", exc_info=True)
        return True

    if progress.outcome == "deadline":
        logger.warning(
            "Budget attribution hit its %.0fs deadline after %s rows (state %s). "
            "The scheduled job will finish it, and provider calls stay refused until it does.",
            deadline_seconds,
            f"{progress.rows_backfilled:,}",
            progress.state,
        )
    elif progress.outcome == "leased":
        logger.info(
            "Budget attribution is already being advanced elsewhere (%s rows here, state %s)",
            f"{progress.rows_backfilled:,}",
            progress.state,
        )
    else:
        logger.info(
            "✅ Budget attribution complete: %s rows in %.0fs (state %s)",
            f"{progress.rows_backfilled:,}",
            progress.elapsed_seconds,
            progress.state,
        )
    return True


def run_code_sync() -> bool:
    """Sync code-defined catalog data after migrations without external KB effects."""
    try:
        # Allow deployments to opt out.
        if os.getenv("SKIP_SEEDING") == "true" or os.getenv("SKIP_CODE_SYNC") == "true":
            logger.info("Skipping post-migration code sync (SKIP_SEEDING/SKIP_CODE_SYNC=true)")
            return True

        database_url = _database_url_or_fail("post-migration code sync")
        if not database_url:
            return True

        # Derive tenant from DATABASE_URL so sync targets the DB just migrated.
        from urllib.parse import urlparse

        tenant_name = os.getenv("TENANT")
        if not tenant_name:
            parsed = urlparse(database_url)
            tenant_name = (parsed.path or "").lstrip("/") or None

        seed_env = os.environ.copy()
        if tenant_name:
            seed_env["TENANT"] = tenant_name

        logger.info(f"Syncing deploy-safe system catalog (tenant: {tenant_name})...")
        subprocess.check_call(
            [sys.executable, "scripts/sync_system_catalog.py"],
            cwd=str(project_root),
            env=seed_env,
        )

        logger.info("✅ Deploy-safe system catalog sync completed successfully")
        return True

    except Exception as e:
        logger.error(f"❌ Post-migration catalog sync failed: {e}", exc_info=True)
        return False


async def verify_database():
    """Verify database connection and schema."""
    try:
        database_url = _database_url_or_fail("database verification")
        if not database_url:
            return True

        # Skip verification if disabled
        if os.getenv("VERIFY_DATABASE") == "false":
            logger.info("VERIFY_DATABASE=false, skipping database verification")
            return True

        logger.info("Verifying database connection...")

        from framework.database.connection import health_check_database

        # Check database health
        is_healthy = await health_check_database()
        if is_healthy:
            logger.info("✅ Database is healthy and accessible")
            return True
        else:
            logger.error("❌ Database health check failed")
            return False

    except Exception as e:
        logger.error(f"❌ Database verification failed: {e}", exc_info=True)
        return False


def main(*, migrations_only: bool = False) -> int:
    """Main migration runner."""
    logger.info("=" * 60)
    logger.info("AgentFlow Database Migration")
    logger.info("=" * 60)

    # Run migrations (synchronous - Alembic handles async internally)
    migration_success = run_migrations()
    if not migration_success:
        logger.error("Migration failed, exiting with error code 1")
        return 1

    # Keep every async database stage on one event loop. ``get_database()``
    # caches tenant engines, so separate ``asyncio.run()`` calls would bind the
    # cached asyncpg connections to a loop that closes before verification.
    with asyncio.Runner() as runner:
        try:
            # Before the catalog sync, and before this release serves traffic: an
            # unattributed backlog means fail-closed admission once the app starts.
            runner.run(backfill_budget_usage())

            if migrations_only:
                logger.info("Migration-only mode completed successfully")
                return 0

            sync_success = run_code_sync()
            if not sync_success:
                logger.error("Post-migration code sync failed, exiting with error code 1")
                return 1

            verification_success = runner.run(verify_database())
            if not verification_success:
                logger.error("Database verification failed, exiting with error code 1")
                return 1
        finally:
            runner.run(close_database())

    logger.info("=" * 60)
    logger.info("✅ All migrations and verifications completed successfully")
    logger.info("=" * 60)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migrate one AgentFlow tenant database")
    parser.add_argument(
        "--migrations-only",
        action="store_true",
        help="upgrade all configured lineages without catalog sync or readiness verification",
    )
    args = parser.parse_args()
    exit_code = main(migrations_only=args.migrations_only)
    sys.exit(exit_code)
