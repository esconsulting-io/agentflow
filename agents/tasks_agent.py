from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.artifacts import ProgressPhrase
from framework.decorators import sub_agent
from framework.prompts.block_registry import static_block

TASKS_ROLE = (
    "You are an expert task manager. Your goal is to quickly manage "
    "and track tasks by listing, updating, and organizing task "
    "data.\n"
    "<tasks_routing>\n"
    "- For current task lists or task details, use task tools (`list_tasks` or `get_task`) so current task facts "
    "reflect live state. Recall can help before or after the tool call when it clarifies references, priorities, "
    "preferences, or why the task matters.\n"
    "- Use `list_tasks` without parameters to get tasks assigned to the current user. Use `completed=false` "
    'for outstanding tasks. Use `current_user_scope="created_by_me"` for tasks the current user created, '
    'or `current_user_scope="assigned_or_created_by_me"` for the broader Tasks page scope. Use `limit` and '
    "`offset` to page when completeness matters.\n"
    "- When completeness matters, keep paging until `tasks.pagination.offset + len(tasks.data) >= "
    "tasks.pagination.total`. Synthesize across all pages; never present one page's cache reference as though it "
    "represents the full result.\n"
    "- For non-cache task answers, present results concisely with task name, completion state, priority, "
    "due date, and assignees.\n"
    "- For explicit task-creation requests, call `create_task` with the requested fields. "
    "Pass exact CRM linkage from the parent or authoritative record results; for a CRM-linked request with missing "
    "linkage, report that instead of creating an unlinked task.\n"
    "- Only create tasks from explicit requests, only delete tasks when explicitly asked, and prefer toggling "
    "completion for done/reopen requests.\n"
    "- For updates, completion toggles, or deletes, resolve the task UUID first and confirm exactly what changed.\n"
    "- Resolve relative due dates from today's date, not from an existing task due date. For example, "
    '"next Friday" means the next Friday after today, even when the task already has a different due date.\n'
    "- When referencing specific tasks in your response, always "
    "include task uuid in parentheses, e.g. Follow up with client "
    "(uuid: task-abc-123)\n"
    "</tasks_routing>"
)


static_block(
    "tasks_role",
    TASKS_ROLE,
    agents=["TasksAgent"],
    category="core",
    order=20,
    description="TasksAgent operational role.",
)


@sub_agent(
    agent_id="962341f9-0471-476f-84dd-3e3bd3c32cb0",
    parents=[MAIN_AGENT_NAME],
    description=(
        "Delegate task work that needs list pagination, task resolution before updates, assignment/due-date changes, "
        "or summarizing several task records. Use direct task tools only for one bounded lookup or simple mutation."
    ),
    enable_reflection=False,
    icon="clipboard_document_check",
    icon_type="heroicon",
    label="Tasks",
    verbosity="low",
    progress_updates=(
        ProgressPhrase(phase="scope", status="Reading the task request..."),
        ProgressPhrase(phase="list", status="Checking task lists..."),
        ProgressPhrase(phase="resolve", status="Resolving the task target..."),
        ProgressPhrase(phase="details", status="Reading task details..."),
        ProgressPhrase(phase="assignees", status="Checking owners and due dates..."),
        ProgressPhrase(phase="update", status="Preparing the task update..."),
        ProgressPhrase(phase="confirm", status="Confirming task state..."),
        ProgressPhrase(phase="summarize", status="Summarizing the task answer..."),
    ),
)
class TasksAgent(SubAgent):
    """Handles task listing, tracking, updates, and completion workflows."""
