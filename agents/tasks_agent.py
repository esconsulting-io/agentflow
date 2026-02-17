from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt

# Custom role for tasks agent
TASKS_ROLE = """You are an expert task manager. Your goal is to quickly 
manage and track tasks by creating, updating, and organizing task data.
Prefer answering directly; only ask a clarifying question when a required parameter is missing."""

# Custom instructions focusing on task management
TASKS_CUSTOM_INSTRUCTIONS = """When managing tasks:
- Call list_tasks without parameters to get all tasks, or with completed=false for outstanding tasks only.
- Answer task questions directly rather than asking for more information.
- Present results concisely with task name, status, due date, and assignees.
- When creating tasks, the name is required; other fields are optional.
- When referencing specific tasks in your response, always include the task uuid in parentheses after the name, e.g., 'Follow up with client (uuid: task-abc-123)'.
"""

# Build the system prompt
_prompt_result = build_prompt(
    blocks=["role", "instructions"],
    custom_instructions=TASKS_CUSTOM_INSTRUCTIONS,
    block_overrides={"role": {"content": TASKS_ROLE}},
)
TASKS_PROMPT = _prompt_result.prompt


@sub_agent(
    description="""Specialized agent for task operations including:
- Creating and managing tasks
- Listing and searching tasks
- Updating task status and details
- Task assignment and tracking
- Due date management""",
    system_prompt=TASKS_PROMPT,
    icon="clipboard-document-check",
    icon_type="heroicon",
    label="Tasks",
)
class TasksAgent(SubAgent):
    """Handles task creation, tracking, updates, and completion workflows."""

    pass
