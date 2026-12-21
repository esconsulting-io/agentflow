"""Batched, resumable data rewrites for revisions (rulebook MIG-5/hot-table).

Revisions import this module, so it is append-only: a behaviour change ships as ``backfill_v2``.

A single ``UPDATE``/``DELETE`` over a hot table holds row locks and builds WAL in proportion to the table, inside the
revision's transaction, so the deploy waits on it and a failure rolls all of it back. :func:`run_batched` instead walks
the table in key order and commits each batch on its own inside an autocommit block:

- **Keyset pagination.** ``statement`` selects at most ``:batch_size`` keys greater than ``:after`` in key order,
  rewrites those rows and ``RETURNING`` their keys. The largest returned key becomes the next ``:after``. A batch
  that returns fewer than ``:batch_size`` keys ends the run.
- **Resumable.** The statement's own predicate must exclude rows it already rewrote (``WHERE new_col IS NULL``,
  ``WHERE status = 'legacy'``), so a rerun after a crash or a timeout redoes nothing and continues where the
  committed batches stopped.
- **Short locks.** Each batch is its own transaction; the operator's ``lock_timeout``/``statement_timeout`` from
  ``migrations/env.py`` apply per batch, never to the whole rewrite.
- **Progress.** Every ``log_every`` batches, and at the end, the helper logs the rows rewritten so far and the last key.

Put DDL and the backfill in separate revisions: the DDL revision commits quickly (add the nullable column, the new
table, the index ``CONCURRENTLY``), and the backfill revision that follows calls :func:`run_batched`. The statement
string is passed straight to :func:`run_batched` so rule ``MIG-5/hot-table`` (``rules/mig_migration_lint.py``) can
see it is batched::

    from migrations import backfill_v1

    def upgrade() -> None:
        backfill_v1.run_batched(
            "0460_conversation_parts_kind",
            "WITH batch AS ("
            " SELECT id FROM conversation_parts WHERE id > :after AND kind IS NULL ORDER BY id LIMIT :batch_size"
            ") UPDATE conversation_parts p SET kind = 'message' FROM batch WHERE p.id = batch.id RETURNING p.id",
            start_after="",
        )
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from alembic import op
import sqlalchemy as sa

logger = logging.getLogger("alembic.runtime.migration")

_NAME = re.compile(r"^[a-z0-9_]{1,80}$")
_REQUIRED = (
    (re.compile(r":after\b"), ":after"),
    (re.compile(r"\bLIMIT\s+:batch_size\b", re.IGNORECASE), "LIMIT :batch_size"),
    (re.compile(r"\bRETURNING\b", re.IGNORECASE), "RETURNING <key>"),
)
DEFAULT_BATCH_SIZE = 1000
MAX_BATCH_SIZE = 10_000


def check_statement(statement: str) -> None:
    """Raise ``ValueError`` unless ``statement`` is a keyset batch: ``:after``, ``LIMIT :batch_size``, ``RETURNING``."""
    missing = [label for pattern, label in _REQUIRED if not pattern.search(statement)]
    if missing:
        raise ValueError(f"backfill statement must contain {', '.join(missing)}")


def run_batched(
    name: str,
    statement: str,
    *,
    start_after: Any,
    params: dict[str, Any] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int | None = None,
    pause_seconds: float = 0.0,
    log_every: int = 50,
) -> int:
    """Run ``statement`` batch by batch, each committed on its own, and return the rows it rewrote.

    ``start_after`` is a key lower than every real key (``""`` for text ids, ``0`` for integers, the nil UUID).
    ``max_batches`` stops early (the next run resumes); ``pause_seconds`` sleeps between batches to spare replicas.
    """
    if not _NAME.fullmatch(name):
        raise ValueError(f"backfill name {name!r} must be a lowercase identifier")
    check_statement(statement)
    if not 0 < batch_size <= MAX_BATCH_SIZE:
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}, got {batch_size}")
    if max_batches is not None and max_batches <= 0:
        raise ValueError("max_batches must be positive")
    if pause_seconds < 0 or log_every <= 0:
        raise ValueError("pause_seconds must be >= 0 and log_every positive")
    if "after" in (params or {}) or "batch_size" in (params or {}):
        raise ValueError("params must not set :after or :batch_size; the helper owns them")

    context = op.get_context()
    if context.as_sql:
        raise RuntimeError(f"backfill {name} rewrites data in batches and cannot run in offline (--sql) mode")

    compiled = sa.text(statement)
    after = start_after
    total = 0
    batches = 0
    started = time.monotonic()
    with context.autocommit_block():
        connection = op.get_bind()
        while max_batches is None or batches < max_batches:
            keys = connection.execute(compiled, {**(params or {}), "after": after, "batch_size": batch_size}).scalars()
            returned = list(keys)
            batches += 1
            total += len(returned)
            if returned:
                after = max(returned)
            if batches % log_every == 0:
                logger.info(f"backfill {name}: {total} row(s) in {batches} batch(es), last key {after!r}")
            if len(returned) < batch_size:
                break
            if pause_seconds:
                time.sleep(pause_seconds)
    logger.info(
        f"backfill {name}: done, {total} row(s) in {batches} batch(es), last key {after!r}, "
        f"{time.monotonic() - started:.1f}s"
    )
    return total
