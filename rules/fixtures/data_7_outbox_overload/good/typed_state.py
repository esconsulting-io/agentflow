import sqlalchemy as sa

PARKED = sa.text("SELECT id, last_error FROM persistence_outbox WHERE state = 'retry_exhausted'")
FAIL = sa.text("UPDATE persistence_outbox SET last_error = :error, state = 'pending' WHERE id = :id")
RELEASE = sa.text("DELETE FROM persistence_outbox WHERE id = :id AND claim_token = :claim_token")


class PersistenceOutboxLlmUsage:
    usage_event_key: str | None = None
