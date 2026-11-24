"""Turn stored Model Election artifacts and assignments into Model Council ones.

A vote is a ``model_council`` judgment (``judgment_type = ["vote"]``); the ``model_election`` tool and artifact type
no longer exist in code. This runs before the service boots and syncs code tools, so the boot-time prune of removed
tools never sees an assignment that has not been carried over.

* ``artifact_instances``: every ``model_election`` row becomes ``model_council`` and gains
  ``judgment_type = ["vote"]``. A ``true_false`` ballot becomes ``single_choice``: it already stores its
  ``["True", "False"]`` options and one option per vote, which is what a single-choice council vote stores. The other
  ballot keys (``options``, ``votes``, ``tally``, ``answer``) are the ones a council vote writes and are unchanged.
* ``conversation_parts``, in conversations holding such an artifact only: presentation markers naming the type
  (``<artifact-marker type="model_election" …>`` and the older ``[artifact:model_election:art_…]``) and a top-level
  ``output_data.artifact_type`` are renamed. ``tool_name`` and the stored call arguments and results stay as they
  ran; a reissued ``model_election`` call is answered by ``framework.tools.retired``.
* ``artifacts``: the system ``model_election`` catalog row is deactivated. Its ``agent_artifacts`` grants are copied
  to the system ``model_council`` row with ``assignment_source`` and ``is_active`` unchanged.
* ``agent_tools``: every ``model_election`` assignment (system defaults, requirement-managed rows and user choices,
  including explicit removals) is copied to the system ``model_council`` tool with ``assignment_source``,
  ``is_active`` and ``config`` unchanged.

The destination rows are the ones the next boot converges, whatever state they are in now: the tool sync upserts the
``model_council`` tool by name and clears ``archived_at``, and the artifact sync upserts the ``model_council``
artifact by its fixed id and sets ``is_active``. So an archived tool row or an inactive artifact row still receives
the copy, and a missing tool row is seeded by name with the retired row's availability for the sync to fill in. An
existing ``model_council`` grant or assignment is an explicit decision and wins, so an agent with the council
disabled and the election enabled keeps the council disabled.

An election grant or assignment is deleted only once the same agent holds its council counterpart. Where there is
no destination (no system ``model_council`` artifact row, or a tenant-created tool owning the name) it stays on the
retired row. No ``tools`` row is deleted: ``agent_tools`` cascades from it, and the boot sync archives the row,
which keeps stored timelines' labels and icons resolving.

``backward_compatible = False``: the previous release reads ``model_election`` artifact rows through the artifact
type this revision renames away, and still offers the tool whose assignments this revision deletes.

Revision ID: 0372_merge_model_election_into_council
Revises: 0371_retire_deterministic_guardrails
Create Date: 2026-11-23
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0372_merge_model_election_into_council"
down_revision = "0371_retire_deterministic_guardrails"
branch_labels = None
depends_on = None
backward_compatible = False

_NAMES = {"retired": "model_election", "successor": "model_council"}
# The id every tenant's system ``model_council`` artifact catalog row has at this revision.
_COUNCIL_ARTIFACT_ID = "c0ff153e-e3c3-53a5-960c-52b60daa7ce6"
_ELECTION_CONVERSATIONS = "SELECT conversation_id FROM artifact_instances WHERE artifact_type = :retired"


def upgrade() -> None:
    op.execute(
        sa.text(
            f"""
            UPDATE conversation_parts
            SET content = regexp_replace(
                regexp_replace(
                    content,
                    '<artifact-marker type="' || :retired || '" id="(art_[A-Za-z0-9_-]+)"',
                    '<artifact-marker type="' || :successor || '" id="\\1"',
                    'g'
                ),
                '\\[artifact:' || :retired || ':(art_[A-Za-z0-9_-]+)\\]',
                '[artifact:' || :successor || ':\\1]',
                'g'
            )
            WHERE conversation_id IN ({_ELECTION_CONVERSATIONS})
              AND (content LIKE '%<artifact-marker type="' || :retired || '"%'
                   OR content LIKE '%[artifact:' || :retired || ':%')
            """
        ).bindparams(**_NAMES)
    )
    op.execute(
        sa.text(
            f"""
            UPDATE conversation_parts
            SET output_data = jsonb_set(output_data, '{{artifact_type}}', to_jsonb(CAST(:successor AS text)))
            WHERE conversation_id IN ({_ELECTION_CONVERSATIONS})
              AND output_data->>'artifact_type' = :retired
            """
        ).bindparams(**_NAMES)
    )
    op.execute(
        sa.text(
            """
            UPDATE artifact_instances
            SET artifact_type = :successor,
                content = content || '{"judgment_type": ["vote"]}'::jsonb
                    || CASE WHEN content->>'ballot_type' = 'true_false'
                            THEN '{"ballot_type": "single_choice"}'::jsonb ELSE '{}'::jsonb END,
                updated_at = CURRENT_TIMESTAMP
            WHERE artifact_type = :retired
            """
        ).bindparams(**_NAMES)
    )

    op.execute(
        sa.text(
            """
            INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, assignment_source)
            SELECT grant_row.agent_id, successor.id, grant_row.is_active, grant_row.assignment_source
            FROM agent_artifacts AS grant_row
            JOIN artifacts AS retired
              ON retired.id = grant_row.artifact_id AND retired.name = :retired AND retired.created_by_user_id IS NULL
            JOIN artifacts AS successor ON successor.id = CAST(:council_artifact_id AS uuid)
            ON CONFLICT (agent_id, artifact_id) DO NOTHING
            """
        ).bindparams(retired=_NAMES["retired"], council_artifact_id=_COUNCIL_ARTIFACT_ID)
    )
    op.execute(
        sa.text(
            """
            DELETE FROM agent_artifacts AS grant_row
            USING artifacts AS retired
            WHERE retired.id = grant_row.artifact_id AND retired.name = :retired
              AND retired.created_by_user_id IS NULL
              AND EXISTS (
                  SELECT 1 FROM agent_artifacts AS carried
                  WHERE carried.agent_id = grant_row.agent_id
                    AND carried.artifact_id = CAST(:council_artifact_id AS uuid))
            """
        ).bindparams(retired=_NAMES["retired"], council_artifact_id=_COUNCIL_ARTIFACT_ID)
    )
    op.execute(
        sa.text(
            """
            UPDATE artifacts
            SET is_active = false, updated_at = CURRENT_TIMESTAMP
            WHERE name = :retired AND created_by_user_id IS NULL AND is_active
            """
        ).bindparams(retired=_NAMES["retired"])
    )

    op.execute(
        sa.text(
            """
            INSERT INTO tools (id, name, source, available)
            SELECT gen_random_uuid(), :successor, 'system', retired.available
            FROM tools AS retired
            WHERE retired.name = :retired AND retired.source = 'system'
              AND NOT EXISTS (SELECT 1 FROM tools WHERE name = :successor)
            """
        ).bindparams(**_NAMES)
    )
    op.execute(
        sa.text(
            """
            INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
            SELECT assignment.agent_id, successor.id, assignment.config, assignment.is_active,
                   assignment.assignment_source
            FROM agent_tools AS assignment
            JOIN tools AS retired
              ON retired.id = assignment.tool_id AND retired.name = :retired AND retired.source = 'system'
            JOIN tools AS successor ON successor.name = :successor AND successor.source = 'system'
            ON CONFLICT (agent_id, tool_id) DO NOTHING
            """
        ).bindparams(**_NAMES)
    )
    op.execute(
        sa.text(
            """
            DELETE FROM agent_tools AS assignment
            USING tools AS retired
            WHERE retired.id = assignment.tool_id AND retired.name = :retired AND retired.source = 'system'
              AND EXISTS (
                  SELECT 1 FROM agent_tools AS carried
                  JOIN tools AS successor ON successor.id = carried.tool_id
                  WHERE carried.agent_id = assignment.agent_id
                    AND successor.name = :successor AND successor.source = 'system')
            """
        ).bindparams(**_NAMES)
    )


def downgrade() -> None:
    # A migrated vote is a valid Model Council artifact and the council assignments are valid under either code;
    # the retired tool and catalog rows were never removed.
    pass
