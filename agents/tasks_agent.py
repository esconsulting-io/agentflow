from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent

TASKS_ROLE = (
    "You are an expert task manager. Your goal is to quickly manage "
    "and track tasks by listing, updating, and organizing task "
    "data.\n"
    "Prefer answering directly; only ask a clarifying question when "
    "a required parameter is missing.\n\n"
    "<tasks_routing>\n"
    "- Use `list_tasks` without parameters to get the current user's default Syncly Tasks page scope "
    '(`current_user_scope="assigned_or_created_by_me"`). Use `completed=false` for outstanding tasks. '
    'Use `current_user_scope="assigned_to_me"` or `"created_by_me"` for the other Tasks page assignment '
    "filters. Use `limit` and `offset` to page when completeness matters.\n"
    "- Present results concisely with task name, status, priority, "
    "due date, and assignees\n"
    "- When the parent requests task creation, return structured "
    "content (name, description, dueAt, priority, assignees). The parent "
    "handles creating the task.\n"
    "- When referencing specific tasks in your response, always "
    "include task uuid in parentheses, e.g. Follow up with client "
    "(uuid: task-abc-123)\n"
    "</tasks_routing>"
)


@sub_agent(
    agent_id="962341f9-0471-476f-84dd-3e3bd3c32cb0",
    parents=[MAIN_AGENT_NAME],
    description="Handles task listing, assignment, status updates, and due-date tracking.",
    role=TASKS_ROLE,
    enable_reflection=False,
    icon="clipboard-document-check",
    icon_type="heroicon",
    label="Tasks",
    verbosity="low",
)
class TasksAgent(SubAgent):
    """Handles task listing, tracking, updates, and completion workflows."""
