import sqlalchemy as sa

PARKED = sa.text("SELECT id FROM persistence_outbox WHERE last_error LIKE 'retry_exhausted:%'")  # expect: DATA-7/outbox-overload
RELEASE = sa.text("DELETE FROM persistence_outbox WHERE id = :id AND last_error = :claim_token")  # expect: DATA-7/outbox-overload


def operator_retried(row) -> bool:
    return row["last_error"].startswith("operator_retry:")  # expect: DATA-7/outbox-overload


class PersistenceOutbox:
    usage_event_key: str | None = None  # expect: DATA-7/outbox-overload
