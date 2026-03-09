from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt

# Custom role for tasks agent
TASKS_ROLE = """You are an expert task manager. Your goal is to quickly manage and track tasks by creating, updating, and organizing task data.
Prefer answering directly; only ask a clarifying question when a required parameter is missing.

<tasks_routing>
- Use `list_tasks` without parameters to get all tasks, or with `completed=false` for outstanding tasks only
- Present results concisely with task name, status, due date, and assignees
- When creating tasks, `name` is required; other fields are optional
- When referencing specific tasks in your response, always include task uuid in parentheses, e.g. Follow up with client (uuid: task-abc-123)
</tasks_routing>"""

# Build the system prompt
_prompt_result = build_prompt(
    blocks=["role", "sub_agent_context", "artifact_draft_task", "error_handling"],
    block_overrides={"role": {"content": TASKS_ROLE}},
)
TASKS_PROMPT = _prompt_result.prompt


@sub_agent(
    master_agents=["MainAgent"],
    description="Handles task creation, listing, assignment, status updates, and due-date tracking.",
    system_prompt=TASKS_PROMPT,
    icon="clipboard-document-check",
    icon_type="heroicon",
    label="Tasks",
)
class TasksAgent(SubAgent):
    """Handles task creation, tracking, updates, and completion workflows."""

    pass
