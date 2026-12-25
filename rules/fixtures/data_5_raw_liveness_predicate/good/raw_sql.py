# path: agentflow_core/database/example_store.py
from sqlalchemy import text

_RESOURCE_QUERY = text("""
SELECT jsonb_build_object(
  'tool_ids', (SELECT COALESCE(jsonb_agg(tool_id::text ORDER BY tool_id), '[]')
               FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL),
  'is_active', (SELECT archived_at IS NULL AS is_active FROM agent_skills WHERE agent_id=:id LIMIT 1),
  'parent_ids', (SELECT COALESCE(jsonb_agg(parent_id ORDER BY parent_id), '[]')
               FROM unpaired_links WHERE child_id=:id AND is_active))
""")

# An unqualified flag belongs to the innermost query: here the slack_bots table, not the paired subquery's table.
_BOTS = text("""
SELECT b.id FROM slack_bots b
WHERE EXISTS (SELECT 1 FROM agent_tools t WHERE t.agent_id = b.id AND t.archived_at IS NULL) AND is_active
UNION ALL SELECT id FROM slack_bots WHERE is_active
""")

# ON CONFLICT ... DO UPDATE SET writes the INSERT target (unpaired here), not the table the SELECT read.
_ASSIGN = text("""
INSERT INTO unpaired_links (agent_id, guardrail_id, is_active)
SELECT :agent_id, g.id, true FROM guardrails g WHERE g.id = :guardrail_id AND g.archived_at IS NULL
ON CONFLICT (agent_id, guardrail_id) DO UPDATE SET is_active = true
""")

MESSAGE = "a guardrail removed from guardrails is no longer is_active"  # prose, not SQL
