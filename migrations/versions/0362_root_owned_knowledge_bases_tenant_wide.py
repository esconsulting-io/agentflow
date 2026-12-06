"""Knowledge bases owned by a directory root scope become ownerless (tenant-wide).

Knowledge bases follow the catalog owner-scope rule: a definition created with no selection or at the directory root
is ownerless and tenant-wide, and only scopes below the root own definitions. Before this rule a KB created at the root
was owned by the root scope. This migration clears that owner, so every caller that read the KB before still reads it
(each root-owned KB was readable from every path under its root) and it is also reachable with no scope selected. Its
scope bindings are unchanged.

Root scopes are those whose ``owner_scope_type`` is a directory root level: ``product`` (the root level of the
standalone scope directory) or ``tenant``. An installation that runs the empty default directory has no owned KBs, so
this migration changes no rows there.

A KB is now bound to the scope it was created in when its row is inserted, rather than to its owner when its creation
job finishes. Unpublished owned KBs (inactive with a non-empty index state) are bound to their owner first, so a
creation in flight across the upgrade keeps the binding it would have received.

The ``knowledge_bases_owner_immutable`` trigger is disabled for this one update. Ownerless KB names are unique
(``uq_knowledge_bases_legacy_name``), so the upgrade refuses, naming the KB ids, when a root-owned KB shares a name
with an ownerless KB or with another root-owned KB; rename one of them and rerun.

``backward_compatible = False``: the previous release reads an ownerless KB only with no scope selected, so it would
hide these KBs from callers in a selected scope. The downgrade leaves the rows ownerless because which rows were
root-owned is not recorded; restoring root ownership needs the pre-upgrade snapshot.

Revision ID: 0362_root_owned_knowledge_bases_tenant_wide
Revises: 0361_guardrail_settlement_into_evaluations
Create Date: 2026-11-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0362_root_owned_knowledge_bases_tenant_wide"
down_revision = "0361_guardrail_settlement_into_evaluations"
branch_labels = None
depends_on = None
backward_compatible = False

_ROOT_OWNER = "owner_provider IS NOT NULL AND owner_scope_type IN ('product', 'tenant')"


def upgrade() -> None:
    connection = op.get_bind()
    collisions = connection.execute(
        sa.text(
            "SELECT name, array_agg(id::text ORDER BY id) AS kb_ids FROM knowledge_bases "
            f"WHERE owner_provider IS NULL OR ({_ROOT_OWNER}) "
            f"GROUP BY name HAVING count(*) > 1 AND bool_or({_ROOT_OWNER})"
        )
    ).all()
    if collisions:
        detail = "; ".join(", ".join(row.kb_ids) for row in collisions)
        raise RuntimeError(f"Root-owned knowledge bases share a name with tenant-wide ones; rename one of: {detail}")
    op.execute(
        "INSERT INTO scoped_resource_bindings "
        "(provider, scope_type, scope_id, resource_type, resource_id, binding_action) "
        "SELECT owner_provider, owner_scope_type, owner_scope_id, 'knowledge_base', id::text, 'add' "
        "FROM knowledge_bases "
        "WHERE owner_provider IS NOT NULL AND is_active = false AND source_index_empty = false "
        "ON CONFLICT (provider, scope_type, scope_id, resource_type, resource_id) DO NOTHING"
    )
    op.execute("ALTER TABLE knowledge_bases DISABLE TRIGGER knowledge_bases_owner_immutable")
    op.execute(
        "UPDATE knowledge_bases SET owner_provider = NULL, owner_scope_type = NULL, owner_scope_id = NULL "
        f"WHERE {_ROOT_OWNER}"
    )
    op.execute("ALTER TABLE knowledge_bases ENABLE TRIGGER knowledge_bases_owner_immutable")


def downgrade() -> None:
    """Root ownership is not recorded, so the rows stay tenant-wide."""
