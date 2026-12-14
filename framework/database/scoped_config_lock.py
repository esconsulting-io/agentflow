"""Serialize mutations of one scoped configuration override."""

import json
from typing import Any

import sqlalchemy as sa


async def lock_scoped_config(session: Any, provider: str, scope_type: str, scope_id: str) -> None:
    # The transaction lock also serializes absent-row creates with PATCH/DELETE.
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": json.dumps(["scoped_config", provider, scope_type, scope_id])},
    )
