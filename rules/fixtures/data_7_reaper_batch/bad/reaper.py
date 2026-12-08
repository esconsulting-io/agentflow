from sqlalchemy import text

ALL_AT_ONCE = text("DELETE FROM journal WHERE created_at < now()")  # expect: DATA-7/reaper-batch

NO_SKIP = text("DELETE FROM j WHERE id IN (SELECT id FROM j WHERE t < :cutoff LIMIT 9)")  # expect: DATA-7/reaper-batch


def built(table: str) -> str:
    return f"DELETE FROM {table} WHERE expires_at <= statement_timestamp()"  # expect: DATA-7/reaper-batch
