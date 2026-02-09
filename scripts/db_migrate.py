#!/usr/bin/env python3
"""
Database migration script for AgentFlow deployments.

This script runs Alembic migrations during deployment to ensure the database
schema is up to date. It's designed to be run as part of the deployment process.
"""

import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(dotenv_path=project_root / ".env")

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def run_migrations():
    """Run database migrations using Alembic."""
    try:
        # Check if DATABASE_URL is set
        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            logger.warning("DATABASE_URL not set, skipping migrations")
            return True

        # Check if we should skip migrations
        if os.getenv("SKIP_MIGRATIONS") == "true":
            logger.info("SKIP_MIGRATIONS=true, skipping database migrations")
            return True

        logger.info("Starting database migrations...")

        # Get alembic.ini path
        alembic_ini_path = project_root / "alembic.ini"
        if not alembic_ini_path.exists():
            logger.error(f"alembic.ini not found at {alembic_ini_path}")
            return False

        # Create Alembic config
        alembic_cfg = Config(str(alembic_ini_path))

        # Override sqlalchemy.url with DATABASE_URL from environment
        alembic_cfg.set_main_option("sqlalchemy.url", database_url)

        # Run migrations
        logger.info("Running Alembic upgrade head...")
        command.upgrade(alembic_cfg, "head")

        logger.info("✅ Database migrations completed successfully")
        return True

    except Exception as e:
        logger.error(f"❌ Migration failed: {e}", exc_info=True)
        return False


def run_seeding() -> bool:
    """Seed required system agents/tools after migrations."""
    try:
        # Allow deployments to opt-out
        if os.getenv("SKIP_SEEDING") == "true":
            logger.info("SKIP_SEEDING=true, skipping system seeding")
            return True

        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            logger.warning("DATABASE_URL not set, skipping seeding")
            return True

        # Derive the tenant name from DATABASE_URL so the seed scripts
        # target the same database that Alembic just migrated.
        from urllib.parse import urlparse

        tenant_name = os.getenv("TENANT")
        if not tenant_name:
            parsed = urlparse(database_url)
            tenant_name = (parsed.path or "").lstrip("/") or None

        seed_env = os.environ.copy()
        if tenant_name:
            seed_env["TENANT"] = tenant_name

        logger.info(f"Seeding system agents (tenant: {tenant_name})...")
        subprocess.check_call(
            [sys.executable, "scripts/seed_system_agents.py"],
            cwd=str(project_root),
            env=seed_env,
        )

        logger.info(f"Seeding system tools (tenant: {tenant_name})...")
        subprocess.check_call(
            [sys.executable, "scripts/seed_system_tools.py"],
            cwd=str(project_root),
            env=seed_env,
        )

        logger.info("✅ System seeding completed successfully")
        return True

    except Exception as e:
        logger.error(f"❌ Seeding failed: {e}", exc_info=True)
        return False


async def verify_database():
    """Verify database connection and schema."""
    try:
        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            logger.info("DATABASE_URL not set, skipping verification")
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


def main():
    """Main migration runner."""
    logger.info("=" * 60)
    logger.info("AgentFlow Database Migration")
    logger.info("=" * 60)

    # Run migrations (synchronous - Alembic handles async internally)
    migration_success = run_migrations()
    if not migration_success:
        logger.error("Migration failed, exiting with error code 1")
        return 1

    seeding_success = run_seeding()
    if not seeding_success:
        logger.error("Seeding failed, exiting with error code 1")
        return 1

    # Verify database (async)
    async def verify():
        return await verify_database()

    verification_success = asyncio.run(verify())
    if not verification_success:
        logger.error("Database verification failed, exiting with error code 1")
        return 1

    logger.info("=" * 60)
    logger.info("✅ All migrations and verifications completed successfully")
    logger.info("=" * 60)
    return 0


if __name__ == "__main__":
    exit_code = main()
    sys.exit(exit_code)
