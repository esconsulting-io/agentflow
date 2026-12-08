from sqlalchemy import text

BATCHED = text(
    "WITH expired AS (SELECT id FROM journal WHERE created_at < now() - (:days * interval '1 day') "
    "LIMIT :limit FOR UPDATE SKIP LOCKED) DELETE FROM journal j USING expired e WHERE j.id = e.id"
)

# Deleting one row by key is not a retention sweep.
ONE_ROW = text("DELETE FROM journal WHERE id = :id")
