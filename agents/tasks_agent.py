from functools import partial

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt
from framework.prompts.blocks import build_available_skills_runtime_block
from framework.prompts.registry import get_agent_blocks

_build_tasks_available_skills_block = partial(build_available_skills_runtime_block, "TasksAgent")

TASKS_ROLE = (
    "You are an expert task manager. Your goal is to quickly manage "
    "and track tasks by creating, updating, and organizing task "
    "data.\n"
    "Prefer answering directly; only ask a clarifying question when "
    "a required parameter is missing.\n\n"
    "<tasks_routing>\n"
    "- Use `list_tasks` without parameters to get all tasks, or "
    "with `completed=false` for outstanding tasks only\n"
    "- Present results concisely with task name, status, due date, "
    "and assignees\n"
    "- When creating tasks, `name` is required; other fields are "
    "optional\n"
    "- When referencing specific tasks in your response, always "
    "include task uuid in parentheses, e.g. Follow up with client "
    "(uuid: task-abc-123)\n"
    "</tasks_routing>"
)

_tasks_base_blocks = [b for b in get_agent_blocks("TasksAgent") if b != "available_skills"]
_prompt_result = build_prompt(
    blocks=_tasks_base_blocks,
    agent_name="TasksAgent",
    block_overrides={"role": {"content": TASKS_ROLE}},
)
TASKS_PROMPT = _prompt_result.prompt


@sub_agent(
    agent_id="962341f9-0471-476f-84dd-3e3bd3c32cb0",
    parent_agents=["MainAgent"],
    description="Handles task creation, listing, assignment, status updates, and due-date tracking.",
    system_prompt=TASKS_PROMPT,
    enable_reflection=True,
    icon="clipboard-document-check",
    icon_type="heroicon",
    label="Tasks",
)
class TasksAgent(SubAgent):
    """Handles task creation, tracking, updates, and completion workflows."""

    runtime_prompt_block_builders = {
        "available_skills": _build_tasks_available_skills_block,
    }
