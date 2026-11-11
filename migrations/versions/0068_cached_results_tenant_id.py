"""Add cached_results.tenant_id for cross-tenant isolation.

``cached_results`` is a single Postgres table shared across all tenants that
caches full tool-result payloads (CRM records, email/Slack threads, calendar
events) so only compact summaries live in the LLM conversation history.
Before this column the only isolation was ``conversation_id`` uniqueness plus
a 48-bit ``cr_<uuid12>`` id — no tenant predicate guarded reads. A cache_id
leaked or guessed across a tenant boundary would resolve another tenant's
sensitive payload (audit finding H14).

``tenant_id`` is written from the request-scoped tenant context at ``store()``
time and added to every read/clear predicate so a cache_id stored under one
tenant can never resolve under another. Expired-row cleanup remains a
tenant-agnostic TTL sweep so it can reap legacy NULL-tenant rows.

Additive only: the column is nullable and rows are short-lived (TTL-bucketed
by ``register_cached_tool``). No backfill — pre-existing rows carry NULL
tenant, never match a concrete tenant predicate, and expire on their own TTL.
"""

from alembic import op
import sqlalchemy as sa

revision = "0068_cached_results_tenant_id"
down_revision = "0067_mention_types"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "cached_results",
        sa.Column("tenant_id", sa.String(length=255), nullable=True),
    )
    op.create_index(
        "idx_cached_results_tenant_conversation",
        "cached_results",
        ["tenant_id", "conversation_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_cached_results_tenant_conversation", table_name="cached_results")
    op.drop_column("cached_results", "tenant_id")
