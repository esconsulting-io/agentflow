"""Seed a tenant's world once per module and worker, then give every test its own tenant holding exactly that world.

Suites whose tests all read the same expensive world (knowledge bases built through the production ingestion path,
uploaded attachments) build it once into a template database instead of once per test. Each test then runs as its own
freshly named tenant on a ``CREATE DATABASE ... TEMPLATE`` copy, so its writes really commit and are dropped with it.

The seed ran as some tenant, and the production paths it exercised write that tenant's name into rows (usage and
budget accounting, a knowledge base's storage bucket). ``seeded_template`` records every column that holds the seed
tenant's name or storage bucket, and ``seeded_tenant`` rewrites exactly those columns to name the test's tenant.

State outside PostgreSQL (in-memory object stores, source files on disk, Redis budget projections, process caches,
mutable containers in the seed's result) is the suite's to copy or reset per test; ``FileSnapshot`` restores source
files a test rewrites.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, TypeVar

import sqlalchemy as sa

from agentflow_core.database.connection import _tenant_database_registry, get_async_session, tenant_context
from agentflow_core.storage.s3_service import get_tenant_s3_bucket_name
from tests.fixtures.session_database import _drop_database, prepared_template

SeedT = TypeVar("SeedT")

# Every user table column whose values can spell a tenant name: text and JSON, scalar or array.
_LABEL_COLUMNS = sa.text(
    "SELECT format('%I.%I', n.nspname, c.relname) AS table_name, a.attname AS column_name, "
    "format_type(a.atttypid, a.atttypmod) AS column_type "
    "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = '' "
    "AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%' "
    "AND a.atttypid = ANY (ARRAY['text', 'varchar', 'bpchar', 'json', 'jsonb', 'text[]', 'varchar[]']::regtype[]) "
    "ORDER BY 1, 2"
)


@dataclass(frozen=True)
class LabelledColumn:
    """A column some seeded row of which spells the seed tenant's name or storage bucket."""

    table: str
    column: str
    column_type: str


@dataclass(frozen=True)
class Seeded(Generic[SeedT]):
    """What a seed returned, the tenant it ran as, and the columns that name that tenant."""

    seed: SeedT
    seeded_as: str
    labelled: tuple[LabelledColumn, ...]


def _labels(tenant: str) -> tuple[str, str]:
    return tenant, get_tenant_s3_bucket_name(tenant)


async def _labelled_columns(tenant: str) -> tuple[LabelledColumn, ...]:
    """Find every column holding ``tenant``'s name or bucket, one row-level probe per table, then per column."""
    patterns = [f"%{label}%" for label in _labels(tenant)]
    async with get_async_session() as session:
        rows = (await session.execute(_LABEL_COLUMNS)).all()
        by_table: dict[str, list[tuple[str, str]]] = {}
        for row in rows:
            by_table.setdefault(row.table_name, []).append((row.column_name, row.column_type))
        labelled: list[LabelledColumn] = []
        for table, columns in by_table.items():
            if not await session.scalar(
                sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} AS t WHERE t::text LIKE ANY (:patterns))"),
                {"patterns": patterns},
            ):
                continue
            for column, column_type in columns:
                identifier = '"' + column.replace('"', '""') + '"'
                if await session.scalar(
                    sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {identifier}::text LIKE ANY (:patterns))"),
                    {"patterns": patterns},
                ):
                    labelled.append(LabelledColumn(table, identifier, column_type))
    return tuple(labelled)


async def relabel_tenant(seeded: Seeded[object], tenant: str) -> None:
    """Rewrite the seed tenant's name and bucket to ``tenant``'s in every column that held them.

    Triggers stay off for the rewrite (``session_replication_role = replica``): it corrects which tenant the seeded
    rows name, and is not an application write that audit or ``updated_at`` triggers should observe or refuse.
    """
    old_name, old_bucket = _labels(seeded.seeded_as)
    new_name, new_bucket = _labels(tenant)
    async with get_async_session() as session:
        await session.execute(sa.text("SET LOCAL session_replication_role = replica"))
        for labelled in seeded.labelled:
            value = f"replace(replace({labelled.column}::text, :old_bucket, :new_bucket), :old_name, :new_name)"
            await session.execute(
                sa.text(
                    f"UPDATE {labelled.table} SET {labelled.column} = ({value})::{labelled.column_type} "
                    f"WHERE {labelled.column}::text LIKE ANY (:patterns)"
                ),
                {
                    "old_bucket": old_bucket,
                    "new_bucket": new_bucket,
                    "old_name": old_name,
                    "new_name": new_name,
                    "patterns": [f"%{old_name}%", f"%{old_bucket}%"],
                },
            )
        await session.execute(sa.text("SET LOCAL session_replication_role = origin"))
        await session.commit()


@dataclass(frozen=True)
class SeededTemplate(Generic[SeedT]):
    """Copies the seeded database to a tenant name, and reports what was seeded (known once the first copy exists)."""

    clone: Callable[[str], Awaitable[None]]
    seeded: Callable[[], Seeded[SeedT]]


async def _detach(tenant: str) -> None:
    entry = _tenant_database_registry.detach_for_testing(tenant)
    if entry is not None:
        await entry.close()


@asynccontextmanager
async def seeded_template(seed: Callable[[str], Awaitable[SeedT]]) -> AsyncIterator[SeededTemplate[SeedT]]:
    """Yield a template holding what ``seed(tenant)`` committed; drop it when the block exits.

    ``seed`` runs once, lazily inside the first test that asks for a tenant, so it sees that test's provider and
    storage environment. It runs bound to the template's tenant name and must commit what it writes.
    """
    result: list[Seeded[SeedT]] = []

    async def prepare(template: str) -> None:
        try:
            async with tenant_context(template):
                value = await seed(template)
                result[:] = [Seeded(seed=value, seeded_as=template, labelled=await _labelled_columns(template))]
        finally:
            await _detach(template)

    async with prepared_template(prepare) as clone:
        yield SeededTemplate(clone=clone, seeded=lambda: result[0])


@asynccontextmanager
async def seeded_tenant(template: SeededTemplate[SeedT], tenant: str) -> AsyncIterator[SeedT]:
    """Bind ``tenant`` to its own copy of the seeded world, relabelled to name it; yield what the seed returned."""
    await template.clone(tenant)
    try:
        seeded = template.seeded()
        async with tenant_context(tenant):
            await relabel_tenant(seeded, tenant)
            yield seeded.seed
    finally:
        await _detach(tenant)
        await _drop_database(tenant)


class FileSnapshot:
    """The bytes of a seed's source files, written back after each test so a test's rewrite never reaches another."""

    def __init__(self, paths: Iterable[Path]) -> None:
        self._contents = {path: path.read_bytes() for path in paths}

    def restore(self) -> None:
        for path, content in self._contents.items():
            if not path.exists() or path.read_bytes() != content:
                path.write_bytes(content)


__all__ = [
    "FileSnapshot",
    "LabelledColumn",
    "Seeded",
    "SeededTemplate",
    "relabel_tenant",
    "seeded_template",
    "seeded_tenant",
]
