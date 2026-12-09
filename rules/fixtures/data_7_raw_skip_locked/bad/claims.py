import sqlalchemy as sa

CLAIM = sa.text("SELECT id FROM jobs ORDER BY due LIMIT 10 FOR UPDATE SKIP LOCKED")  # expect: DATA-7/raw-skip-locked


def claim(model, table: str):
    query = f"SELECT id FROM {table} ORDER BY due LIMIT 1 FOR UPDATE SKIP LOCKED"  # expect: DATA-7/raw-skip-locked
    stmt = sa.select(model).order_by(model.due).limit(5).with_for_update(skip_locked=True)  # expect: DATA-7/raw-skip-locked
    return query, stmt
