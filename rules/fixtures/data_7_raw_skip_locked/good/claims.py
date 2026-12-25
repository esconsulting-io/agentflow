"""A docstring may mention FOR UPDATE SKIP LOCKED."""

import sqlalchemy as sa

from agentflow_core.database.queue_claim import skip_locked_claim, skip_locked_select

CLAIM = skip_locked_claim("SELECT id FROM jobs ORDER BY due LIMIT :limit FOR UPDATE SKIP LOCKED")
ONE = skip_locked_claim("SELECT id FROM jobs WHERE id = :id FOR UPDATE SKIP LOCKED", by_key=True)


def claim(model, table: str):
    query = skip_locked_claim(f"SELECT id FROM {table} ORDER BY due LIMIT 1 FOR UPDATE SKIP LOCKED")
    stmt = skip_locked_select(sa.select(model).order_by(model.due).limit(5))
    locked = sa.select(model).with_for_update(skip_locked=False)
    return query, stmt, locked
