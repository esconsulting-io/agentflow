"""Expand: request snapshots reference per-message pieces through a manifest; blobs record their last reference.

``llm_request_snapshots`` stored each call's whole message array and whole provider request as one content-addressed
blob apiece, so every tool-loop iteration rewrote the growing history twice. New rows store one blob per message and
per provider request element and reference them through:

- ``blob_hashes bytea[]``: every piece the row references, GIN-indexed so the orphan sweep can prove a blob is
  unreferenced with an index probe;
- ``request_manifest jsonb``: the ordered structure, as indexes into ``blob_hashes``.

Both are NULL on rows that store whole blobs; the previous release keeps writing those during a rolling deploy and
they stay readable until retention removes them. ``messages_hash`` references a blob only on those rows, so its new
index is partial on ``request_manifest IS NULL``: the previously unindexed orphan-sweep probe becomes an index probe,
and the index empties as old rows age out.

``llm_request_blobs.last_referenced_at`` is refreshed by writers that reuse a stale blob; the orphan sweep only
considers blobs unreferenced for longer than the retention window, which keeps a blob being reused, or awaiting the
snapshot row that references it, out of the sweep. Existing rows take the upgrade time, a metadata-only default.

Revision ID: 0507_request_snapshot_manifests
Revises: 0506_bind_mcp_llm_secrets
Create Date: 2026-12-11
"""

from __future__ import annotations

from alembic import op

from migrations.irreversible import IrreversibleMigration
from migrations.online_index_v1 import create_index_concurrently

revision = "0507_request_snapshot_manifests"
down_revision = "0506_bind_mcp_llm_secrets"
branch_labels = None
depends_on = None
backward_compatible = True

_INDEXES = (
    (
        "llm_request_blobs_last_referenced_idx",
        "CREATE INDEX CONCURRENTLY llm_request_blobs_last_referenced_idx ON llm_request_blobs (last_referenced_at)",
    ),
    (
        "llm_request_snapshots_whole_messages_hash_idx",
        "CREATE INDEX CONCURRENTLY llm_request_snapshots_whole_messages_hash_idx "
        "ON llm_request_snapshots (messages_hash) WHERE request_manifest IS NULL",
    ),
    (
        "llm_request_snapshots_blob_hashes_idx",
        "CREATE INDEX CONCURRENTLY llm_request_snapshots_blob_hashes_idx "
        "ON llm_request_snapshots USING gin (blob_hashes) WHERE blob_hashes IS NOT NULL",
    ),
)


def upgrade() -> None:
    op.execute(
        "ALTER TABLE llm_request_blobs ADD COLUMN IF NOT EXISTS last_referenced_at timestamptz NOT NULL DEFAULT now()"
    )
    op.execute("ALTER TABLE llm_request_snapshots ADD COLUMN IF NOT EXISTS blob_hashes bytea[]")
    op.execute("ALTER TABLE llm_request_snapshots ADD COLUMN IF NOT EXISTS request_manifest jsonb")
    op.execute("ALTER TABLE llm_request_snapshots DROP CONSTRAINT IF EXISTS llm_request_snapshots_manifest_check")
    # Added NOT VALID so this transaction holds its exclusive lock without scanning; validated below outside it.
    op.execute(
        "ALTER TABLE llm_request_snapshots ADD CONSTRAINT llm_request_snapshots_manifest_check "
        "CHECK ((blob_hashes IS NULL) = (request_manifest IS NULL)) NOT VALID"
    )
    for name, ddl in _INDEXES:
        create_index_concurrently(name, ddl)
    with op.get_context().autocommit_block():
        # SHARE UPDATE EXCLUSIVE: the scan does not block writers.
        op.execute("ALTER TABLE llm_request_snapshots VALIDATE CONSTRAINT llm_request_snapshots_manifest_check")


def downgrade() -> None:
    raise IrreversibleMigration(
        "manifest snapshots store their messages and provider request only as pieces referenced by these columns; "
        "the previous release runs against this schema, so roll back application code without downgrading"
    )
