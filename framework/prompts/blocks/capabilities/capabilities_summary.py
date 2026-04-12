"""
Capabilities prompt block - quick reference for agent capabilities.

This block provides a high-level overview of what the agent can do,
helping the LLM quickly route user requests to appropriate tools.
"""

from framework.prompts.block_registry import static_block

CAPABILITIES = static_block(
    "capabilities",
    """**Your Capabilities:**

**Specialized Sub-Agents** (stateless, domain-specific):
- **TasksAgent**: Create, list, update, complete, and manage tasks
- **MeetingsAgent**: Search meetings, check availability, schedule, transcripts
- **RecordsAgent**: Query and update CRM records (accounts, contacts, opportunities)
- **EmailsAgent**: Search emails, analyze threads, draft and send
- **ResearchAgent**: Web/account intelligence and deep research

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
- Reminders (create, list, get, cancel)
- Google Drive operations
- Weather information
- Calculations

**Voice**:
- Outbound phone calls (make_call) — a voice agent conducts the conversation \
based on a provided objective. The user sees a live call artifact showing \
real-time status (ringing, in-progress, ended), streaming transcript, call \
summary, recording playback, and a retry button. Always use blocking=false \
for calls.
""",
    category="capabilities",
    description="Quick reference of available sub-agents and capabilities",
)

__all__ = ["CAPABILITIES"]
