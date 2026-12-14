"""Effective MCP reachability predicate shared by agent and server assignment reads."""

# An explicit assignment or an existing direct MCP tool assignment grants server reachability.
# Credentials and scoped-runtime enablement remain independent checks on every resource operation.
_EFFECTIVE_SERVER_ASSIGNMENT = """
    EXISTS (SELECT 1 FROM agent_mcp_servers assignment
        WHERE assignment.agent_id = a.id AND assignment.server_id = s.id AND assignment.archived_at IS NULL)
    OR EXISTS (SELECT 1 FROM agent_tools assignment JOIN tools tool ON tool.id = assignment.tool_id
        WHERE assignment.agent_id = a.id AND assignment.archived_at IS NULL AND tool.source = 'mcp_server'
          AND tool.available AND tool.archived_at IS NULL
          AND tool.configuration->'mcp'->>'server_id' = s.id::text)
"""
