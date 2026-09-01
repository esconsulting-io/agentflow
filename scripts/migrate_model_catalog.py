#!/usr/bin/env python3
"""Apply the dedicated migration lineage for the global model catalog store."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
from uuid import UUID

from alembic import command
from alembic.config import Config
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    load_dotenv(dotenv_path=PROJECT_ROOT / ".env")
    database_url = os.getenv("AGENTFLOW_CONTROL_DATABASE_URL", "").strip()
    if not database_url:
        print("AGENTFLOW_CONTROL_DATABASE_URL is required", file=sys.stderr)
        return 1
    installation_id = os.getenv("AGENTFLOW_INSTALLATION_ID", "").strip()
    if not installation_id:
        print("AGENTFLOW_INSTALLATION_ID is required", file=sys.stderr)
        return 1
    try:
        parsed_installation_id = UUID(installation_id)
    except ValueError:
        print("AGENTFLOW_INSTALLATION_ID must be a canonical UUID", file=sys.stderr)
        return 1
    if parsed_installation_id.int == 0 or str(parsed_installation_id) != installation_id:
        print("AGENTFLOW_INSTALLATION_ID must be a canonical non-nil UUID", file=sys.stderr)
        return 1
    config = Config()
    config.set_main_option("script_location", str(PROJECT_ROOT / "catalog_migrations"))
    config.attributes["database_url"] = database_url
    command.upgrade(config, "head")
    # Persisted snapshots may contain extension-contributed model facts. Load
    # configured extension registrations before validating or restoring them.
    from framework.extensions import load_configured_extensions
    from framework.extensions.shutdown import run_extension_shutdown_hooks
    from framework.llm.model_catalog import reconcile_persisted_provider_rate_cards
    from framework.llm.model_catalog_store import ensure_control_database_identity

    async def finalize_control_catalog() -> None:
        try:
            load_configured_extensions()
            await ensure_control_database_identity()
            await reconcile_persisted_provider_rate_cards()
        finally:
            await run_extension_shutdown_hooks(timeout_seconds=10.0)

    asyncio.run(finalize_control_catalog())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
