"""Turn stored per-type chart artifacts, grants and requirements into ``chart`` ones with a ``kind``.

The eight dataset chart types (``line_chart``, ``bar_chart``, ``donut_chart``, ``scatter_chart``, ``bubble_chart``,
``heatmap_chart``, ``waterfall_chart``, ``beeswarm_chart``) no longer exist in code; each is the ``chart`` artifact
with ``kind`` set to its prefix (``bar_chart`` -> ``kind: "bar"``). A ``chart`` row saved before ``kind`` existed is
the combined chart, ``kind: "combo"``.

* ``artifact_instances``: every ``chart`` row without ``kind`` gains ``kind = "combo"``; every row of a retired type
  becomes ``chart`` and gains its ``kind``. All other content keys are unchanged.
* ``conversation_parts``, in conversations holding a retired-type row only: presentation markers naming the type
  (``<artifact-marker type="bar_chart" …>`` and the older ``[artifact:bar_chart:art_…]``) and a top-level
  ``output_data.artifact_type`` are renamed to ``chart``.
* ``skills.required_artifacts``: each retired type is replaced by ``chart``, keeping a single entry when the skill
  already requires it; a changed row's ``revision`` advances.
* ``artifacts``: the system catalog rows of the retired types are deactivated. Their ``agent_artifacts`` grants are
  copied to the system ``chart`` row with ``assignment_source`` and ``is_active`` unchanged. An existing ``chart``
  grant is an explicit decision and wins. A retired grant is deleted only once the same agent holds a ``chart`` grant.

* ``artifact_instances.draft_base_content_hash``: a draft revision of a migrated chart that was based on its saved
  content is rebased onto the migrated content. The hash is the canonical JSON SHA-256 the artifact service
  computes (``framework.artifacts.json_contract.canonical_json_hash``), inlined here. A draft based on an older
  revision keeps its hash and stays stale. Live content hashes are not stored; they are computed from content on
  read, so a reader's next compare-and-set uses the migrated content.

``backward_compatible = False``: the previous release reads these rows through the artifact types this revision
renames away, and its ``chart`` schema rejects ``kind``.

Revision ID: 0390_merge_chart_types_into_chart
Revises: 0389_reasoning_artifact_parts
Create Date: 2026-11-28
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from alembic import op
import sqlalchemy as sa

revision = "0390_merge_chart_types_into_chart"
down_revision = "0389_reasoning_artifact_parts"
branch_labels = None
depends_on = None
backward_compatible = False

_RETIRED = [
    f"{kind}_chart" for kind in ("line", "bar", "donut", "scatter", "bubble", "heatmap", "waterfall", "beeswarm")
]
# The id every tenant's system ``chart`` artifact catalog row has: ``artifact_id_for("chart")``.
_CHART_ARTIFACT_ID = "5886ada6-4e71-5010-b73d-7b968824fe16"
# A capturing group: ``(?:`` would read as a ``:name`` bind parameter in ``sa.text``.
_RETIRED_TYPE_PATTERN = "(line|bar|donut|scatter|bubble|heatmap|waterfall|beeswarm)_chart"
_RETIRED_CONVERSATIONS = "SELECT conversation_id FROM artifact_instances WHERE artifact_type = ANY(:retired)"


def _content_hash(content: Any) -> str:
    """``canonical_json_hash`` at this revision: sorted keys, no whitespace, UTF-8, NaN rejected."""
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def upgrade() -> None:
    bind = op.get_bind()
    # Published charts that draft revisions are based on, with their hashes before and after gaining ``kind``.
    rebased = [
        {
            "id": row.id,
            "old_hash": _content_hash(row.content),
            "new_hash": _content_hash(
                {
                    **row.content,
                    "kind": "combo" if row.artifact_type == "chart" else row.artifact_type[: -len("_chart")],
                }
            ),
        }
        for row in bind.execute(
            sa.text(
                """
                SELECT published.id, published.artifact_type, published.content
                FROM artifact_instances AS published
                WHERE (published.artifact_type = ANY(:retired)
                       OR (published.artifact_type = 'chart' AND NOT published.content ? 'kind'))
                  AND EXISTS (SELECT 1 FROM artifact_instances AS draft WHERE draft.draft_of_artifact_id = published.id)
                """
            ).bindparams(sa.bindparam("retired", value=_RETIRED, type_=sa.ARRAY(sa.Text)))
        )
    ]
    op.execute(
        sa.text(
            f"""
            UPDATE conversation_parts
            SET content = regexp_replace(
                regexp_replace(
                    content,
                    '<artifact-marker type="{_RETIRED_TYPE_PATTERN}" id="(art_[A-Za-z0-9_-]+)"',
                    '<artifact-marker type="chart" id="\\2"',
                    'g'
                ),
                '\\[artifact:{_RETIRED_TYPE_PATTERN}:(art_[A-Za-z0-9_-]+)\\]',
                '[artifact:chart:\\2]',
                'g'
            )
            WHERE conversation_id IN ({_RETIRED_CONVERSATIONS})
              AND content ~ '(<artifact-marker type="|\\[artifact:){_RETIRED_TYPE_PATTERN}[":]'
            """
        ).bindparams(sa.bindparam("retired", value=_RETIRED, type_=sa.ARRAY(sa.Text)))
    )
    op.execute(
        sa.text(
            f"""
            UPDATE conversation_parts
            SET output_data = jsonb_set(output_data, '{{artifact_type}}', '"chart"'::jsonb)
            WHERE conversation_id IN ({_RETIRED_CONVERSATIONS})
              AND output_data->>'artifact_type' = ANY(:retired)
            """
        ).bindparams(sa.bindparam("retired", value=_RETIRED, type_=sa.ARRAY(sa.Text)))
    )
    op.execute(
        sa.text(
            """
            UPDATE artifact_instances
            SET content = content || '{"kind": "combo"}'::jsonb, updated_at = CURRENT_TIMESTAMP
            WHERE artifact_type = 'chart' AND NOT content ? 'kind'
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE artifact_instances
            SET content = content || jsonb_build_object('kind', left(artifact_type, -length('_chart'))),
                artifact_type = 'chart',
                updated_at = CURRENT_TIMESTAMP
            WHERE artifact_type = ANY(:retired)
            """
        ).bindparams(sa.bindparam("retired", value=_RETIRED, type_=sa.ARRAY(sa.Text)))
    )

    if rebased:
        bind.execute(
            sa.text(
                """
                UPDATE artifact_instances
                SET draft_base_content_hash = :new_hash
                WHERE draft_of_artifact_id = :id AND draft_base_content_hash = :old_hash
                """
            ),
            rebased,
        )

    op.execute(
        sa.text(
            """
            UPDATE skills
            SET required_artifacts = (required_artifacts - CAST(:retired AS text[]))
                    || CASE WHEN required_artifacts ? 'chart' THEN '[]'::jsonb ELSE '["chart"]'::jsonb END,
                revision = revision + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE required_artifacts ?| CAST(:retired AS text[])
            """
        ).bindparams(sa.bindparam("retired", value=_RETIRED, type_=sa.ARRAY(sa.Text)))
    )

    op.execute(
        sa.text(
            """
            INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, assignment_source)
            SELECT DISTINCT ON (grant_row.agent_id)
                   grant_row.agent_id, successor.id, grant_row.is_active, grant_row.assignment_source
            FROM agent_artifacts AS grant_row
            JOIN artifacts AS retired
              ON retired.id = grant_row.artifact_id AND retired.name = ANY(:retired)
             AND retired.created_by_user_id IS NULL
            JOIN artifacts AS successor ON successor.id = CAST(:chart_artifact_id AS uuid)
            ORDER BY grant_row.agent_id, grant_row.is_active DESC, retired.name
            ON CONFLICT (agent_id, artifact_id) DO NOTHING
            """
        ).bindparams(
            sa.bindparam("retired", value=_RETIRED, type_=sa.ARRAY(sa.Text)), chart_artifact_id=_CHART_ARTIFACT_ID
        )
    )
    op.execute(
        sa.text(
            """
            DELETE FROM agent_artifacts AS grant_row
            USING artifacts AS retired
            WHERE retired.id = grant_row.artifact_id AND retired.name = ANY(:retired)
              AND retired.created_by_user_id IS NULL
              AND EXISTS (
                  SELECT 1 FROM agent_artifacts AS carried
                  WHERE carried.agent_id = grant_row.agent_id
                    AND carried.artifact_id = CAST(:chart_artifact_id AS uuid))
            """
        ).bindparams(
            sa.bindparam("retired", value=_RETIRED, type_=sa.ARRAY(sa.Text)), chart_artifact_id=_CHART_ARTIFACT_ID
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE artifacts
            SET is_active = false, updated_at = CURRENT_TIMESTAMP
            WHERE name = ANY(:retired) AND created_by_user_id IS NULL AND is_active
            """
        ).bindparams(sa.bindparam("retired", value=_RETIRED, type_=sa.ARRAY(sa.Text)))
    )


def downgrade() -> None:
    # A migrated row is a valid ``chart`` artifact under this code; the retired catalog rows were never removed.
    pass
