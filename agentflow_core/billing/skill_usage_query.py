"""SQL for the skill-usage report (``GET /admin/usage/metrics/skills``): one statement per page.

Rows rank by calls, then by a stable digest of the skill name and file (unnamed rows last); the keyset clause resumes
after the previous page's last row.
"""

import sqlalchemy as sa

from agentflow_core.database.legacy_offset import legacy_offset_sql

# Row-value comparison needs one direction, so calls are negated to ascend with the digest tie-breakers.
_KEYSET = (
    "WHERE (-calls, skill_null, skill_key, file_null, file_key) "
    "> (:after_neg_calls, :after_skill_null, :after_skill_key, :after_file_null, :after_file_key)"
)


def skill_usage_sql(
    *, skill_name_filter: bool, successful_flag: str, keyset: bool, legacy_offset: int = 0
) -> sa.TextClause:
    """One statement: classify each load_skill call once, count per (skill, file), rank, and read one page."""
    # Missing action is the tool's read default. An explicitly invalid action
    # stays unclassified, never a successful read. Listings/searches target
    # bundles or directories, so they do not become file-load rows.
    action = "CASE WHEN req.input_data ? 'action' THEN req.input_data->>'action' ELSE 'read' END"
    file_column = "COALESCE(req.input_data->>'file_path', 'SKILL.md')" if skill_name_filter else "NULL::text"
    skill_filter = (
        f"AND req.input_data->>'skill_name' = :skill_name AND ({action}) = 'read'" if skill_name_filter else ""
    )
    # Classify once rather than rereading large response JSONB in every aggregate.
    return sa.text(f"""
        WITH skill_calls AS MATERIALIZED (
            SELECT req.input_data->>'skill_name' AS skill_name,
                   {file_column} AS file_path,
                   {action} AS action,
                   req.status,
                   {successful_flag} AS is_successful
            FROM conversation_parts req
            LEFT JOIN conversation_parts resp
              ON resp.id = req.id || :response_part_id_suffix
             AND resp.conversation_id = req.conversation_id
            WHERE req.part_type = 'tool_request'
              AND req.tool_name = 'load_skill'
              AND req.started_at >= :history_since
              {skill_filter}
        ), counts AS (
            SELECT skill_name, file_path, COUNT(*) AS calls,
                   COUNT(*) FILTER (WHERE is_successful = 1 AND action = 'read') AS successful_reads,
                   COUNT(*) FILTER (WHERE status = 'failed') AS failed_calls,
                   COUNT(*) FILTER (WHERE is_successful = 1 AND action = 'list') AS listings,
                   COUNT(*) FILTER (WHERE is_successful = 1 AND action = 'search') AS searches
            FROM skill_calls
            GROUP BY skill_name, file_path
        ), ranked AS (
            SELECT *, calls - successful_reads - failed_calls - listings - searches AS other_calls,
                   (skill_name IS NULL)::int AS skill_null, md5(COALESCE(skill_name, '')) AS skill_key,
                   (file_path IS NULL)::int AS file_null, md5(COALESCE(file_path, '')) AS file_key
            FROM counts
        )
        SELECT * FROM ranked
        {_KEYSET if keyset else ""}
        ORDER BY calls DESC, skill_null, skill_key, file_null, file_key
        LIMIT :limit{legacy_offset_sql(legacy_offset)}
    """)  # noqa: S608  # QRY-5[literal-fragment]: every interpolation is a fixed literal chosen by the request shape; values are bound
