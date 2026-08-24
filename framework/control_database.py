"""Shared engine and installation fence for AgentFlow control-plane persistence."""

from __future__ import annotations

import os
from uuid import UUID

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID, insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from config import settings as config_settings
from framework.database.base import (
    DB_MAX_OVERFLOW_DEFAULT,
    DB_POOL_SIZE_DEFAULT,
    asyncpg_pgbouncer_connect_args,
    db_pgbouncer_mode_enabled,
    with_pgbouncer_dialect_args,
)


def _pool_setting(name: str, default: int, *, minimum: int) -> int:
    """Read one pool dimension, failing fast rather than silently clamping."""
    value = int(os.getenv(name, str(default)))
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


# The control database is on the request path: every priced dispatch resolves
# its rate card through it. Its pool therefore matches the tenant pool defaults
# rather than the two connections that used to serialize all LLM traffic above
# concurrency 2. These are read here rather than in ``config.settings`` because
# importing ``framework.database`` from settings closes an import cycle -- the
# package pulls in ``connection`` and ``postgresql``, both of which import
# settings back.
CONTROL_DATABASE_POOL_SIZE = _pool_setting("AGENTFLOW_CONTROL_DATABASE_POOL_SIZE", DB_POOL_SIZE_DEFAULT, minimum=1)
CONTROL_DATABASE_MAX_OVERFLOW = _pool_setting(
    "AGENTFLOW_CONTROL_DATABASE_MAX_OVERFLOW", DB_MAX_OVERFLOW_DEFAULT, minimum=0
)
CONTROL_DATABASE_POOL_TIMEOUT = _pool_setting("AGENTFLOW_CONTROL_DATABASE_POOL_TIMEOUT", 30, minimum=1)


class ControlDatabaseError(RuntimeError):
    """The installation control database could not be used safely."""


_metadata = MetaData()
_installation = Table(
    "agentflow_installation",
    _metadata,
    Column("singleton_id", Integer, primary_key=True),
    Column("installation_id", PG_UUID(as_uuid=False), nullable=False),
    Column("claimed_at", DateTime(timezone=True), nullable=False),
)
_catalog_schema_version = Table(
    "model_catalog_alembic_version",
    _metadata,
    Column("version_num", String(), primary_key=True),
)

CONTROL_DATABASE_SCHEMA_HEAD = "catalog_0004_provider_rate_cards"

_engine: AsyncEngine | None = None
_engine_url: str | None = None
_validated_identity: tuple[str, str] | None = None


def control_database_configured() -> bool:
    return bool(config_settings.AGENTFLOW_CONTROL_DATABASE_URL)


def configured_installation_id() -> str:
    installation_id = config_settings.AGENTFLOW_INSTALLATION_ID
    if not installation_id:
        raise ControlDatabaseError(
            "AGENTFLOW_INSTALLATION_ID is required when AGENTFLOW_CONTROL_DATABASE_URL is configured"
        )
    try:
        parsed = UUID(installation_id)
    except ValueError as exc:
        raise ControlDatabaseError("AGENTFLOW_INSTALLATION_ID must be a canonical UUID") from exc
    if parsed.int == 0 or str(parsed) != installation_id:
        raise ControlDatabaseError("AGENTFLOW_INSTALLATION_ID must be a canonical non-nil UUID")
    return installation_id


def _async_database_url() -> str:
    raw_url = config_settings.AGENTFLOW_CONTROL_DATABASE_URL
    if not raw_url:
        raise RuntimeError("AGENTFLOW_CONTROL_DATABASE_URL is not configured")
    parsed = make_url(raw_url)
    if parsed.drivername in {"postgresql", "postgres", "postgresql+psycopg", "postgresql+psycopg2"}:
        parsed = parsed.set(drivername="postgresql+asyncpg")
    if parsed.drivername != "postgresql+asyncpg":
        raise ValueError("AGENTFLOW_CONTROL_DATABASE_URL must use a PostgreSQL driver")
    return parsed.render_as_string(hide_password=False)


def control_database_engine() -> AsyncEngine:
    global _engine, _engine_url, _validated_identity
    pgbouncer_mode = db_pgbouncer_mode_enabled()
    database_url = with_pgbouncer_dialect_args(_async_database_url(), enabled=pgbouncer_mode)
    if _engine is None or _engine_url != database_url:
        _engine = create_async_engine(
            database_url,
            pool_size=CONTROL_DATABASE_POOL_SIZE,
            max_overflow=CONTROL_DATABASE_MAX_OVERFLOW,
            # Pricing lookups are on the request path, so a pre-ping round trip
            # would be paid per checkout. Recycling below any sane server-side
            # idle timeout retires stale connections without that cost, exactly
            # as the tenant engines do.
            pool_recycle=3600,
            # Exhaustion must surface as a fast, classified failure instead of
            # an unbounded queue behind a request the user is waiting on.
            pool_timeout=CONTROL_DATABASE_POOL_TIMEOUT,
            connect_args=asyncpg_pgbouncer_connect_args(pgbouncer_mode),
        )
        _engine_url = database_url
        _validated_identity = None
    return _engine


async def ensure_control_database_identity() -> None:
    """Atomically claim an empty control database or require its exact owner."""
    global _validated_identity
    if not control_database_configured():
        return
    database_url = _async_database_url()
    installation_id = configured_installation_id()
    identity = (database_url, installation_id)
    if _validated_identity == identity:
        return
    try:
        async with control_database_engine().begin() as connection:
            await connection.execute(
                insert(_installation)
                .values(singleton_id=1, installation_id=installation_id)
                .on_conflict_do_nothing(index_elements=[_installation.c.singleton_id])
            )
            stored_installation_id = await connection.scalar(
                select(_installation.c.installation_id).where(_installation.c.singleton_id == 1)
            )
            if str(stored_installation_id) != installation_id:
                raise ControlDatabaseError(
                    "Control database belongs to AgentFlow installation "
                    f"{str(stored_installation_id)!r}, not configured installation {installation_id!r}"
                )
    except ControlDatabaseError:
        raise
    except (ImportError, OSError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise ControlDatabaseError(f"Configured control database identity could not be validated: {exc}") from exc
    _validated_identity = identity


async def health_check_control_database() -> bool:
    """Return whether the accounting authority is reachable for paid execution."""
    if not control_database_configured():
        return True
    try:
        await ensure_control_database_identity()
        async with control_database_engine().connect() as connection:
            stored_installation_id = await connection.scalar(
                select(_installation.c.installation_id).where(_installation.c.singleton_id == 1)
            )
            applied_heads = {
                str(version)
                for version in (await connection.execute(select(_catalog_schema_version.c.version_num))).scalars().all()
            }
            return str(stored_installation_id) == configured_installation_id() and applied_heads == {
                CONTROL_DATABASE_SCHEMA_HEAD
            }
    except (ControlDatabaseError, ImportError, OSError, SQLAlchemyError, RuntimeError, ValueError):
        return False


async def close_control_database() -> None:
    """Dispose the shared installation control engine."""
    global _engine, _engine_url, _validated_identity
    engine = _engine
    _engine = None
    _engine_url = None
    _validated_identity = None
    if engine is not None:
        await engine.dispose()
