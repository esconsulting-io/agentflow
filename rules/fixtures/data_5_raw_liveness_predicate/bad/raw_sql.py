# path: agentflow_core/database/example_store.py
from sqlalchemy import text

# The #3021 shape: a portability query moved into a store kept the pre-expand flag on a paired link table.
_RESOURCE_QUERY = text("""
SELECT jsonb_build_object(
  'tool_ids', (SELECT COALESCE(jsonb_agg(tool_id::text ORDER BY tool_id), '[]')
               FROM agent_tools WHERE agent_id=:id AND is_active),  # expect: DATA-5/raw-liveness-predicate
  'skill_ids', (SELECT COALESCE(jsonb_agg(skill_id::text ORDER BY skill_id), '[]')
               FROM agent_skills WHERE agent_id=:id AND archived_at IS NULL))
""")

_REFERENCE_QUERY = text("""
SELECT t.id, t.name FROM agent_tools a JOIN tools t ON t.id=a.tool_id
  WHERE a.agent_id=:id AND a.is_active  # expect: DATA-5/raw-liveness-predicate
UNION ALL SELECT s.id, s.name FROM agent_knowledge_bases AS k JOIN knowledge_bases s ON s.id=k.knowledge_base_id
  WHERE k.agent_id=:id AND k.is_active  # expect: DATA-5/raw-liveness-predicate
""")


def archive_config(cid):
    return text(f"""
UPDATE llm_configurations SET deleted_at = now() WHERE id={cid}  # expect: DATA-5/raw-liveness-predicate
""")


# Implicitly concatenated parts are one string: the finding is reported on its first line.
_LIVE_GUARDRAILS = text(
    "SELECT g.id, g.slug, g.name, g.available FROM guardrails g WHERE "  # expect: DATA-5/raw-liveness-predicate
    "g.id = ANY(CAST(:guardrail_ids AS uuid[])) AND g.is_active ORDER BY g.slug"
)
