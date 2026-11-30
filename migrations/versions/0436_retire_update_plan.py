"""Replace saved requirements and selections of the retired ``update_plan`` tool with the artifact editor tools.

A plan is edited like any other authored artifact: ``read_artifact`` returns its content hash and
``update_artifact`` applies a conditional patch. ``update_plan`` no longer exists in code.

* ``skills.required_tools``: for tenant-authored, system and inactive rows, ``update_plan`` is replaced by
  ``read_artifact`` and ``update_artifact``, each added only when the skill does not already require it. Tenant
  convergence raises ``RequiredToolError`` for a selected skill whose requirement names a missing tool, which fails
  the whole tenant's bootstrap. Authored content, other requirements and selections remain unchanged, and a changed
  row's ``revision`` advances so open editors holding the earlier revision must reload. A skill whose rewritten list
  would exceed the per-skill requirement limit stops the upgrade and is named, because dropping an authored
  requirement to fit is not this revision's decision.
* ``agent_tools``: every active explicit (``assignment_source = 'user'``) ``update_plan`` selection is carried to
  the system ``read_artifact`` and ``update_artifact`` tools as an active explicit selection with empty config. An
  existing assignment of either tool, active or not, is an explicit decision and is kept. The ``update_plan`` rows
  are left to the boot sync, which archives the retired tool and removes its requirement-managed grants; the
  requirement sync grants the editor tools to agents whose planning tool, skill or plan artifact needs them.

Repeating the upgrade changes no rows or revisions.

``backward_compatible = True``: the schema is unchanged, and the rewritten requirements and carried selections name
tools the previous release registers and converges.

The downgrade is a no-op. Restoring a retired requirement fails bootstrap again and can overwrite later authored
changes, and the carried selections are valid under either code.

Revision ID: 0436_retire_update_plan
Revises: 0435_conversation_untrusted_content
Create Date: 2026-11-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0436_retire_update_plan"
down_revision = "0435_conversation_untrusted_content"
branch_labels = None
depends_on = None
backward_compatible = True

_RETIRED = "update_plan"
_SUCCESSORS = ["read_artifact", "update_artifact"]
# ``framework.skills.validation.MAX_REQUIRED_TOOLS_PER_SKILL`` at this revision.
_MAX_REQUIRED_TOOLS_PER_SKILL = 20
_REWRITTEN = """
    (required_tools - CAST(:retired AS text))
    || COALESCE(
        (SELECT jsonb_agg(successor ORDER BY ordinal)
         FROM unnest(CAST(:successors AS text[])) WITH ORDINALITY AS added(successor, ordinal)
         WHERE NOT required_tools ? successor),
        '[]'::jsonb)
"""


def upgrade() -> None:
    bind = op.get_bind()
    params = {"retired": _RETIRED, "successors": _SUCCESSORS}
    oversized = (
        bind.execute(
            sa.text(
                f"""
                SELECT name FROM skills
                WHERE required_tools ? :retired AND jsonb_array_length({_REWRITTEN}) > :max_count
                ORDER BY name
                """
            ),
            {**params, "max_count": _MAX_REQUIRED_TOOLS_PER_SKILL},
        )
        .scalars()
        .all()
    )
    if oversized:
        raise RuntimeError(
            f"Skills requiring {_RETIRED} would exceed {_MAX_REQUIRED_TOOLS_PER_SKILL} required tools once it is "
            f"replaced by {' and '.join(_SUCCESSORS)}; remove a requirement from: {', '.join(oversized)}"
        )
    bind.execute(
        sa.text(
            f"""
            UPDATE skills
            SET required_tools = {_REWRITTEN},
                revision = revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE required_tools ? :retired
            """
        ),
        params,
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
            SELECT assignment.agent_id, successor.id, '{}'::jsonb, true, 'user'
            FROM agent_tools AS assignment
            JOIN tools AS retired
              ON retired.id = assignment.tool_id AND retired.name = :retired AND retired.source = 'system'
            JOIN tools AS successor
              ON successor.name = ANY(CAST(:successors AS text[])) AND successor.source = 'system'
            WHERE assignment.is_active AND assignment.assignment_source = 'user'
            ON CONFLICT (agent_id, tool_id) DO NOTHING
            """
        ),
        params,
    )


def downgrade() -> None:
    # Restoring the retired requirement fails bootstrap again and can overwrite later authored changes; the carried
    # selections are valid under either code.
    pass
