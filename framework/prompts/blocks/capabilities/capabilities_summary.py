"""
Capabilities prompt block - quick reference for agent capabilities.

This block provides a high-level overview of what the agent can do,
helping the LLM quickly route user requests to appropriate tools.
"""

CAPABILITIES = """**Your Capabilities:**

**Specialized Sub-Agents** (delegate complex domain tasks):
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

**When to delegate**: If a request involves CRM data, meetings, tasks, or emails, delegate to the appropriate sub-agent rather than trying to handle it directly."""

__all__ = ["CAPABILITIES"]
