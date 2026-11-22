"""Update the pgvector extension to the server's default version and require 0.8.0 or newer.

Knowledge-base semantic search runs filtered HNSW probes on the shared ``kb_documents`` table with
``hnsw.iterative_scan = relaxed_order`` so a small KB still gets its full candidate pool. That setting exists from
pgvector 0.8.0. ``ALTER EXTENSION vector UPDATE`` moves the database to the newest version the server ships (a no-op
when it is already there); the upgrade then refuses, naming both versions, when the result is older than 0.8.0, which
means the PostgreSQL server itself must be upgraded to a release that ships pgvector 0.8.

``backward_compatible = True``: the previous release does not read any object this update changes. The downgrade
leaves the extension version in place; pgvector ships no downgrade scripts.

Revision ID: 0363_pgvector_iterative_index_scan
Revises: 0362_root_owned_knowledge_bases_tenant_wide
Create Date: 2026-11-22
"""

from alembic import op
import sqlalchemy as sa

revision = "0363_pgvector_iterative_index_scan"
down_revision = "0362_root_owned_knowledge_bases_tenant_wide"
branch_labels = None
depends_on = None
backward_compatible = True

_MIN_PGVECTOR_VERSION = (0, 8, 0)


def upgrade() -> None:
    op.execute("ALTER EXTENSION vector UPDATE")
    bind = op.get_bind()
    installed = bind.execute(sa.text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")).scalar_one()
    available = bind.execute(
        sa.text("SELECT default_version FROM pg_available_extensions WHERE name = 'vector'")
    ).scalar_one()
    if tuple(int(part) for part in installed.split(".")) < _MIN_PGVECTOR_VERSION:
        required = ".".join(str(part) for part in _MIN_PGVECTOR_VERSION)
        raise RuntimeError(
            f"pgvector {installed} is installed and the server's newest available version is {available}; "
            f"knowledge-base search needs {required} or newer. Upgrade the PostgreSQL server to a release that "
            "ships pgvector 0.8, then rerun the migration."
        )


def downgrade() -> None:
    pass
