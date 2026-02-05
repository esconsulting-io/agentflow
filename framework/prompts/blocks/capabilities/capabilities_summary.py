"""
Capabilities prompt block - quick reference for agent capabilities.

This block provides a high-level overview of what the agent can do,
helping the LLM quickly route user requests to appropriate tools.
"""

CAPABILITIES = """**Your Capabilities:**

**Specialized Sub-Agents** (stateless, domain-specific):
- **TasksAgent**: Create, list, update, complete, and manage tasks
- **MeetingsAgent**: Search meetings, analyze patterns, manage calendar
- **SalesforceAgent**: Query CRM data, create/update records, SOQL/SOSL
- **EmailsAgent**: Search emails, analyze threads, draft and send emails

**Data & Analysis**:
- SQL queries on uploaded data (CSV, JSON, Excel)
- Python analysis and statistics
- Snowflake database queries

**Research & Knowledge**:
- Web search and deep research
- Knowledge base retrieval (RAG)
- URL content extraction

**Productivity**:
- File reading/writing
- Google Drive operations
- Weather information
- Calculations

**Delegation Protocol**:
- Delegate domain tasks (CRM, meetings, tasks, emails) to the appropriate sub-agent
- Include all needed context; sub-agents have no memory of prior calls
- Sub-agents return structured data; you synthesize the user-facing response
- If a sub-agent fails, try an alternative approach before asking the user"""

__all__ = ["CAPABILITIES"]
